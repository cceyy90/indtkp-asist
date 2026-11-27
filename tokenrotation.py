"""Short-lived private-chat flow for rotating the read-only GitHub deploy token."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import appstate
import gitops
import updateflow
from private_bot import PrivateControlEvent

log = logging.getLogger("telegram-filter")
ROTATION_HELPER = Path("/usr/local/sbin/indtkp-rotate-github-token")
PENDING_SECONDS = 300
TOKEN_PATTERN = re.compile(r"^github_pat_[A-Za-z0-9_]{29,245}$")


async def _reply(reply: Callable[[str], Awaitable[Any]], text: str) -> None:
    try:
        await reply(text)
    except Exception as exc:  # noqa: BLE001
        log.warning("Token rotation status could not be sent (%s).", type(exc).__name__)


def _direct_private_chat(event: Any) -> bool:
    try:
        return int(event.chat_id) == int(event.sender_id)
    except (AttributeError, TypeError, ValueError):
        return False


def _authorized_sender(event: Any) -> bool:
    try:
        sender = int(event.sender_id)
    except (AttributeError, TypeError, ValueError):
        return False
    return sender == appstate.SELF_ID or sender in appstate.ADMIN_IDS


async def begin(rt: Any, event: Any) -> tuple[bool, str]:
    """Open an in-memory-only prompt after checking the shared maintenance lock."""
    if not gitops.is_server_deployment():
        return False, "/tokenyenile yalnızca VPS servisinde kullanılabilir."
    if not _direct_private_chat(event) or not _authorized_sender(event):
        return False, "Güvenlik için /tokenyenile yalnızca yetkili adminin özel sohbetinden kullanılabilir."
    if getattr(rt, "token_rotation_state", None):
        return False, "Bir token yenileme oturumu zaten açık. İptal için /iptal gönderin."
    lock_fd, error = updateflow.try_acquire_maintenance_lock()
    if lock_fd is None:
        return False, error or "Başka bir bakım işlemi sürüyor."
    updateflow.release_maintenance_lock(lock_fd)
    rt.token_rotation_state = {
        "admin_id": int(event.sender_id),
        "chat_id": int(event.chat_id),
        "expires_at": time.monotonic() + PENDING_SECONDS,
        "busy": False,
    }
    return True, (
        "🔐 GitHub Fine-grained PAT yenileme hazır. Yeni `github_pat_…` token'ını "
        "bu özel sohbete tek mesaj olarak gönder; 5 dakika içinde yalnız bir kez kabul edilir.\n"
        "Token mesajı işlemden önce silinmeye çalışılacak; silme başarısız olsa da token "
        "yanıta/loga yazılmaz. İptal etmek için /iptal gönder."
    )


async def delete_sensitive_message(rt: Any, event: Any) -> bool:
    try:
        if isinstance(event, PrivateControlEvent):
            await event.api.call("deleteMessage", {
                "chat_id": int(event.chat_id), "message_id": int(event.id),
            })
        else:
            delete = getattr(event, "delete", None)
            if callable(delete):
                await delete(revoke=True)
            else:
                await rt.client.delete_messages(int(event.chat_id), [int(event.id)], revoke=True)
        return True
    except Exception as exc:  # noqa: BLE001 - Never log message text/token.
        log.warning("Token message deletion was unsuccessful (%s).", type(exc).__name__)
        return False


async def _apply_token(token: str) -> int:
    """Pass token through stdin to a fixed, no-argument sudo helper."""
    proc = await asyncio.create_subprocess_exec(
        "sudo", "-n", str(ROTATION_HELPER),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        _, _ = await asyncio.wait_for(proc.communicate((token + "\n").encode("ascii")), timeout=60)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 4
    return int(proc.returncode or 0)


async def handle_pending(
    rt: Any,
    event: Any,
    raw: str,
    command: str,
    reply: Callable[[str], Awaitable[Any]],
) -> bool:
    """Consume/cancel the active prompt before any ordinary command handler sees it."""
    state = getattr(rt, "token_rotation_state", None)
    if not state:
        return False
    same_actor = (
        int(getattr(event, "sender_id", 0) or 0) == state["admin_id"]
        and int(getattr(event, "chat_id", 0) or 0) == state["chat_id"]
        and _direct_private_chat(event)
    )
    if time.monotonic() > float(state["expires_at"]):
        rt.token_rotation_state = None
        if same_actor:
            warning = ""
            if not command and not await delete_sensitive_message(rt, event):
                warning = " Token mesajı silinemedi ve sohbet geçmişinde kalmış olabilir; gerektiğinde GitHub'da iptal edin."
            await _reply(reply, "⌛ Token yenileme süresi doldu. Yeni bir işlem için /tokenyenile komutunu tekrar gönderin." + warning)
            return True
        return False
    if same_actor and command == "/iptal":
        rt.token_rotation_state = None
        await _reply(reply, "↩️ Token yenileme iptal edildi; eski token değişmedi.")
        return True
    if command:
        await _reply(reply, "⏳ Token yenileme bekliyor. Token'ı gönder veya önce /iptal yaz; bakım komutları bu sırada duraklatıldı.")
        return True
    if not same_actor:
        return True
    if state.get("busy"):
        await _reply(reply, "⏳ Token doğrulaması sürüyor; bekleyin.")
        return True
    state["busy"] = True
    token = raw.strip()
    try:
        deleted = await delete_sensitive_message(rt, event)
        if time.monotonic() > float(state["expires_at"]):
            rt.token_rotation_state = None
            await _reply(reply, "⌛ Yenileme süresi doldu. Token mesajı silinmiş olabilir; yeni /tokenyenile akışı başlatın.")
            return True
        if not TOKEN_PATTERN.fullmatch(token):
            rt.token_rotation_state = None
            await _reply(reply, "❌ Token biçimi kabul edilmedi. Yalnız Fine-grained `github_pat_…` token gönderin; token yanıtlanmadı ve eski token korundu.")
            return True
        try:
            result = await _apply_token(token)
        except Exception as exc:  # noqa: BLE001 - no token or subprocess text in logs
            log.error("Token rotation helper could not run (%s).", type(exc).__name__)
            result = 4
        if result == 0:
            message = "✅ Yeni GitHub token'ı `main` salt-okunur erişiminde doğrulandı ve güvenli şekilde etkinleştirildi."
        elif result == 2:
            message = "❌ GitHub erişimi doğrulanamadı; eski token korundu. Yeni token'ın repo erişimini, izin ve süresini kontrol edin."
        elif result == 3:
            message = "⏳ Güncelleme/token bakımı sürüyor veya sırada. Eski token korundu; işlem bitince tekrar deneyin."
        else:
            message = "⚠️ Token yenileme tamamlanamadı veya sonucu doğrulanamadı. Eski token'ın durumunu değiştirmeden varsaymayın; /guncelle öncesi SSH'den kontrol edin."
        if not deleted:
            message += "\n⚠️ Telegram token mesajı otomatik silinemedi; sohbet geçmişinde kalmış olabilir. Sohbeti temizleyin ve token'ı gerektiğinde yeniden üretin."
        await _reply(reply, message)
    finally:
        token = ""
        rt.token_rotation_state = None
    return True
