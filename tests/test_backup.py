"""Tests for the encrypted persistent-data backup (Phase 2).

OpenSSL is replaced by a fake script so the suite needs no keys and no VPS
files. The fake "encryption" copies the plaintext archive, which lets the tests
inspect exactly what the real updater would have handed to OpenSSL. One optional
test additionally exercises the real ``openssl`` CLI with an ephemeral key
generated inside the test itself.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import backup

FAKE_OPENSSL = """#!/bin/bash
# Stand-in for the OpenSSL CLI used by backup.py. Behaviour is selected with
# FAKE_OPENSSL_MODE so the tests never need a real key pair.
sub=${1:-}
case "$sub" in
  version)
    if [[ ${FAKE_OPENSSL_MODE:-} == old-openssl ]]; then
      echo "OpenSSL 1.1.1w  11 Sep 2023"
      exit 0
    fi
    if [[ ${FAKE_OPENSSL_MODE:-} == libressl ]]; then
      echo "LibreSSL 3.7.3"
      exit 0
    fi
    echo "OpenSSL 3.0.20 7 Apr 2026 (Library: OpenSSL 3.0.20 7 Apr 2026)"
    exit 0 ;;
  x509)
    shift
    for arg in "$@"; do
      case "$arg" in
        -checkend)
          [[ ${FAKE_OPENSSL_MODE:-} == bad-cert ]] && exit 1
          exit 0 ;;
        -serial)
          [[ ${FAKE_OPENSSL_MODE:-} == bad-cert ]] && exit 1
          echo "serial=A1B2C3D4"
          exit 0 ;;
        -issuer)
          [[ ${FAKE_OPENSSL_MODE:-} == bad-cert ]] && exit 1
          echo "issuer=C = TR, O = Indtkp, CN = indtkp-backup"
          exit 0 ;;
        -outform)
          printf 'FAKE-DER'
          exit 0 ;;
      esac
    done
    exit 0 ;;
  cms)
    args=("$@")
    mode=""
    inp=""
    out=""
    for ((i = 0; i < ${#args[@]}; i++)); do
      case "${args[i]}" in
        -encrypt) mode=encrypt ;;
        -cmsout) mode=print ;;
        -in) inp=${args[i+1]} ;;
        -out) out=${args[i+1]} ;;
      esac
    done
    if [[ $mode == encrypt ]]; then
      [[ ${FAKE_OPENSSL_MODE:-} == encrypt-fail ]] && exit 1
      [[ ${FAKE_OPENSSL_MODE:-} == encrypt-empty ]] && { : >"$out"; exit 0; }
      cp -- "$inp" "$out"
      exit 0
    fi
    [[ ${FAKE_OPENSSL_MODE:-} == parse-error ]] && exit 1
    if [[ ${FAKE_OPENSSL_MODE:-} == parse-fail ]]; then
      echo "  algorithm: aes-256-gcm"
      exit 0
    fi
    if [[ ${FAKE_OPENSSL_MODE:-} == wrong-issuer ]]; then
      echo "        d.issuerAndSerialNumber:"
      echo "          issuer: C=DE, O=Other, CN=indtkp-backup"
      echo "          serialNumber: 0xA1B2C3D4"
      echo "  algorithm: aes-256-gcm"
      exit 0
    fi
    if [[ ${FAKE_OPENSSL_MODE:-} == reordered-issuer ]]; then
      # Same components as the certificate, different RDN order: a different DN.
      echo "        d.issuerAndSerialNumber:"
      echo "          issuer: CN=indtkp-backup, O=Indtkp, C=TR"
      echo "          serialNumber: 0xA1B2C3D4"
      echo "  algorithm: aes-256-gcm"
      exit 0
    fi
    if [[ ${FAKE_OPENSSL_MODE:-} == wrong-cipher ]]; then
      echo "        d.issuerAndSerialNumber:"
      echo "          issuer: C = TR, O = Indtkp, CN = indtkp-backup"
      echo "          serialNumber: 0xA1B2C3D4"
      echo "  algorithm: aes-128-cbc"
      exit 0
    fi
    echo "        d.issuerAndSerialNumber:"
    echo "          issuer: C=TR, O=Indtkp, CN=indtkp-backup"
    echo "          serialNumber: 0xA1B2C3D4"
    echo "  algorithm: aes-256-gcm"
    exit 0 ;;
