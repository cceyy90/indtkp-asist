"""Encrypted persistent-data backup for the root updater (Phase 2).

Runs as root from ``deploy/update.sh`` after the old service has stopped and
before the ``current`` symlink is switched. The four persistent files are
archived with their contents, ownership, group and permission modes, then
encrypted with OpenSSL CMS (AES-256-GCM) to the operator's public
certificate. Only the public certificate ever exists on the VPS; the private
key stays off-VPS and is never copied here, so verification below proves the
envelope is well-formed and addressed to the right key without decrypting.

Any failure raises :class:`BackupError`; the caller must abort the update,
keep the old release selected and restart the old service. File contents and
secrets are never logged or returned in messages.
"""
from __future__ import annotations

import argparse
import grp
import hashlib
import io
import json
import os
import pwd
import re
import secrets
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BACKUP_DIR = Path(os.environ.get("INDTKP_BACKUP_DIR", "/var/backups/indtkp"))
RECIPIENT_CERT = Path(os.environ.get("INDTKP_BACKUP_RECIPIENT", "/etc/indtkp-backup-recipient.pem"))
OPENSSL_BIN = os.environ.get("INDTKP_OPENSSL_BIN", "openssl")
BACKUP_SOURCES = (
    "/etc/indtkp.env",
    "/etc/indtkp.github.env",
    "/etc/indtkp/config.json",
    "/etc/indtkp/product_watches.json",
)
# CMS AuthEnvelopedData (AES-256-GCM inside CMS) only exists from OpenSSL 3.0;
# older builds reject AEAD ciphers in `openssl cms -encrypt`, so the updater
# refuses to run on them instead of producing an unprotected archive.
MIN_OPENSSL_VERSION = (3, 0, 0)
OPENSSL_VERSION_PATTERN = re.compile(r"^OpenSSL\s+(\d+)\.(\d+)\.(\d+)")
BACKUP_DIR_POLICY = "root:root 0700"
BACKUP_FILE_MODE = 0o600
ENCRYPTED_SUFFIX = ".cms"
MANIFEST_SUFFIX = ".manifest.json"
TEMP_PREFIX = ".indtkp-backup-"
TEMP_SUFFIX = ".tmp"
MAX_FINALIZE_ATTEMPTS = 5
# Set while a backup is in flight so the signal handler can remove the
# plaintext archive even when the process is interrupted mid-encryption.
_ACTIVE_PLAINTEXT: Path | None = None


class BackupError(Exception):
    """The encrypted backup could not be created or verified; abort the update."""


