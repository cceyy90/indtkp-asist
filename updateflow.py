"""Unprivileged Telegram side of the root-owned, path-triggered updater."""
from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import math
import os
import re
import secrets
import stat
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

STATE_DIR = Path(os.environ.get("INDTKP_STATE_DIR", "/etc/indtkp"))
REQUEST_FILE = STATE_DIR / "update-request.json"
PROCESSING_FILE = STATE_DIR / "update-request.processing.json"
TRANSACTION_FILE = STATE_DIR / "update-transaction.json"
STATUS_FILE = STATE_DIR / "update-status.json"
CHECKPOINT_REQUEST_FILE = STATE_DIR / "update-checkpoint-request.json"
CHECKPOINT_RESULT_FILE = STATE_DIR / "update-checkpoint-result.json"
LOCK_FILE = Path(os.environ.get("INDTKP_UPDATE_LOCK_FILE", "/run/lock/indtkp/update.lock"))
NOTIFY_LOCK = STATE_DIR / "update-notify.lock"
GITHUB_SECRET_FILE = Path(os.environ.get("INDTKP_GITHUB_SECRET_FILE", "/etc/indtkp.github.env"))
UPDATE_PATH_UNIT = Path(os.environ.get("INDTKP_UPDATE_PATH_UNIT", "/etc/systemd/system/indtkp-update.path"))
TERMINAL_STATES = {"succeeded", "failed"}
MAX_STATUS_MESSAGE = 3400
log = logging.getLogger(__name__)
_REAL_ASYNC_SLEEP = asyncio.sleep


PREFLIGHT_DIAGNOSTIC_POLICY = "root:root 0700"


def _assert_private_diagnostic_dir(directory: Path) -> None:
    """Reject anything that is not a real root:root 0700 directory."""
    directory_stat = directory.lstat()
    if (not stat.S_ISDIR(directory_stat.st_mode) or directory_stat.st_uid != 0
            or directory_stat.st_gid != 0 or stat.S_IMODE(directory_stat.st_mode) != 0o700):
        raise PermissionError(
            f"preflight diagnostic directory must be {PREFLIGHT_DIAGNOSTIC_POLICY}"
        )


def ensure_preflight_diagnostic_dir(path: str | Path) -> Path:
    """Create/verify a root-only directory for preflight captures."""
    if os.geteuid() != 0:
        raise PermissionError("preflight diagnostics must be initialized by root")
    directory = Path(path)
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    # Some consumers (systemd's LogsDirectory, the installer, an older release)
    # may have created the directory with another owner or mode. sudo in this
    # service keeps CAP_CHOWN/CAP_DAC_OVERRIDE, so normalize it to the single
    # accepted policy instead of trusting whatever was found on disk.
    directory_stat = directory.lstat()
    if not stat.S_ISDIR(directory_stat.st_mode):
        raise PermissionError(
            f"preflight diagnostic directory must be {PREFLIGHT_DIAGNOSTIC_POLICY}"
        )
    if (directory_stat.st_uid, directory_stat.st_gid) != (0, 0):
        os.chown(directory, 0, 0, follow_symlinks=False)
    if stat.S_IMODE(directory.lstat().st_mode) != 0o700:
        os.chmod(directory, 0o700, follow_symlinks=False)
    _assert_private_diagnostic_dir(directory)
    return directory


def ensure_writable_preflight_diagnostic_dir(path: str | Path) -> Path:
    """Secure the directory and prove this process can really write into it."""
    directory = ensure_preflight_diagnostic_dir(path)
    probe = directory / f".write-probe-{secrets.token_hex(6)}"
    try:
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError as exc:
        # Ownership and mode can look correct while the mount is read-only,
        # which is exactly what an older updater unit looks like.
        raise PermissionError(
            f"preflight diagnostic directory is not writable: {directory}"
        ) from exc
    try:
        os.write(fd, b"probe\n")
    finally:
        os.close(fd)
        try:
            os.unlink(probe)
        except OSError:
            pass
    return directory


def retain_preflight_log(source: str | Path, directory: str | Path, release_rev: str) -> Path:
    """Keep a failed preflight capture as a root-only file; successful logs are discarded."""
    source_path = Path(source)
    directory = Path(directory)
    _assert_private_diagnostic_dir(directory)
    if source_path.parent != directory:
        raise ValueError("preflight capture must be inside its private directory")
    source_stat = source_path.lstat()
    if not stat.S_ISREG(source_stat.st_mode):
        raise ValueError("preflight capture is not a regular file")
    if not re.fullmatch(r"[0-9a-f]{40}", str(release_rev)):
        raise ValueError("invalid release revision")

    # The capture is created by the root updater in this same directory. Set
    # ownership/mode before linking it under its durable diagnostic name.
    os.chmod(source_path, 0o600, follow_symlinks=False)
    if os.geteuid() == 0:
        os.chown(source_path, 0, 0, follow_symlinks=False)
    for _ in range(5):
        name = f"update-preflight-failure-{release_rev}-{secrets.token_hex(6)}.log"
        destination = directory / name
        try:
            os.link(source_path, destination, follow_symlinks=False)
        except FileExistsError:
            continue
        os.unlink(source_path)
        return destination
    raise FileExistsError("could not allocate unique preflight diagnostic name")