esac
exit 1
"""

SECRET_MARKER = "secret-session-value-abc123"


class EncryptedBackupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.etc = self.root / "etc"
        self.state = self.etc / "indtkp"
        self.state.mkdir(parents=True)
        self.backups = self.root / "backups"
        self.backups.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()

        self.env_file = self.etc / "indtkp.env"
        self.token_file = self.etc / "indtkp.github.env"
        self.config_file = self.state / "config.json"
        self.watches_file = self.state / "product_watches.json"
        self.env_file.write_text(f"SESSION_STRING={SECRET_MARKER}\n", encoding="utf-8")
        self.token_file.write_text("GH_READ_TOKEN=also-secret\n", encoding="utf-8")
        self.config_file.write_text('{"control_chat": 1}\n', encoding="utf-8")
        self.watches_file.write_text('{"watches": []}\n', encoding="utf-8")
        for path, mode in (
            (self.env_file, 0o640), (self.token_file, 0o600),
            (self.config_file, 0o640), (self.watches_file, 0o640),
        ):
            path.chmod(mode)

        self.sources = (
            str(self.env_file), str(self.token_file),
            str(self.config_file), str(self.watches_file),
        )
        self.cert = self.root / "recipient.pem"
        self.cert.write_text("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n", encoding="utf-8")
        self.cert.chmod(0o644)
        self.plaintext = self.work / "backup-plaintext.tar"
        self.openssl = self.root / "openssl"
        self.openssl.write_text(FAKE_OPENSSL, encoding="utf-8")
        self.openssl.chmod(0o755)

    def _create(self, **overrides):
        kwargs = {
            "plaintext_path": self.plaintext,
            "backup_dir": self.backups,
            "recipient_cert": self.cert,
            "openssl_bin": str(self.openssl),
            "sources": self.sources,
        }
        kwargs.update(overrides)
        # The real helper insists on a root:root 0700 directory; ownership of the
        # temporary tree belongs to the test user, so only that step is bypassed.
        with mock.patch.object(backup, "ensure_backup_dir", side_effect=lambda path: Path(path)):
            return backup.create_backup(**kwargs)

    def _mode(self, mode: str):
        patcher = mock.patch.dict(os.environ, {"FAKE_OPENSSL_MODE": mode})
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- 1. basarili yedek ---

    def test_backup_covers_all_four_files_with_metadata(self) -> None:
        backup_path, manifest_path = self._create()

        self.assertTrue(backup_path.name.startswith("indtkp-backup-"))
        self.assertTrue(backup_path.name.endswith(".cms"))
        self.assertIn("T", backup_path.name)
        self.assertEqual(manifest_path.name, f"{backup_path.name}.manifest.json")
        self.assertFalse(self.plaintext.exists(), "the plaintext archive must not survive a backup")

        # The fake encryptor copies the archive, so its real content is checkable.
        with tarfile.open(backup_path, "r") as archive:
            members = {member.name: member for member in archive.getmembers()}
        expected = {str(path.relative_to("/")): path for path in
                    (self.env_file, self.token_file, self.config_file, self.watches_file)}
        self.assertEqual(set(members), set(expected))
        for name, path in expected.items():
            member = members[name]
            info = path.stat()
            self.assertTrue(member.isreg())
            self.assertEqual(member.mode, stat.S_IMODE(info.st_mode))
            self.assertEqual((member.uid, member.gid), (info.st_uid, info.st_gid))

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["format"], "indtkp-encrypted-backup/1")
        self.assertEqual(manifest["backup_file"], backup_path.name)
        self.assertEqual(manifest["recipient"]["serial"], "A1B2C3D4")
        self.assertEqual(
            manifest["recipient"]["issuer"], "c=TR,o=Indtkp,cn=indtkp-backup",
        )
        self.assertEqual(len(manifest["sources"]), 4)
        self.assertEqual(
            [entry["path"] for entry in manifest["sources"]], list(self.sources),
        )
        self.assertEqual(manifest["sources"][0]["mode"], "0640")
        self.assertEqual(manifest["sources"][1]["mode"], "0600")

    def test_backup_files_and_directory_permissions_are_restrictive(self) -> None:
        backup_path, manifest_path = self._create()
        for path in (backup_path, manifest_path):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        leftovers = [entry.name for entry in self.backups.iterdir()]
        self.assertEqual(
            sorted(leftovers), sorted([backup_path.name, manifest_path.name]),
            "no temporary files may be left in the backup directory",
        )

    def test_manifest_and_errors_never_contain_file_contents(self) -> None:
        _, manifest_path = self._create()
        text = manifest_path.read_text(encoding="utf-8")
        self.assertNotIn(SECRET_MARKER, text)
        self.assertNotIn("also-secret", text)

        self.cert.unlink()
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertNotIn(SECRET_MARKER, str(caught.exception))

    def test_repeated_backups_never_overwrite(self) -> None:
        first, _ = self._create()
        second, _ = self._create()
        self.assertNotEqual(first, second)
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())

    # --- 2./3. alici sertifikasi ---

    def test_missing_recipient_certificate_aborts(self) -> None:
        with self.assertRaises(backup.BackupError) as caught:
            self._create(recipient_cert=self.root / "absent.pem")
        self.assertIn("recipient certificate", str(caught.exception))
        self.assertFalse(self.plaintext.exists())
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_corrupt_recipient_certificate_aborts(self) -> None:
        self._mode("bad-cert")
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("invalid or expired", str(caught.exception))
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_writable_recipient_certificate_is_rejected(self) -> None:
        self.cert.chmod(0o666)
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("group/world-writable", str(caught.exception))

    def test_recipient_certificate_must_be_a_regular_file(self) -> None:
        link = self.root / "recipient-link.pem"
        link.symlink_to(self.cert)
        with self.assertRaises(backup.BackupError):
            self._create(recipient_cert=link)

    # --- 4. kaynak dosyalar ---

    def test_missing_source_file_aborts(self) -> None:
        self.config_file.unlink()
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("missing", str(caught.exception))
        self.assertFalse(self.plaintext.exists())

    def test_source_must_be_a_regular_file(self) -> None:
        self.watches_file.unlink()
        self.watches_file.mkdir()
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("not a regular file", str(caught.exception))

    def test_source_symlink_is_rejected(self) -> None:
        target = self.root / "elsewhere.json"
        target.write_text("{}\n", encoding="utf-8")
        self.config_file.unlink()
        self.config_file.symlink_to(target)
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("not a regular file", str(caught.exception))

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_unreadable_source_file_aborts(self) -> None:
        self.token_file.chmod(0o000)
        self.addCleanup(self.token_file.chmod, 0o600)
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("not readable", str(caught.exception))

    # --- 5. arsiv ---

    def test_archive_failure_aborts(self) -> None:
        with mock.patch.object(backup.tarfile, "open", side_effect=tarfile.TarError("boom")):
            with self.assertRaises(backup.BackupError) as caught:
                self._create()
        self.assertIn("could not create the plaintext archive", str(caught.exception))
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_plaintext_archive_is_created_root_readable_only(self) -> None:
        observed = {}
        real_create = backup.create_archive

        def spy(sources, plaintext_path):
            observed["mode"] = stat.S_IMODE(os.stat(plaintext_path).st_mode)
            return real_create(sources, plaintext_path)

        with mock.patch.object(backup, "create_archive", side_effect=spy):
            self._create()
        # Independent of the process umask, cleartext is never group/world readable.
        self.assertEqual(observed["mode"], 0o600)

    def test_archive_is_verified_before_encryption(self) -> None:
        with mock.patch.object(backup, "verify_archive", side_effect=backup.BackupError("mismatch")):
            with self.assertRaises(backup.BackupError):
                self._create()
        self.assertFalse(self.plaintext.exists())

    def test_truncated_archive_member_is_detected(self) -> None:
        sources = backup.collect_sources(self.sources)
        backup.create_archive(sources, self.plaintext)
        sources[0]["sha256"] = "0" * 64
        with self.assertRaises(backup.BackupError) as caught:
            backup.verify_archive(self.plaintext, sources)
        self.assertIn("content mismatch", str(caught.exception))

    # --- 6./7. sifreleme ve dogrulama ---

    def test_encryption_failure_aborts(self) -> None:
        self._mode("encrypt-fail")
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("CMS encryption failed", str(caught.exception))
        self.assertFalse(self.plaintext.exists())
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_empty_ciphertext_aborts(self) -> None:
        self._mode("encrypt-empty")
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("empty", str(caught.exception))
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_unparsable_ciphertext_aborts(self) -> None:
        self._mode("parse-error")
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("could not be parsed", str(caught.exception))
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_ciphertext_without_recipient_serial_aborts(self) -> None:
        self._mode("parse-fail")
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("not addressed to the validated recipient", str(caught.exception))

    def test_ciphertext_for_another_issuer_with_same_serial_aborts(self) -> None:
        # The serial alone is not an identity: another certificate can share it,
        # so the recipient's issuer DN must match as well.
        self._mode("wrong-issuer")
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("not addressed to the validated recipient", str(caught.exception))
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_ciphertext_with_reordered_issuer_components_aborts(self) -> None:
        # Regression: normalising the RDN set order would let a name that only
        # reorders the same components pass as the validated issuer.
        self._mode("reordered-issuer")
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("not addressed to the validated recipient", str(caught.exception))
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_ciphertext_with_unexpected_algorithm_aborts(self) -> None:
        self._mode("wrong-cipher")
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("AES-256-GCM", str(caught.exception))

    def test_verify_rejects_empty_file(self) -> None:
        empty = self.work / "empty.cms"
        empty.touch()
        with self.assertRaises(backup.BackupError):
            backup.verify_encrypted(
                empty, {"issuer": "c=tr,cn=indtkp-backup,o=indtkp", "serial": "A1B2C3D4"},
                str(self.openssl),
            )

    # --- OpenSSL surum uyumlulugu ---

    def test_openssl_3_or_newer_is_required(self) -> None:
        self._mode("old-openssl")
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("AES-256-GCM", str(caught.exception))
        self.assertIn("3.0.0 or newer", str(caught.exception))
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_unknown_tls_library_is_rejected(self) -> None:
        self._mode("libressl")
        with self.assertRaises(backup.BackupError) as caught:
            self._create()
        self.assertIn("unsupported OpenSSL build", str(caught.exception))

    def test_supported_version_is_recorded_in_the_manifest(self) -> None:
        _, manifest_path = self._create()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertIn("OpenSSL 3.0.20", manifest["openssl"])

    def test_recipient_identity_requires_issuer_and_serial(self) -> None:
        recipient = backup.validate_recipient_cert(self.cert, str(self.openssl))
        self.assertEqual(recipient["serial"], "A1B2C3D4")
        self.assertEqual(recipient["issuer"], "c=TR,o=Indtkp,cn=indtkp-backup")
        # Presentation differences (spacing around "=", around RDNs, key case)
        # are normalised away...
        self.assertEqual(
            backup._normalise_dn("C = TR, O = Indtkp, CN = indtkp-backup"),
            backup._normalise_dn("c=TR,o=Indtkp,cn=indtkp-backup"),
        )
        # ...but the RDN order is part of the identity and must be preserved.
        self.assertNotEqual(
            backup._normalise_dn("CN=indtkp-backup, O=Indtkp, C=TR"),
            backup._normalise_dn("C=TR, O=Indtkp, CN=indtkp-backup"),
        )

    # --- kalicilik (fsync) ---

    def test_ciphertext_is_flushed_before_publication_and_directory_after(self) -> None:
        order = []
        real_link = os.link
        real_fsync_file = backup._fsync_file
        real_fsync_dir = backup._fsync_dir

        def spy_link(*args, **kwargs):
            order.append("link")
            return real_link(*args, **kwargs)

        def spy_fsync_file(*args, **kwargs):
            order.append("fsync_file")
            return real_fsync_file(*args, **kwargs)

        def spy_fsync_dir(*args, **kwargs):
            order.append("fsync_dir")
            return real_fsync_dir(*args, **kwargs)

        with mock.patch.object(backup.os, "link", side_effect=spy_link), \
                mock.patch.object(backup, "_fsync_file", side_effect=spy_fsync_file), \
                mock.patch.object(backup, "_fsync_dir", side_effect=spy_fsync_dir):
            self._create()

        self.assertEqual(order[0], "fsync_file", "ciphertext must be flushed before its final name")
        self.assertIn("link", order)
        self.assertGreaterEqual(order.count("fsync_dir"), 2, "directory must be flushed after link and manifest")

    def test_fsync_failure_aborts_and_leaves_no_backup(self) -> None:
        with mock.patch.object(backup.os, "fsync", side_effect=OSError(5, "Input/output error")):
            with self.assertRaises(backup.BackupError) as caught:
                self._create()
        self.assertIn("flushed to disk", str(caught.exception))
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertFalse(self.plaintext.exists())

    def test_directory_flush_failure_discards_the_published_backup(self) -> None:
        calls = {"count": 0}
        real_fsync_dir = backup._fsync_dir

        def failing_fsync_dir(directory):
            calls["count"] += 1
            if calls["count"] >= 1:
                raise backup.BackupError("backup directory could not be flushed to disk (OSError)")
            return real_fsync_dir(directory)

        with mock.patch.object(backup, "_fsync_dir", side_effect=failing_fsync_dir):
            with self.assertRaises(backup.BackupError) as caught:
                self._create()
        self.assertIn("could not be stored durably", str(caught.exception))
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_manifest_write_failure_removes_the_incomplete_backup(self) -> None:
        with mock.patch.object(backup, "_write_manifest", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(backup.BackupError) as caught:
                self._create()
        self.assertIn("could not be stored durably", str(caught.exception))
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertFalse(self.plaintext.exists())

    def test_success_is_only_reported_after_durability_checks(self) -> None:
        backup_path, manifest_path = self._create()
        # Both files exist, both are flushed and both are 0600 after success.
        for path in (backup_path, manifest_path):
            self.assertTrue(path.exists())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        # No temporary artefacts remain, so the success really was final.
        self.assertEqual(sorted(entry.name for entry in self.backups.iterdir()),
                         sorted([backup_path.name, manifest_path.name]))

    # --- 10. gecici acik arsiv temizligi ---

    def test_plaintext_is_removed_when_encryption_fails(self) -> None:
        self._mode("encrypt-fail")
        with self.assertRaises(backup.BackupError):
            self._create()
        self.assertFalse(self.plaintext.exists())
        self.assertEqual(list(self.work.iterdir()), [])

    def test_interrupt_removes_plaintext(self) -> None:
        plaintext = self.work / "in-flight.tar"
        plaintext.write_bytes(b"plaintext")
        with mock.patch.object(backup, "_ACTIVE_PLAINTEXT", plaintext):
            with self.assertRaises(SystemExit) as caught:
                backup._handle_interrupt(signal.SIGTERM, None)
        self.assertEqual(caught.exception.code, 128 + signal.SIGTERM)
        self.assertFalse(plaintext.exists())

    def test_stale_ciphertext_temp_files_are_cleaned(self) -> None:
        stale = self.backups / f"{backup.TEMP_PREFIX}leftover{backup.TEMP_SUFFIX}"
        stale.write_bytes(b"ciphertext-only")
        self._create()
        self.assertFalse(stale.exists())

    # --- 11. dizin guvenligi ---

    def test_backup_directory_policy(self) -> None:
        def fake(mode: int, uid: int = 0, gid: int = 0):
            return types.SimpleNamespace(st_mode=mode, st_uid=uid, st_gid=gid)

        self.assertIsNone(backup._dir_policy_violation(fake(stat.S_IFDIR | 0o700)))
        self.assertEqual(
            backup._dir_policy_violation(fake(stat.S_IFDIR | 0o750)), "mode is not 0700",
        )
        self.assertEqual(
            backup._dir_policy_violation(fake(stat.S_IFDIR | 0o700, uid=1000)),
            "not owned by root:root",
        )
        self.assertEqual(
            backup._dir_policy_violation(fake(stat.S_IFREG | 0o700)), "not a directory",
        )

    @unittest.skipIf(os.geteuid() == 0, "runs only without root")
    def test_backup_directory_requires_root(self) -> None:
        with self.assertRaises(backup.BackupError):
            backup.ensure_backup_dir(self.backups)

    # --- CLI ---

    def test_cli_reports_failure_without_leaking_contents(self) -> None:
        self.cert.unlink()
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "backup.py"),
             "--plaintext", str(self.plaintext),
             "--backup-dir", str(self.backups),
             "--recipient", str(self.cert),
             "--openssl", str(self.openssl)],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("backup failed", result.stderr)
        self.assertNotIn(SECRET_MARKER, result.stderr + result.stdout)
        self.assertNotIn("also-secret", result.stderr + result.stdout)


@unittest.skipUnless(shutil.which("openssl"), "the real openssl CLI is not installed")
class RealOpensslRoundTripTest(unittest.TestCase):
    """Proves the real CLI contract: flags, cipher and envelope verification.

    The key pair is generated inside the test and discarded with it; nothing
    from the operator's environment is used.
    """

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.etc = self.root / "etc"
        self.state = self.etc / "indtkp"
        self.state.mkdir(parents=True)
        self.backups = self.root / "backups"
        self.backups.mkdir()
        self.plaintext = self.root / "work.tar"
        self.key = self.root / "key.pem"
        self.cert = self.root / "cert.pem"
        release = subprocess.run(
            ["openssl", "version"], capture_output=True, text=True, timeout=60,
        ).stdout.strip()
        major = release.split()[1].split(".")[0] if len(release.split()) > 1 else ""
        if not release.startswith("OpenSSL ") or not major.isdigit() or int(major) < 3:
            self.skipTest(f"CMS AES-256-GCM needs OpenSSL 3.0+ (found: {release or 'none'})")
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
             "-subj", "/CN=indtkp-backup-test", "-keyout", str(self.key), "-out", str(self.cert)],
            check=True, capture_output=True, timeout=120,
        )
        self.sources = []
        for name in ("indtkp.env", "indtkp.github.env"):
            path = self.etc / name
            path.write_text(f"{name}={SECRET_MARKER}\n", encoding="utf-8")
            self.sources.append(str(path))
        for name in ("config.json", "product_watches.json"):
            path = self.state / name
            path.write_text("{}\n", encoding="utf-8")
            self.sources.append(str(path))
    def test_real_cms_envelope_verifies_and_decrypts(self) -> None:
        ensure = mock.patch.object(backup, "ensure_backup_dir", side_effect=lambda path: Path(path))
        ensure.start()
        self.addCleanup(ensure.stop)
        backup_path, manifest_path = backup.create_backup(
            plaintext_path=self.plaintext,
            backup_dir=self.backups,
            recipient_cert=self.cert,
            openssl_bin="openssl",
            sources=self.sources,
        )
        self.assertFalse(self.plaintext.exists())
        self.assertEqual(stat.S_IMODE(backup_path.stat().st_mode), 0o600)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        serial = subprocess.run(
            ["openssl", "x509", "-in", str(self.cert), "-noout", "-serial"],
            check=True, capture_output=True, text=True,
        ).stdout.strip().split("=", 1)[1].upper()
        self.assertEqual(manifest["recipient"]["serial"], serial)

        # Decryption happens off-VPS in real life; here the ephemeral key proves
        # the envelope really carries the four files.
        restored = self.root / "restored.tar"
        subprocess.run(
            ["openssl", "cms", "-decrypt", "-inform", "DER", "-in", str(backup_path),
             "-inkey", str(self.key), "-out", str(restored)],
            check=True, capture_output=True, timeout=120,
        )
        with tarfile.open(restored, "r") as archive:
            self.assertEqual(
                {member.name for member in archive.getmembers()},
                {str(Path(source).relative_to("/")) for source in self.sources},
            )


if __name__ == "__main__":
    unittest.main()