def _run_openssl(openssl_bin: str, args: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [openssl_bin, *args], capture_output=True, timeout=120,
        )
    except FileNotFoundError as exc:
        raise BackupError(f"openssl executable not found: {openssl_bin}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise BackupError(f"openssl could not be executed ({type(exc).__name__})") from exc


def _fsync_file(path: Path) -> None:
    """Flush a regular file to disk; a backup is not durable without this."""
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise BackupError(f"file could not be opened for flushing ({type(exc).__name__}): {path}") from exc
    try:
        os.fsync(descriptor)
    except OSError as exc:
        raise BackupError(f"file could not be flushed to disk ({type(exc).__name__}): {path}") from exc
    finally:
        os.close(descriptor)


def _fsync_dir(directory: Path) -> None:
    """Flush a directory entry change; an unflushed rename is not durable.

    Errors are never ignored: if durability cannot be proven the caller must
    treat the backup as failed and abort the update.
    """
    try:
        dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as exc:
        raise BackupError(f"backup directory could not be opened for flushing ({type(exc).__name__}): {directory}") from exc
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        raise BackupError(f"backup directory could not be flushed to disk ({type(exc).__name__}): {directory}") from exc
    finally:
        os.close(dir_fd)


def _dir_policy_violation(directory_stat: os.stat_result) -> str | None:
    """Return why a backup directory is unsafe, or None when it is acceptable.

    The backup directory must be a real directory owned by root:root with mode
    0700, so the bot user can neither read the ciphertext nor inject files.
    """
    if not stat.S_ISDIR(directory_stat.st_mode):
        return "not a directory"
    if (directory_stat.st_uid, directory_stat.st_gid) != (0, 0):
        return "not owned by root:root"
    if stat.S_IMODE(directory_stat.st_mode) != 0o700:
        return "mode is not 0700"
    return None


def _assert_private_backup_dir(directory: Path) -> None:
    """Reject anything that is not a real root:root 0700 directory."""
    try:
        directory_stat = directory.lstat()
    except OSError as exc:
        raise BackupError(f"backup directory is missing: {directory}") from exc
    violation = _dir_policy_violation(directory_stat)
    if violation is not None:
        raise BackupError(f"backup directory must be {BACKUP_DIR_POLICY}: {directory} ({violation})")


def ensure_backup_dir(path: str | Path) -> Path:
    """Create/verify a root-only directory for encrypted backups."""
    if os.geteuid() != 0:
        raise BackupError("backup directory must be initialized by root")
    directory = Path(path)
    created = False
    try:
        directory.mkdir(mode=0o700)
        created = True
    except FileExistsError:
        pass
    except OSError as exc:
        raise BackupError(f"backup directory could not be created ({type(exc).__name__}): {directory}") from exc
    _assert_private_backup_dir(directory)
    if created:
        # Only a directory this run created is normalized. An existing one must
        # already match the policy, so a mistyped path is never chowned/chmodded.
        os.chown(directory, 0, 0, follow_symlinks=False)
        os.chmod(directory, 0o700, follow_symlinks=False)
        _assert_private_backup_dir(directory)
    return directory


def _cleanup_stale_temp_files(directory: Path) -> None:
    """Remove incomplete encrypted temp files left by an interrupted run.

    The updater holds the shared maintenance lock, so any such file is stale
    by definition; it only ever contains ciphertext, never plaintext.
    """
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(TEMP_PREFIX) and entry.name.endswith(TEMP_SUFFIX):
            try:
                entry.unlink()
            except OSError:
                pass


def require_openssl_version(openssl_bin: str = OPENSSL_BIN) -> str:
    """Fail closed unless the OpenSSL build can produce CMS AES-256-GCM.

    ``openssl cms -encrypt`` gained AuthEnvelopedData (AEAD) support in 3.0;
    1.1.1 and older refuse AES-GCM recipients outright.
    """
    result = _run_openssl(openssl_bin, ["version"])
    if result.returncode != 0:
        raise BackupError(f"openssl version could not be read (exit {result.returncode})")
    text = result.stdout.decode("utf-8", errors="replace").strip()
    match = OPENSSL_VERSION_PATTERN.match(text)
    if not match:  # LibreSSL, BoringSSL or an unknown build
        raise BackupError(f"unsupported OpenSSL build: {text.splitlines()[0][:80] if text else 'no output'}")
    version = tuple(int(part) for part in match.groups())
    if version < MIN_OPENSSL_VERSION:
        minimum = ".".join(str(part) for part in MIN_OPENSSL_VERSION)
        raise BackupError(
            f"OpenSSL {match.group(0).split()[1]} cannot encrypt CMS AES-256-GCM; "
            f"version {minimum} or newer is required"
        )
    return text


def _normalise_dn(value: str) -> str:
    """Canonicalise a distinguished name for issuer comparison.

    ``openssl cms -cmsout -print`` and ``openssl x509 -issuer`` render the same
    name with different spacing (``C=TR`` versus ``C = TR``), so only those
    presentation differences are removed: the attribute type is lowercased and
    the ``=`` and separator spacing is normalised. The RDN **order is kept**,
    because it is part of the identity: two names that carry the same
    components in a different order are different issuers.
    """
    parts = []
    for rdn in value.split(","):
        key, separator, item = rdn.partition("=")
        if not separator:
            continue
        key = "".join(key.split()).lower()
        item = " ".join(item.split())
        if key and item:
            parts.append(f"{key}={item}")
    return ",".join(parts)


def validate_recipient_cert(path: str | Path, openssl_bin: str = OPENSSL_BIN) -> dict[str, str]:
    """Validate the public recipient certificate; return its identity.

    The certificate is public material, but it must still be a root-owned
    regular file that nobody can rewrite, and it must parse as a currently
    valid X.509 certificate. The returned serial is the recipient identity
    later matched against the encrypted envelope.
    """
    cert_path = Path(path)
    try:
        cert_stat = cert_path.lstat()
    except OSError as exc:
        raise BackupError(f"backup recipient certificate is missing: {cert_path}") from exc
    if not stat.S_ISREG(cert_stat.st_mode):
        raise BackupError(f"backup recipient certificate is not a regular file: {cert_path}")
    if cert_stat.st_mode & 0o022:
        raise BackupError(f"backup recipient certificate must not be group/world-writable: {cert_path}")
    if os.geteuid() == 0 and cert_stat.st_uid != 0:
        raise BackupError(f"backup recipient certificate must be root-owned: {cert_path}")
    check = _run_openssl(openssl_bin, ["x509", "-in", str(cert_path), "-noout", "-checkend", "0"])
    if check.returncode != 0:
        raise BackupError(f"backup recipient certificate is invalid or expired: {cert_path}")
    der = _run_openssl(openssl_bin, ["x509", "-in", str(cert_path), "-outform", "DER"])
    if der.returncode != 0 or not der.stdout:
        raise BackupError(f"backup recipient certificate could not be read: {cert_path}")
    serial_out = _run_openssl(openssl_bin, ["x509", "-in", str(cert_path), "-noout", "-serial"])
    serial = ""
    if serial_out.returncode == 0:
        text = serial_out.stdout.decode("utf-8", errors="replace").strip()
        if text.startswith("serial="):
            serial = text[len("serial="):].strip().upper()
    if not serial:
        raise BackupError(f"backup recipient certificate has no usable serial: {cert_path}")
    issuer_out = _run_openssl(openssl_bin, ["x509", "-in", str(cert_path), "-noout", "-issuer"])
    if issuer_out.returncode != 0:
        raise BackupError(f"backup recipient certificate issuer could not be read: {cert_path}")
    issuer_text = issuer_out.stdout.decode("utf-8", errors="replace").strip()
    issuer = _normalise_dn(issuer_text.split("=", 1)[1]) if issuer_text.startswith("issuer=") else ""
    if not issuer:
        raise BackupError(f"backup recipient certificate has no usable issuer: {cert_path}")
    return {
        "cert_sha256": hashlib.sha256(der.stdout).hexdigest(),
        "serial": serial,
        "issuer": issuer,
    }


def collect_sources(sources: tuple[str, ...] | list[str] = BACKUP_SOURCES) -> list[dict[str, Any]]:
    """Read every persistent file once; any missing/unreadable file fails closed.

    Nothing is skipped silently: the backup is only complete when all four
    files are present as regular files (never symlinks) and readable.
    """
    collected: list[dict[str, Any]] = []
    for raw_path in sources:
        path = Path(raw_path)
        try:
            file_stat = path.lstat()
        except OSError as exc:
            raise BackupError(f"persistent file is missing: {path}") from exc
        if not stat.S_ISREG(file_stat.st_mode):
            raise BackupError(f"persistent file is not a regular file: {path}")
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError as exc:
            raise BackupError(f"persistent file is not readable: {path}") from exc
        try:
            uname = pwd.getpwuid(file_stat.st_uid).pw_name
        except KeyError:
            uname = str(file_stat.st_uid)
        try:
            gname = grp.getgrgid(file_stat.st_gid).gr_name
        except KeyError:
            gname = str(file_stat.st_gid)
        collected.append({
            "path": str(path),
            "arcname": str(path.relative_to("/")),
            "uid": file_stat.st_uid,
            "gid": file_stat.st_gid,
            "uname": uname,
            "gname": gname,
            "mode": stat.S_IMODE(file_stat.st_mode),
            "mtime": int(file_stat.st_mtime),
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "data": data,
        })
    return collected


def _reserve_plaintext_file(path: Path) -> None:
    """Create the plaintext archive 0600 regardless of the caller's umask.

    A stale archive from an interrupted run is removed first. ``O_EXCL`` plus
    ``O_NOFOLLOW`` means an existing file or symlink is never adopted.
    """
    try:
        path.unlink()
    except OSError:
        pass
    try:
        descriptor = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600,
        )
    except OSError as exc:
        raise BackupError(f"could not create the plaintext archive ({type(exc).__name__})") from exc
    os.close(descriptor)
    if stat.S_IMODE(os.stat(path).st_mode) != 0o600:
        os.chmod(path, 0o600)


