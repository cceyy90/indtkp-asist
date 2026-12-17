"""Süreç yaşam döngüsü: özel kanal durumu ve zamanlanmış yeniden başlatma."""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from collections.abc import Callable
from typing import Any

from telethon import TelegramClient

import appstate
import gitops
import pollcursor
import updateflow
from delivery import _NOTIFY_FLUSH_BUDGET_SECONDS, process_notify_retries
from runtime import Runtime
from telegram_retry import gate_stats
from textutil import humanize

log = logging.getLogger("telegram-filter")


async def private_status_changed(rt: Runtime, status: str, detail: str) -> None:
    """Rutin açılışı sessiz tut; gerçek özel komut arızalarını bildirmeyi sürdür."""
    if status == "running":
        log.info("Özel komutlar hazır: %s", detail)
        return
    if status == "recovered":
        text = "✅ Özel komut kanalı toparlandı; botun özel sohbetinden komut verebilirsin."
    elif status == "webhook":
        text = ("⚠️ Özel komutlar ÇALIŞMIYOR: bildirim botunda bir webhook tanımlı; "
                "getUpdates ile çelişiyor. Webhook'u kaldırıp takipçiyi yeniden başlat "
                "(webhook otomatik silinmez). Komutlar şimdilik Kayıtlı Mesajlar'dan işlenir.")
    elif status == "unauthorized":
        text = ("⚠️ Özel komutlar ÇALIŞMIYOR: bot token'ı geçersiz (401). "
                "NOTIFY_BOT_TOKEN secret'ını BotFather'dan kontrol edip güncelle. "
                "Komutlar şimdilik Kayıtlı Mesajlar'dan işlenir.")
    elif status == "conflict":
        text = ("⚠️ Özel komutlar ÇALIŞMIYOR: aynı bot token'ıyla ikinci bir getUpdates "
                f"tüketicisi var ({detail}). Eski bir çalışma/VM/başka bir proje aynı botu "
                "kullanıyor olabilir; onu kapat. Bu arada komutlar Kayıtlı Mesajlar'dan işlenir.")
    else:
        return
    try:
        await rt.client.send_message(appstate.DESTINATION, text)
    except Exception as exc:  # noqa: BLE001
        log.warning("Özel komut durum uyarısı gruba gönderilemedi: %s", type(exc).__name__)