def preflight_failure_details(
    output: str, *, diagnostic_path: str | Path | None = None, exit_code: int | None = None,
) -> str:
    """Return safe Telegram text; never forward traceback or arbitrary process output."""
    text = str(output or "")
    path_hint = f" Güvenli tanı kaydı: {diagnostic_path}." if diagnostic_path else ""
    if "Traceback (most recent call last)" in text:
        return (
            "Ön kontrol beklenmeyen bir Python hatasıyla durdu; traceback Telegram'a aktarılmadı."
            f"{path_hint}"
        )

    problems: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("✗ "):
            problem = stripped[2:].strip()
            if problem and problem not in problems:
                problems.append(problem)
    if problems:
        detail = "Ön kontrol sorunları:\n" + "\n".join(f"• {item}" for item in problems)
        if diagnostic_path:
            detail += f"\nAyrıntılı kayıt (yalnızca root): {diagnostic_path}"
        return detail[:MAX_STATUS_MESSAGE]

    if not text.strip():
        code = f" (çıkış kodu {exit_code})" if exit_code is not None else ""
        return f"Ön kontrol{code} çıktı üretmeden başarısız oldu.{path_hint}"
    code = f" (çıkış kodu {exit_code})" if exit_code is not None else ""
    return f"Ön kontrol{code} doğrulama hata satırı üretmeden başarısız oldu.{path_hint}"


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o640)
        if os.geteuid() == 0:
            try:
                import grp
                group = grp.getgrnam("indtkp")
                os.chown(temp_name, 0, group.gr_gid)
            except (KeyError, OSError):
                pass
        os.replace(temp_name, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def read_status() -> dict[str, Any] | None:
    try:
        value = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def read_checkpoint_request() -> dict[str, Any] | None:
    """Read only a well-formed, expiring updater checkpoint request."""
    try:
        value = json.loads(CHECKPOINT_REQUEST_FILE.read_text(encoding="utf-8"))
        request_id = str(value.get("request_id", ""))
        expires_at = float(value.get("expires_at", 0))
        if (not isinstance(value, dict) or not re.fullmatch(r"[0-9a-f]{32}", request_id)
                or not math.isfinite(expires_at) or expires_at <= 0):
            return None
        return {**value, "request_id": request_id, "expires_at": expires_at}
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def write_checkpoint_result(request_id: str, status: str, reason: str = "") -> bool:
    """Durably acknowledge only the exact checkpoint request currently on disk."""
    if status not in {"succeeded", "failed"} or not re.fullmatch(r"[0-9a-f]{32}", request_id):
        return False
    request = read_checkpoint_request()
    if (not request or request["request_id"] != request_id
            or time.time() >= float(request["expires_at"])):
        return False
    try:
        _atomic_json(CHECKPOINT_RESULT_FILE, {
            "request_id": request_id,
            "status": status,
            "reason": str(reason)[:160],
            "updated_at": int(time.time()),
        })
    except OSError:
        return False
    return True


def read_checkpoint_result(request_id: str) -> dict[str, Any] | None:
    """Return an acknowledgement only when its nonce matches this operation."""
    try:
        value = json.loads(CHECKPOINT_RESULT_FILE.read_text(encoding="utf-8"))
        if (not isinstance(value, dict) or value.get("request_id") != request_id
                or value.get("status") not in {"succeeded", "failed"}):
            return None
        return value
    except (OSError, ValueError, TypeError):
        return None


def verify_legacy_shutdown_evidence(
    journal_text: str, *, legacy_confirmed: bool, stop_succeeded: bool,
    unit_inactive: bool, main_code: int, main_status: int,
) -> bool:
    """Verify legacy shutdown only from invocation-scoped, positive lifecycle evidence.

    Old versions have no request-ID acknowledgement. Their normal cursor-saved log
    is positive evidence of persistence, while the drain-timeout warning is a
    hard rejection even though those versions subsequently exit with status zero.
    The caller must fetch logs for the captured systemd InvocationID and supply
    the stop/exit facts; missing or incomplete evidence fails closed.

    Exit acceptance is intentionally narrow: a clean exit (CLD_EXITED/0) is
    accepted, and a systemd stop kill (CLD_KILLED SIGTERM/SIGKILL) is accepted
    only together with the positive cursor-saved log and no drain/failure
    markers. Other exits/crashes remain a hard rejection.
    """
    text = str(journal_text or "")
    if not legacy_confirmed:
        return False
    clean_exit = (main_code == 1 and main_status == 0)
    killed_by_stop = (main_code == 2 and main_status in (9, 15))
    if not stop_succeeded or not unit_inactive or not (clean_exit or killed_by_stop):
        return False
    if "Restart cursor kaydedildi:" not in text:
        return False
    if "Restart drain" in text or "Restart cursor kaydı başarısız" in text:
        return False
    if "suppressed" in text.lower() or "journal begins" in text.lower():
        return False
    return True


def clear_checkpoint_request(request_id: str) -> None:
    """Remove checkpoint artifacts only when they still belong to this request."""
    request = read_checkpoint_request()
    if request and request["request_id"] == request_id:
        try:
            CHECKPOINT_REQUEST_FILE.unlink()
        except OSError:
            pass
    result = read_checkpoint_result(request_id)
    if result:
        try:
            CHECKPOINT_RESULT_FILE.unlink()
        except OSError:
            pass


def clear_expired_checkpoint_request() -> None:
    """Remove only stale/malformed checkpoint artifacts after taking the maintenance lock."""
    request = read_checkpoint_request()
    if request and float(request["expires_at"]) > time.time():
        return
    try:
        CHECKPOINT_REQUEST_FILE.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        return
    try:
        CHECKPOINT_RESULT_FILE.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def try_acquire_maintenance_lock() -> tuple[int | None, str | None]:
    """Claim the shared update/restart/token-rotation lock without waiting."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o660)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        try:
            os.close(lock_fd)
        except (UnboundLocalError, OSError):
            pass
        return None, "Başka bir bakım işlemi (güncelleme, yeniden başlatma veya token yenileme) çalışıyor."
    except OSError:
        return None, "Bakım kilidine erişilemiyor; VPS izinlerini kontrol edin."
    clear_expired_checkpoint_request()
    if (REQUEST_FILE.exists() or PROCESSING_FILE.exists() or TRANSACTION_FILE.exists()
            or CHECKPOINT_REQUEST_FILE.exists()):
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
        return None, "Güncelleme isteği sırada veya kurtarma bekliyor. Önce tamamlanmasını bekleyin."
    status = read_status() or {}
    if status.get("status") in {"queued", "running"}:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
        return None, "Güncelleme zaten sırada veya çalışıyor. Önce tamamlanmasını bekleyin."
    return lock_fd, None


def release_maintenance_lock(lock_fd: int | None) -> None:
    if lock_fd is None:
        return
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def enqueue_update(
    chat_id: int, sender_id: int, *, notify_via_bot_api: bool = False,
) -> tuple[bool, str, str | None]:
    """Queue a fixed update and remember the reply transport for its final result."""
    if not GITHUB_SECRET_FILE.is_file():
        return False, "GitHub erişim sırrı ayarlı değil. SSH ile configure-github-token.sh çalıştırılmalı.", None
    try:
        secret_stat = GITHUB_SECRET_FILE.stat()
    except OSError:
        return False, "GitHub erişim sırrı okunamıyor; root dosya izinlerini kontrol edin.", None
    if secret_stat.st_mode & 0o077:
        return False, "GitHub token dosya izinleri güvenli değil; SSH ile configure-github-token.sh --replace çalıştırın.", None
    if not UPDATE_PATH_UNIT.is_file():
        return False, "VPS güncelleme servisi kurulu değil; install.sh kurulumu tamamlanmalı.", None
    try:
        chat = int(chat_id)
        sender = int(sender_id)
    except (TypeError, ValueError):
        return False, "Komut sohbeti doğrulanamadı; güncelleme isteği oluşturulmadı.", None
    if chat == 0 or sender == 0:
        return False, "Komut sohbeti doğrulanamadı; güncelleme isteği oluşturulmadı.", None

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        lock_fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o660)
    except OSError:
        return False, "Güncelleme kilidine erişilemiyor; VPS yapılandırmasını kontrol edin.", None
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False, "Başka bir güncelleme zaten çalışıyor. Tamamlanmasını bekleyin.", None
        clear_expired_checkpoint_request()
        if (REQUEST_FILE.exists() or PROCESSING_FILE.exists() or TRANSACTION_FILE.exists()
                or CHECKPOINT_REQUEST_FILE.exists()):
            return False, "Bir güncelleme isteği zaten sırada veya kurtarma bekliyor. Lütfen bekleyin.", None
        previous = read_status() or {}
        if previous.get("status") in {"queued", "running"}:
            return False, "Başka bir güncelleme zaten çalışıyor. Tamamlanmasını bekleyin.", None
        request_id = uuid.uuid4().hex
        payload = {
            "request_id": request_id,
            "chat_id": chat,
            "requested_by": sender,
            "created_at": int(time.time()),
        }
        status_payload = {
            **payload,
            "status": "queued",
            "message": "İstek alındı.",
            "notified": False,
            "notify_via_bot_api": bool(notify_via_bot_api),
        }
        _atomic_json(STATUS_FILE, status_payload)
        try:
            _atomic_json(REQUEST_FILE, payload)
        except OSError:
            _atomic_json(STATUS_FILE, {
                **status_payload,
                "status": "failed",
                "message": "Güncelleme isteği kuyruğa yazılamadı.",
                "notified": True,
            })
            raise
        return True, "Güncelleme isteği güvenli şekilde kuyruğa alındı.", request_id
    except OSError:
        return False, "Güncelleme isteği güvenli şekilde yazılamadı.", None
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def update_status_from_cli() -> int:
    """Small, argument-safe state writer for the privileged updater script."""
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("status", choices=("running", "succeeded", "failed"))
    parser.add_argument("--message", required=True)
    parser.add_argument("--old-rev", default="")
    parser.add_argument("--new-rev", default="")
    parser.add_argument("--request-id", default="")
    args = parser.parse_args()
    previous = read_status() or {}
    if not args.request_id or previous.get("request_id") != args.request_id:
        # Manual SSH updates do not alter Telegram notification state.
        return 0
    if args.status == "running" and previous.get("status") not in {"queued", "running"}:
        return 0
    updated = dict(previous)
    updated.update({
        "status": args.status,
        "message": args.message[:MAX_STATUS_MESSAGE],
        "updated_at": int(time.time()),
        "old_rev": args.old_rev[:40],
        "new_rev": args.new_rev[:40],
    })
    try:
        _atomic_json(STATUS_FILE, updated)
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(update_status_from_cli())


async def report_update_result(client: Any, *, private_api: Any = None, interval: float = 2.0) -> None:
    """Deliver terminal status to the originating chat and retry until accepted."""
    while True:
        status = read_status()
        if status and status.get("status") in TERMINAL_STATES and not status.get("notified"):
            lock_fd = None
            try:
                lock_fd = os.open(NOTIFY_LOCK, os.O_CREAT | os.O_RDWR, 0o660)
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    await _REAL_ASYNC_SLEEP(interval)
                    continue
                # Re-read after claiming the notifier lock; another process may have sent it.
                status = read_status()
                if not status or status.get("status") not in TERMINAL_STATES or status.get("notified"):
                    await _REAL_ASYNC_SLEEP(interval)
                    continue
                chat_id = int(status.get("chat_id") or status.get("requested_by") or 0)
                if not chat_id:
                    status["notified"] = True
                    _atomic_json(STATUS_FILE, status)
                    continue
                icon = "✅" if status["status"] == "succeeded" else "❌"
                revision = str(status.get("new_rev") or "")[:12]
                detail = str(status.get("message") or "Güncelleme tamamlandı.")[:MAX_STATUS_MESSAGE]
                text = f"{icon} indtkp güncellemesi: {detail}"
                request_id = str(status.get("request_id") or "")[:12]
                if request_id:
                    text += f"\nİstek: {request_id}"
                if revision:
                    text += f"\nSürüm: {revision}"

                delivered = False
                if status.get("notify_via_bot_api") and private_api is not None:
                    try:
                        from telegram_retry import CLASS_CONTROL, request_context
                        with request_context(CLASS_CONTROL):
                            await private_api.call("sendMessage", {"chat_id": chat_id, "text": text})
                        delivered = True
                    except Exception as exc:
                        log.warning("Güncelleme sonucu özel botla gönderilemedi (%s); kullanıcı hesabına yedeklenecek.",
                                    type(exc).__name__)
                if not delivered:
                    try:
                        await client.send_message(chat_id, text)
                        delivered = True
                    except Exception as exc:
                        log.warning("Güncelleme sonucu Telegram'a gönderilemedi (%s); tekrar denenecek.",
                                    type(exc).__name__)
                if not delivered:
                    await _REAL_ASYNC_SLEEP(interval)
                    continue
                status["notified"] = True
                _atomic_json(STATUS_FILE, status)
            except OSError:
                await _REAL_ASYNC_SLEEP(interval)
            finally:
                if lock_fd is not None:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                    os.close(lock_fd)
        await _REAL_ASYNC_SLEEP(interval)