def create_archive(sources: list[dict[str, Any]], plaintext_path: str | Path) -> None:
    """Write the PAX archive with exact contents and metadata for restore."""
    try:
        with tarfile.open(plaintext_path, "w", format=tarfile.PAX_FORMAT) as archive:
            for source in sources:
                info = tarfile.TarInfo(name=source["arcname"])
                info.size = source["size"]
                info.mode = source["mode"]
                info.uid = source["uid"]
                info.gid = source["gid"]
                info.uname = source["uname"]
                info.gname = source["gname"]
                info.mtime = source["mtime"]
                info.type = tarfile.REGTYPE
                archive.addfile(info, io.BytesIO(source["data"]))
    except (OSError, tarfile.TarError) as exc:
        raise BackupError(f"could not create the plaintext archive ({type(exc).__name__})") from exc


def verify_archive(plaintext_path: str | Path, sources: list[dict[str, Any]]) -> None:
    """Re-read the archive and prove every source arrived complete and intact."""
    expected = {source["arcname"]: source for source in sources}
    try:
        with tarfile.open(plaintext_path, "r") as archive:
            members = archive.getmembers()
            extracted = {}
            for member in members:
                handle = archive.extractfile(member)
                extracted[member.name] = handle.read() if handle is not None else b""
    except (OSError, tarfile.TarError) as exc:
        raise BackupError(f"plaintext archive could not be re-read ({type(exc).__name__})") from exc
    if {member.name for member in members} != set(expected):
        raise BackupError("plaintext archive does not contain exactly the expected files")
    for member in members:
        source = expected[member.name]
        if not member.isreg():
            raise BackupError(f"archive member is not a regular file: {member.name}")
        if (member.uid, member.gid, member.mode) != (source["uid"], source["gid"], source["mode"]):
            raise BackupError(f"archive member metadata mismatch: {member.name}")
        if hashlib.sha256(extracted[member.name]).hexdigest() != source["sha256"]:
            raise BackupError(f"archive member content mismatch: {member.name}")