async def prepare_scheduled_restart(
    rt: Runtime, *, drain_timeout: float = 6.0, require_drained: bool = False,
    notify_flush_budget: float | None = None,
) -> bool:
    """Stop intake, drain bounded in-flight work, then persist one conservative cursor snapshot.

    Update checkpoints may require a complete drain: on timeout, resume the old
    listener and reject the checkpoint rather than handing an in-flight delivery
    to a different release. Existing /restart behavior retains its conservative
    cursor snapshot when ``require_drained`` is false.

    Bildirim retry kuyruğu da bu düzene girer: ``RESTARTING`` açılır açılmaz
    worker yeni deneme başlatmaz; vadesi gelen işler çıkıştan önce
    ``notify_flush_budget`` içinde tek kez denenir (best-effort), süresi dolan
    deneme iptal edilip ``ambiguous`` kaydedilir; ayrıca ``NOTIFY_RETRY_INFLIGHT``
    drain bekleme koşuluna dahildir — yarım kalmış bir retry denemesi checkpoint,
    restart veya SIGTERM tarafından yarıda bırakılmaz.
    """
    lock = getattr(rt, "shutdown_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        rt.shutdown_lock = lock
    async with lock:
        if getattr(rt, "shutdown_prepared", False):
            return True
        appstate.RESTARTING = True
        budget = (
            _NOTIFY_FLUSH_BUDGET_SECONDS if notify_flush_budget is None
            else max(0.0, notify_flush_budget)
        )
        if budget > 0 and appstate.NOTIFY_RETRY_QUEUE:
            try:
                flushed = await process_notify_retries(
                    rt, ignore_due=True, force=True, budget=budget,
                )
                if flushed:
                    log.info("Kapanış öncesi %d bildirim retry işi denendi.", flushed)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - flush, restart'i engellemez
                log.warning("Kapanış öncesi bildirim retry denenemedi: %s: %s",
                            type(exc).__name__, exc)
        deadline = time.monotonic() + max(0.0, drain_timeout)
        while time.monotonic() < deadline and (
            appstate.SOURCE_IN_FLIGHT or rt.poll_delivery_tasks or appstate.NOTIFY_RETRY_INFLIGHT
        ):
            await asyncio.sleep(0.2)
        in_flight = len(appstate.SOURCE_IN_FLIGHT)
        poll_tasks = len(rt.poll_delivery_tasks)
        retry_inflight = len(appstate.NOTIFY_RETRY_INFLIGHT)
        if in_flight or poll_tasks or retry_inflight:
            log.warning("Restart drain %.0fs doldu — %s uçuş + %s poll görevi + %s bildirim retry kaldı.",
                        drain_timeout, in_flight, poll_tasks, retry_inflight)
            if require_drained:
                rt.shutdown_note = (
                    f"drain_timeout: {in_flight} in-flight, {poll_tasks} poll tasks, "
                    f"{retry_inflight} notify retries"
                )
                if not getattr(rt, "sigterm_requested", False):
                    appstate.RESTARTING = False
                return False
        settings_lock = getattr(rt, "settings_lock", None) if require_drained else None
        lock_acquired = False
        if settings_lock is not None:
            try:
                await asyncio.wait_for(settings_lock.acquire(), timeout=max(0.01, drain_timeout))
                lock_acquired = True
            except asyncio.TimeoutError:
                rt.shutdown_note = "settings_busy"
                if not getattr(rt, "sigterm_requested", False):
                    appstate.RESTARTING = False
                return False
        try:
            ok_save, save_note = await pollcursor.cursor_persist_for_restart(rt.store)
        except Exception as exc:  # noqa: BLE001 - don't disconnect after a failed cursor write
            ok_save, save_note = False, f"{type(exc).__name__}: {exc}"
        finally:
            if lock_acquired:
                settings_lock.release()
        rt.shutdown_note = save_note
        if not ok_save:
            # Once systemd has requested termination, keep intake stopped even if
            # a concurrent /restart attempt also fails to persist the cursor.
            if not getattr(rt, "sigterm_requested", False):
                appstate.RESTARTING = False
            log.error("Restart cursor kaydı başarısız; mevcut süreç çalışmaya devam edecek: %s", save_note)
            return False
        rt.shutdown_prepared = True
        log.info("Restart cursor kaydedildi: %s", save_note)
        return True


async def watch_update_checkpoint_requests(
    rt: Runtime, *, poll_interval: float = 0.2, drain_timeout: float = 6.0,
) -> None:
    """Prepare a request-correlated cursor checkpoint while keeping the old process alive.

    A successful checkpoint pauses message intake until the updater stops the
    service. If the updater cancels the request or its short lease expires, the
    old listener resumes. A unique ID prevents a stale acknowledgement from
    authorizing a later release switch.
    """
    handled_request_id = ""
    prepared_request_id = ""
    prepared_expires_at = 0.0
    while True:
        request = updateflow.read_checkpoint_request()
        request_id = str(request.get("request_id", "")) if request else ""
        now = time.time()

        if prepared_request_id and not getattr(rt, "sigterm_requested", False):
            if (request_id != prepared_request_id or now >= prepared_expires_at
                    or now >= float(request.get("expires_at", 0) if request else 0)):
                await resume_after_scheduled_restart_failure(rt)
                log.warning("Güncelleme checkpoint isteği iptal/süre aşımı; eski listener yeniden açıldı.")
                if request_id == prepared_request_id:
                    updateflow.clear_checkpoint_request(prepared_request_id)
                prepared_request_id = ""
                prepared_expires_at = 0.0

        if request and request_id and request_id != handled_request_id:
            handled_request_id = request_id
            if now >= float(request["expires_at"]):
                updateflow.write_checkpoint_result(request_id, "failed", "request_expired")
                updateflow.clear_checkpoint_request(request_id)
            else:
                try:
                    prepared = await prepare_scheduled_restart(
                        rt, drain_timeout=drain_timeout, require_drained=True,
                    )
                except Exception as exc:  # noqa: BLE001 - fail closed; old release stays selected
                    prepared = False
                    rt.shutdown_note = type(exc).__name__
                    if not getattr(rt, "sigterm_requested", False):
                        appstate.RESTARTING = False
                    log.exception("Update cursor checkpoint hazırlanamadı.")
                if prepared:
                    if updateflow.write_checkpoint_result(request_id, "succeeded", "cursor_saved_and_drained"):
                        prepared_request_id = request_id
                        prepared_expires_at = float(request["expires_at"])
                        log.info("Güncelleme cursor checkpoint doğrulandı (request=%s).", request_id)
                    else:
                        await resume_after_scheduled_restart_failure(rt)
                        updateflow.write_checkpoint_result(request_id, "failed", "ack_write_failed")
                else:
                    note = str(getattr(rt, "shutdown_note", ""))
                    if note.startswith("drain_timeout"):
                        reason = "drain_timeout"
                    elif note == "settings_busy":
                        reason = "settings_busy"
                    else:
                        reason = "cursor_persist_failed"
                    updateflow.write_checkpoint_result(request_id, "failed", reason)
        await asyncio.sleep(max(0.05, poll_interval))


async def _disconnect_and_signal_restart(rt: Runtime) -> None:
    """Attempt one Telegram disconnect and always wake main to exit for systemd restart."""
    try:
        client = rt.client
        is_connected = getattr(client, "is_connected", None)
        if not callable(is_connected) or is_connected():
            await client.disconnect()
    except Exception as exc:  # noqa: BLE001 - main exits so systemd can restart
        log.error("Telegram disconnect failed after cursor persistence: %s: %s",
                  type(exc).__name__, exc)
    finally:
        event = getattr(rt, "restart_exit_event", None)
        if event is None:
            event = asyncio.Event()
            rt.restart_exit_event = event
        event.set()


async def disconnect_after_scheduled_restart(rt: Runtime) -> None:
    """SIGTERM and /restart share one disconnect attempt after successful preparation."""
    if not getattr(rt, "shutdown_prepared", False):
        raise RuntimeError("restart exit requested before cursor preparation succeeded")
    task = getattr(rt, "restart_disconnect_task", None)
    if task is None:
        task = asyncio.create_task(_disconnect_and_signal_restart(rt))
        rt.restart_disconnect_task = task
    await asyncio.shield(task)


async def request_user_restart(rt: Runtime, confirmation: Callable[[], Any] | None = None,
                               *, confirmation_timeout: float = 5.0) -> bool:
    """Best-effort confirmation; if cursor preparation succeeded, process exit follows."""
    if not await prepare_scheduled_restart(rt):
        return False
    if confirmation is not None:
        try:
            await asyncio.wait_for(confirmation(), timeout=max(0.0, confirmation_timeout))
        except Exception as exc:  # noqa: BLE001 - confirmation isn't a shutdown prerequisite
            log.warning("Restart confirmation could not be delivered (%s): %s", type(exc).__name__, exc)
    await disconnect_after_scheduled_restart(rt)
    return True


async def resume_after_scheduled_restart_failure(rt: Runtime) -> None:
    """Yeni çalışma başlatılamazsa mevcut süreçte dinlemeye devam eder (RESTARTING kapatılır)."""
    rt.shutdown_prepared = False
    if not getattr(rt, "sigterm_requested", False):
        appstate.RESTARTING = False
    log.warning("Yeni çalışma başlatılamadı; mevcut süreç kaynakları dinlemeye devam edecek.")


async def auto_restart_scheduler(
    client: TelegramClient, destination: Any, pat: str, delay_seconds: int, *,
    prepare_restart: Callable[[], Any] | None = None,
    resume_after_failure: Callable[[], Any] | None = None,
) -> None:  # noqa: ARG001 - dış API uyumu
    """Eski Actions çalışmasını güvenli biçimde devret, sonra yenisini başlat.

    ``prepare_restart`` cursor'ı kalıcılaştırıp devam eden teslimatları
    boşaltmalıdır. Yeni workflow başlatılamazsa ``resume_after_failure`` eski
    sürecin kaynakları dinlemeye devam etmesini sağlar.
    """
    await asyncio.sleep(delay_seconds)
    log.info("Takipçi oturumu yenileniyor (%s doldu).", humanize(delay_seconds))
    if prepare_restart is not None:
        prepared = await prepare_restart()
        if not prepared:
            log.error("Otomatik yenileme iptal: kaynak cursor'ı güvenle kaydedilemedi.")
            return
    ok, detail = await gitops.dispatch_next_run(pat)
    if not ok:
        log.error("Otomatik yenileme başlatılamadı: %s", detail)
        if resume_after_failure is not None:
            await resume_after_failure()


async def heartbeat() -> None:
    """Actions log'unda 'hâlâ dinliyor mu?' sorusunu cevaplayan periyodik satır."""
    while True:
        await asyncio.sleep(1800)
        log.info(
            "Kalp atışı: %s çalışıyor | görülen=%d eşleşen=%d iletilen=%d"
            " | tarama aralığı=%.0f sn (son yoklama %.1f sn, FloodWait=%d)"
            " | Bot API 429=%d (retry bekleme %.1f sn, kilit bekleme %.1f sn)",
            humanize(time.time() - appstate.STARTED_AT), appstate.STATS["seen"], appstate.STATS["matched"], appstate.STATS["forwarded"],
            appstate.POLL_TELEMETRY["interval"], appstate.POLL_TELEMETRY["last_elapsed"], int(appstate.POLL_TELEMETRY["flood_count"]),
            gate_stats(appstate.NOTIFY_BOT_TOKEN)["rate_limit_count"],
            gate_stats(appstate.NOTIFY_BOT_TOKEN)["retry_wait_seconds"],
            gate_stats(appstate.NOTIFY_BOT_TOKEN)["lock_wait_seconds"],
        )


def start_background_tasks(rt: Runtime, auto_restart: bool, restart_minutes: int) -> None:
    """Otomatik yenileme zamanlayıcısını (GH_PAT varsa) ve nabız görevini başlatır."""
    if auto_restart and rt.gh_pat:
        asyncio.create_task(auto_restart_scheduler(
            rt.client, appstate.DESTINATION, rt.gh_pat, max(60, restart_minutes * 60),
            prepare_restart=functools.partial(prepare_scheduled_restart, rt),
            resume_after_failure=functools.partial(resume_after_scheduled_restart_failure, rt),
        ))
    elif auto_restart:
        log.warning("auto_restart açık ama GH_PAT yok; oturum Actions süresi bitince kapanacak.")
    asyncio.create_task(heartbeat())