def encrypt_archive(
    plaintext_path: str | Path, cert_path: str | Path,
    encrypted_temp_path: str | Path, openssl_bin: str = OPENSSL_BIN,
) -> None:
    """Encrypt the archive to the recipient certificate with AES-256-GCM."""
    result = _run_openssl(openssl_bin, [
        "cms", "-encrypt", "-binary", "-aes-256-gcm",
        "-in", str(plaintext_path), "-out", str(encrypted_temp_path),
        "-recip", str(cert_path), "-outform", "DER",
    ])
    if result.returncode != 0:
        raise BackupError(f"CMS encryption failed (openssl exit {result.returncode})")
    try:
        encrypted_stat = os.stat(encrypted_temp_path)
    except OSError as exc:
        raise BackupError("CMS encryption produced no output file") from exc
    if encrypted_stat.st_size == 0:
        raise BackupError("CMS encryption produced an empty output file")
    os.chmod(encrypted_temp_path, BACKUP_FILE_MODE)
    if os.geteuid() == 0:
        os.chown(encrypted_temp_path, 0, 0)


def verify_encrypted(
    encrypted_path: str | Path, recipient: dict[str, str], openssl_bin: str = OPENSSL_BIN,
) -> None:
    """Prove the envelope parses and is addressed to the validated recipient.

    Full decryptability can only be proven with the private key, which must
    never reach this server. The strongest check available here is a complete
    ASN.1 parse of the CMS structure, a match of the recipient identity
    (issuer distinguished name plus serial number) against the validated
    certificate, and confirmation of the requested cipher.
    """
    try:
        if os.stat(encrypted_path).st_size == 0:
            raise BackupError("encrypted backup is empty")
    except OSError as exc:
        raise BackupError("encrypted backup could not be inspected") from exc
    result = _run_openssl(openssl_bin, [
        "cms", "-inform", "DER", "-in", str(encrypted_path), "-cmsout", "-print",
    ])
    if result.returncode != 0:
        raise BackupError(f"encrypted backup structure could not be parsed (openssl exit {result.returncode})")
    text = result.stdout.decode("utf-8", errors="replace")
    lines = [line.strip() for line in text.splitlines()]
    recipients: list[tuple[str, str]] = []
    for index, line in enumerate(lines[:-1]):
        # issuer and serial are printed as one adjacent pair per recipient.
        if line.startswith("issuer:") and lines[index + 1].startswith("serialNumber:"):
            recipients.append((
                _normalise_dn(line.split(":", 1)[1]),
                lines[index + 1].split(":", 1)[1].strip().removeprefix("0x").upper(),
            ))
    expected = (recipient["issuer"], recipient["serial"].upper())
    if expected not in recipients:
        # The serial alone is not an identity: another certificate can share it.
        raise BackupError("encrypted backup is not addressed to the validated recipient certificate")
    if "aes-256-gcm" not in text:
        raise BackupError("encrypted backup does not use the required AES-256-GCM cipher")


def _write_manifest(directory: Path, backup_name: str, manifest: dict[str, Any]) -> Path:
    """Atomically write the integrity manifest next to the encrypted backup."""
    manifest_path = directory / f"{backup_name}{MANIFEST_SUFFIX}"
    fd, temp_name = tempfile.mkstemp(prefix=f".{manifest_path.name}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, BACKUP_FILE_MODE)
        if os.geteuid() == 0:
            os.chown(temp_name, 0, 0)
        os.replace(temp_name, manifest_path)
        _fsync_dir(directory)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
    return manifest_path


def _finalize_encrypted_backup(
    directory: Path, encrypted_temp_path: Path, manifest: dict[str, Any],
) -> tuple[Path, Path]:
    """Publish the verified ciphertext durably and without ever overwriting.

    Order matters: the ciphertext is flushed before its final name is claimed,
    the directory entry is flushed afterwards, and the manifest is written and
    flushed last. Any failure past the link removes the incomplete backup, so a
    caller never sees a partially durable backup as success.
    """
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for _ in range(MAX_FINALIZE_ATTEMPTS):
        backup_name = f"indtkp-backup-{timestamp}-{secrets.token_hex(4)}{ENCRYPTED_SUFFIX}"
        final_path = directory / backup_name
        manifest_path = directory / f"{backup_name}{MANIFEST_SUFFIX}"
        # Durability before publication: the data must be on disk before the
        # final name can reference it.
        _fsync_file(encrypted_temp_path)
        try:
            os.link(encrypted_temp_path, final_path)
        except FileExistsError:
            continue
        except OSError as exc:
            raise BackupError(f"could not store the encrypted backup ({type(exc).__name__})") from exc
        manifest["backup_file"] = backup_name
        try:
            _fsync_dir(directory)
            manifest_path = _write_manifest(directory, backup_name, manifest)
        except (BackupError, OSError) as exc:
            _discard_incomplete_backup(final_path, manifest_path)
            raise BackupError(
                f"encrypted backup could not be stored durably ({type(exc).__name__})"
            ) from exc
        try:
            os.unlink(encrypted_temp_path)
        except OSError:
            pass
        return final_path, manifest_path
    raise BackupError("could not allocate a unique backup filename")


def _discard_incomplete_backup(*paths: Path) -> None:
    """Remove a backup whose manifest or directory entry could not be made durable."""
    for path in paths:
        try:
            path.unlink()
        except OSError:
            pass
    for directory in {path.parent for path in paths}:
        try:
            _fsync_dir(directory)
        except BackupError:
            pass


def create_backup(
    *, plaintext_path: str | Path,
    backup_dir: str | Path = BACKUP_DIR,
    recipient_cert: str | Path = RECIPIENT_CERT,
    openssl_bin: str = OPENSSL_BIN,
    sources: tuple[str, ...] | list[str] | None = None,
) -> tuple[Path, Path]:
    """Create and verify one encrypted backup; return (backup, manifest) paths.

    The plaintext archive at ``plaintext_path`` is always removed before
    returning or raising, so cleartext never lingers on disk.
    """
    global _ACTIVE_PLAINTEXT
    plaintext = Path(plaintext_path)
    _ACTIVE_PLAINTEXT = plaintext
    try:
        openssl_version = require_openssl_version(openssl_bin)
        directory = ensure_backup_dir(backup_dir)
        _cleanup_stale_temp_files(directory)
        recipient = validate_recipient_cert(recipient_cert, openssl_bin)
        sources = collect_sources(BACKUP_SOURCES if sources is None else sources)
        _reserve_plaintext_file(plaintext)
        create_archive(sources, plaintext)
        verify_archive(plaintext, sources)
        fd, temp_name = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX, dir=directory)
        os.close(fd)
        encrypted_temp = Path(temp_name)
        try:
            encrypt_archive(plaintext, recipient_cert, encrypted_temp, openssl_bin)
            verify_encrypted(encrypted_temp, recipient, openssl_bin)
            manifest = {
                "format": "indtkp-encrypted-backup/1",
                "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "encrypted_sha256": hashlib.sha256(encrypted_temp.read_bytes()).hexdigest(),
                "archive_sha256": hashlib.sha256(plaintext.read_bytes()).hexdigest(),
                "recipient": recipient,
                "openssl": openssl_version,
                "sources": [
                    {
                        "path": source["path"],
                        "arcname": source["arcname"],
                        "uid": source["uid"],
                        "gid": source["gid"],
                        "uname": source["uname"],
                        "gname": source["gname"],
                        "mode": f"{source['mode']:04o}",
                        "size": source["size"],
                        "sha256": source["sha256"],
                    }
                    for source in sources
                ],
            }
            return _finalize_encrypted_backup(directory, encrypted_temp, manifest)
        finally:
            try:
                encrypted_temp.unlink()
            except OSError:
                pass
    finally:
        _ACTIVE_PLAINTEXT = None
        try:
            plaintext.unlink()
        except OSError:
            pass


def _handle_interrupt(signum: int, _frame: Any) -> None:
    """Remove the plaintext archive promptly when interrupted mid-backup."""
    if _ACTIVE_PLAINTEXT is not None:
        try:
            _ACTIVE_PLAINTEXT.unlink()
        except OSError:
            pass
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create one encrypted persistent-data backup.")
    parser.add_argument("--plaintext", required=True, help="path for the temporary plaintext archive")
    parser.add_argument("--backup-dir", default=str(BACKUP_DIR))
    parser.add_argument("--recipient", default=str(RECIPIENT_CERT))
    parser.add_argument("--openssl", default=OPENSSL_BIN)
    args = parser.parse_args(argv)
    signal.signal(signal.SIGINT, _handle_interrupt)
    signal.signal(signal.SIGTERM, _handle_interrupt)
    try:
        backup_path, manifest_path = create_backup(
            plaintext_path=args.plaintext,
            backup_dir=args.backup_dir,
            recipient_cert=args.recipient,
            openssl_bin=args.openssl,
        )
    except BackupError as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    print(f"backup={backup_path.name}")
    print(f"manifest={manifest_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
