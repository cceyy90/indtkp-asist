"""Kaynak mesaj dinleme: olay işleme ve hızlı tarama döngüsü."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from telethon import errors, events, utils
from telethon.tl import functions, types

import appstate
import chatresolve
import composer
import pollcursor
import price_filter
from dedupflow import dedup_after_send, dedup_before_send
from dedupmatch import dedup_offer_key, next_poll_interval, offer_terms, recover_poll_interval
from delivery import deliver
from keywords import matches, normalize
from runtime import Runtime
from sanitize import _as_message, extract_links, is_blank_reply, WORD_TOKEN_RE
from smarttitle import smart_dedup_title

log = logging.getLogger("telegram-filter")


def _source_telemetry(chat_id: int) -> dict[str, Any]:
    """Return content-free in-memory recovery counters for a known source."""
    return appstate.SOURCE_TELEMETRY.setdefault(int(chat_id), {
        "top_message": None, "fetched_id": None, "dispatched_id": None,
        "poll_at": 0.0, "poll_elapsed": 0.0, "poll_error": None,
        "live_count": 0, "last_live_id": None, "last_live_at": 0.0,
    })


async def on_new_message(rt: Runtime, event: events.NewMessage.Event) -> None:
    """Canlı gelen kaynak mesajını süzer (kaynak değilse, hedef/kontrol sohbetiyse, restart sırasında veya hızlı taramada zaten işlenmişse atlar) ve işlenmek üzere process_source_event'e iletir."""
    if event.chat_id not in appstate.SOURCE_IDS or event.chat_id in appstate.CONTROL_IDS:
        return
    if appstate.DESTINATION_ID is not None and event.chat_id == appstate.DESTINATION_ID:
        return  # hedefe kendi gönderdiğimiz mesajı tekrar iletmeyelim
    source_telemetry = _source_telemetry(int(event.chat_id))
    source_telemetry["live_count"] = int(source_telemetry.get("live_count", 0)) + 1
    source_telemetry["last_live_id"] = int(event.id)
    source_telemetry["last_live_at"] = time.time()
    if appstate.RESTARTING:
        return  # bilinçli restart drain — mesaj cursor ile kurtarılır
    if pollcursor.live_event_should_skip(event):
        return  # aynı mesaj hızlı taramayla zaten işlendi
    # cursor ilk katman — ID bazlı tekrar engeli (yalnızca RAM, persist’siz)
    # Yeni grup & ilk poll öncesi race: RAM’de yoksa bootstrap (patlama yok)
    try:
        _cid = int(event.chat_id); _mid = int(event.id)
        if _cid not in appstate.CURSOR_RAM:
            # İlk live update mesajı tek başına güvenli bir başlangıç noktası
            # değildir: update'ler eşzamanlı işlenirken daha eski ID önce
            # gelebilir. Poll, sınırlı/yaş filtreli bootstrap'ı belirleyecek.
            appstate.CURSOR_RAM[_cid] = {"cursor": 0, "pending": set(), "completed": set(),
                                "failed": set(), "failed_at": {}, "initialized": False}
            log.info("Yeni kaynak canlı olayla görüldü; güvenli cursor poll'de belirlenecek: %s", _cid)
        _cur = int(appstate.CURSOR_RAM.get(_cid, {}).get("cursor", 0) or 0)
        if _mid <= _cur:
            return
    except Exception:
        pass
    key = (event.chat_id, event.id)
    appstate.SOURCE_IN_FLIGHT.add(key)
    pollcursor._cursor_mark_pending(int(event.chat_id), int(event.id))
    try:
        await process_source_event(rt, event)
    except BaseException as exc:
        appstate.LIVE_SEEN.pop(key, None)
        appstate.POLL_DISPATCHED.pop(key, None)
        pollcursor._cursor_mark_failed(int(event.chat_id), int(event.id))
        if not isinstance(exc, asyncio.CancelledError):
            log.exception("Canlı/poll mesaj handler'ı başarısız (kaynak=%s, mesaj=%s); cursor retry için tutuldu.",
                          event.chat_id, event.id)
        raise
    finally:
        appstate.SOURCE_IN_FLIGHT.discard(key)


def _only_channel_signature(text: str) -> bool:
    """Metnin tek anlamlı içeriği kanal imzası mı (ürün adı/fiyat/link yok)?"""
    title = price_filter.extract_title(text)
    # Başlık hiç yoksa (salt medya / boş metin) mevcut davranış korunur: böyle
    # iletiler eskisi gibi iletilir. Yalnızca başlık VARSA ve başlık tek başına
    # kanal imzasıysa içerik sayılmaz.
    if title and price_filter._is_channel_signature(title):
        return True
    # TANITIM CÜMLESİ + KANAL İMZASI (5. parti): "Parfüm fiyatları çok iyi,
    # kod hızlı tükenir" (teaser) + "İndirim Kılavuzu" (kanal adı). Ne ürün
    # adı ne fiyat ne link var; başlık seçicisi teaser'ı elediğinde geriye
    # yalnızca çöp satır kalıyordu. Kural DAR: metnin TÜM satırları ya tanıtım
    # cümlesi ya kanal imzası olmalı; tek bir ürün satırı varsa iletilir.
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return False
    # Yalnız emoji/noktalama içeren satır (``🔥``) BİLİNMEZ içeriktir: afiş ya
    # da medya açıklaması olabilir. Eskiden olduğu gibi iletilir.
    if any(not price_filter.norm(price_filter._remove_noise(line)).strip(" ()[]{}.,:;!-?❓")
           for line in lines):
        return False
    for line in lines:
        plain = price_filter.norm(price_filter._remove_noise(line)).strip(" ()[]{}.,:;!-?❓")
        if not (price_filter._is_channel_signature(line)
                or price_filter._is_promo_line(plain)
                or set(plain.split()) <= {"indirim", "kılavuzu", "kilavuzu", "kadın", "kadin",
                                          "erkek", "moda"}):
            return False
    return True


async def process_source_event(rt: Runtime, event: Any) -> None:
    """Bir kaynak mesajı için eşleştirme ve teslim akışı: sayaçlar, kelime/fiyat filtreleri, tekrar birleştirme, teslim ve bildirim."""
    appstate.STATS["seen"] += 1
    source_seen = appstate.STATS.setdefault("source_seen", {})
    if isinstance(source_seen, dict):
        source_seen[event.chat_id] = int(source_seen.get(event.chat_id, 0) or 0) + 1
    text = event.raw_text or ""
    # Exact, content-free teaser only. Any media, URL, hidden link, or button may
    # carry a real deal; fail open rather than suppressing it. Kaynak bu ifadeyi
    # "Yoğun ilgi görüyor 📣" diye yazar: emoji/noktalama karşılaştırmaya girmez.
    # Kelimeler birebir bu üçü olduğundan biçim entity'si (kalın, özel emoji)
    # içerik ekleyemez; bağlantı taşıyan entity'yi ``extract_links`` yakalar.
    msg = _as_message(event)
    teaser = (WORD_TOKEN_RE.findall(normalize(text)) == ["yoğun", "ilgi", "görüyor"]
              and getattr(msg, "media", None) is None
              and not getattr(msg, "reply_markup", None)
              and not extract_links(event))
    if teaser or is_blank_reply(event):
        appstate.STATS["blank_skipped"] = int(appstate.STATS.get("blank_skipped", 0) or 0) + 1
        log.info("İçeriksiz mesaj elendi (chat=%s id=%s): ürün, fiyat ya da bağlantı yok.",
                 event.chat_id, event.id)
        pollcursor._cursor_mark_success(int(event.chat_id), int(event.id))
        return
    # ÜRÜN LİNKİ YOKSA İLETME (kullanıcı kuralı). Kural, içeriği yalnızca kanal
    # imzasından ibaret iletileri hedefler ("ia ❓ / /ia / indirimalarmi Sıcak
    # Fırsatlar" → ne ürün ne fiyat ne link). Ölçüt üçü birden: ürün sayfası
    # bağlantısı YOK, güvenli fiyat YOK, medya YOK ve başlık yalnızca kanal
    # imzası (ya da hiç başlık yok). Böylece linksiz ama fiyatlı/başlıklı ya da
    # görselli gerçek fırsatlar (afiş de bir fırsat olabilir) eskisi gibi
    # iletilir; yalnızca "ia ❓ / /ia / <kaynak adı>" gibi içeriksiz metin
    # elenir.
    if not composer.has_product_link(event) and getattr(msg, "media", None) is None and (
            price_filter.extract_price(text).confidence not in {"high", "medium"}
            and _only_channel_signature(text)):
        appstate.STATS["no_product_link"] = int(appstate.STATS.get("no_product_link", 0) or 0) + 1
        log.info("Ürün linki ve fiyatı yok, iletilmedi (chat=%s id=%s).", event.chat_id, event.id)
        pollcursor._cursor_mark_success(int(event.chat_id), int(event.id))
        return
    if not matches(text, appstate.FILTER_INCLUDE, appstate.FILTER_EXCLUDE, appstate.FILTER_MODE,
                   include_enabled=appstate.FILTER_INCLUDE_ENABLED,
                   exclude_enabled=appstate.FILTER_EXCLUDE_ENABLED):
        appstate.STATS["filtered_out"] = int(appstate.STATS.get("filtered_out", 0) or 0) + 1
        log.debug("Eşleşmedi (chat=%s id=%s).", event.chat_id, event.id)
        pollcursor._cursor_mark_success(int(event.chat_id), int(event.id))
        return

    appstate.STATS["matched"] += 1
    appstate.STATS["last_match"] = time.time()
    source_name = next((item["name"] for item in appstate.SOURCES if item["id"] == event.chat_id), str(event.chat_id))
    appstate.STATS["last_match_source"] = source_name
    log.info("Eşleşti: %s / mesaj %s.", source_name, event.id)

    # Tekrar birleştirme: aynı ürün sorgusu pencere içindeyse gruba yeni mesaj
    # ATILMAZ; ilk mesaja rozet işlenir. Kayıp hedefte yeni bildirim gönderilir.
    # Ürün sorgusu aynı temizlenmiş/gönderilecek içerikten ayıklanır.
    # Product identity must not vary with the optional display-header setting.
    dedup_title = smart_dedup_title(event)
    terms = offer_terms(event) if appstate.DEDUP_ENABLED else (None, "")
    dedup_id = dedup_offer_key(dedup_title, terms) if appstate.DEDUP_ENABLED else None
    if not dedup_id:
        ok, _, _ = await deliver(rt, event, source_name)
        if not ok:
            appstate.LIVE_SEEN.pop((event.chat_id, event.id), None)
            appstate.POLL_DISPATCHED.pop((event.chat_id, event.id), None)
            pollcursor._cursor_mark_failed(int(event.chat_id), int(event.id))
        else:
            pollcursor._cursor_mark_success(int(event.chat_id), int(event.id))
        return
    decision, token, effective_dedup_id = await dedup_before_send(rt, 
        dedup_id, dedup_title, source_name,
        footer_name=source_name if appstate.SOURCE_FOOTER else None,
        offer=terms, event=event,
        source_link=composer.build_message_link(
            event, next((item for item in appstate.SOURCES if item["id"] == event.chat_id), None)),
    )
    if decision == "dup":
        appstate.STATS["deduped"] += 1
        log.info("Tekrar birleştirildi (kaynak=%s): %.60s", source_name, dedup_title)
        pollcursor._cursor_mark_success(int(event.chat_id), int(event.id))
        return
    ok, info = False, None
    try:
        ok, _, info = await deliver(rt, event, source_name)
    finally:
        await dedup_after_send(rt, effective_dedup_id, token, ok, info)
        if not ok:
            appstate.LIVE_SEEN.pop((event.chat_id, event.id), None)
            appstate.POLL_DISPATCHED.pop((event.chat_id, event.id), None)
            pollcursor._cursor_mark_failed(int(event.chat_id), int(event.id))
        else:
            pollcursor._cursor_mark_success(int(event.chat_id), int(event.id))


def dispatch_poll_event(
    rt: Runtime,
    event: Any,
    delivery_slots: asyncio.Semaphore,
    *,
    on_event: Any = None,
) -> asyncio.Task | None:
    """Reserve ``(chat_id, message_id)`` immediately and launch one bounded-slot task.

    Messages are never dropped when pending capacity is reached: returning
    ``None`` leaves the message un-dispatched and behind an un-advanced cursor
    so a later poll round retries it cleanly.
    """
    chat_id = int(event.chat_id)
    mid = int(event.id)
    key = (chat_id, mid)
    capacity = int(getattr(appstate, "POLL_QUEUE_CAPACITY", 128) or 0)
    pending_now = int(appstate.DELIVERY_TELEMETRY.get("pending_tasks", 0) or 0)
    if capacity > 0 and pending_now >= capacity:
        appstate.DELIVERY_TELEMETRY["deferred_by_capacity"] = (
            int(appstate.DELIVERY_TELEMETRY.get("deferred_by_capacity", 0) or 0) + 1
        )
        return None
    if not pollcursor.reserve_poll_task(chat_id, mid):
        return None

    appstate.DELIVERY_TELEMETRY["pending_tasks"] = pending_now + 1
    enqueued_at = appstate.PENDING_TASK_TIMESTAMPS.get(key, time.monotonic())
    handler = on_event if on_event is not None else on_new_message

    async def run_event() -> None:
        active = False
        waiting_counted = True
        clear_dispatch = False
        clear_live = False
        try:
            async with delivery_slots:
                appstate.PENDING_TASK_TIMESTAMPS.pop(key, None)
                if waiting_counted:
                    appstate.DELIVERY_TELEMETRY["pending_tasks"] = max(
                        0, int(appstate.DELIVERY_TELEMETRY.get("pending_tasks", 0) or 0) - 1,
                    )
                    waiting_counted = False
                slot_wait = max(0.0, time.monotonic() - enqueued_at)
                appstate.DELIVERY_TELEMETRY["slot_wait_count"] = (
                    int(appstate.DELIVERY_TELEMETRY.get("slot_wait_count", 0) or 0) + 1
                )
                appstate.DELIVERY_TELEMETRY["slot_wait_total_seconds"] = (
                    float(appstate.DELIVERY_TELEMETRY.get("slot_wait_total_seconds", 0.0) or 0.0) + slot_wait
                )
                if slot_wait > float(appstate.DELIVERY_TELEMETRY.get("slot_wait_max_seconds", 0.0) or 0.0):
                    appstate.DELIVERY_TELEMETRY["slot_wait_max_seconds"] = slot_wait
                active = True
                appstate.DELIVERY_TELEMETRY["active_tasks"] = (
                    int(appstate.DELIVERY_TELEMETRY.get("active_tasks", 0) or 0) + 1
                )
                if appstate.RESTARTING:
                    # Skipped before intake: clear poll dispatch marker so resume retries it.
                    clear_dispatch = True
                    return
                await handler(rt, event)
        except asyncio.CancelledError:
            clear_dispatch = True
            clear_live = True
            raise
        except Exception as exc:  # noqa: BLE001 - tek mesaj hatası taramayı durdurmasın
            clear_dispatch = True
            clear_live = True
            log.warning("Hızlı tarama mesajı işlenemedi (%s): %s", type(exc).__name__, exc)
        finally:
            if waiting_counted:
                appstate.DELIVERY_TELEMETRY["pending_tasks"] = max(
                    0, int(appstate.DELIVERY_TELEMETRY.get("pending_tasks", 0) or 0) - 1,
                )
            if active:
                appstate.DELIVERY_TELEMETRY["active_tasks"] = max(
                    0, int(appstate.DELIVERY_TELEMETRY.get("active_tasks", 0) or 0) - 1,
                )
            pollcursor.release_poll_task(
                chat_id, mid, clear_dispatch=clear_dispatch, clear_live=clear_live,
            )

    try:
        task = asyncio.create_task(run_event())
    except Exception:
        appstate.DELIVERY_TELEMETRY["pending_tasks"] = max(
            0, int(appstate.DELIVERY_TELEMETRY.get("pending_tasks", 0) or 0) - 1,
        )
        pollcursor.release_poll_task(chat_id, mid, clear_dispatch=True, clear_live=True)
        raise

    rt.poll_delivery_tasks.add(task)

    def _on_task_done(done_task: asyncio.Task, _key: tuple[int, int] = key) -> None:
        rt.poll_delivery_tasks.discard(done_task)
        # Defense-in-depth if cancelled before run_event's first step.
        if _key in appstate.SOURCE_PENDING_TASKS:
            if _key in appstate.PENDING_TASK_TIMESTAMPS:
                appstate.DELIVERY_TELEMETRY["pending_tasks"] = max(
                    0, int(appstate.DELIVERY_TELEMETRY.get("pending_tasks", 0) or 0) - 1,
                )
            retryable_exit = done_task.cancelled() or (
                not done_task.cancelled() and done_task.exception() is not None
            )
            pollcursor.release_poll_task(
                _key[0], _key[1], clear_dispatch=retryable_exit, clear_live=retryable_exit,
            )

    task.add_done_callback(_on_task_done)
    return task


async def fast_poll_loop(rt: Runtime) -> None:
    """Kaynakları tek istekle (getPeerDialogs) yoklar; yeni mesajı canlı olayla aynı yoldan işler."""
    input_peers: dict[int, Any] = {}
    failures = 0
    poll_interval = appstate.FAST_POLL_SECONDS
    appstate.POLL_TELEMETRY["interval"] = poll_interval
    log.info("⚡ Hızlı tarama açık: kaynaklar %.0f sn'de bir yoklanacak.", appstate.FAST_POLL_SECONDS)

    delivery_slots = asyncio.Semaphore(max(1, int(getattr(appstate, "DELIVERY_ACTIVE_SLOTS", 4) or 4)))

    source_retry_log_at: dict[tuple[int, str], float] = {}
    source_not_before: dict[int, float] = {}
    source_entity_failures: dict[int, int] = {}
    source_resolution_not_before = 0.0
    source_resolution_attempt = 0
    poll_round = 0

    def defer_source_after_flood(chat_id: int, exc: BaseException, stage: str) -> None:
        telemetry = _source_telemetry(chat_id)
        telemetry["poll_at"] = time.time()
        telemetry["poll_error"] = type(exc).__name__
        wait = max(1, int(getattr(exc, "seconds", 1) or 1)) + 1
        source_not_before[int(chat_id)] = max(
            source_not_before.get(int(chat_id), 0.0), time.monotonic() + wait,
        )
        log.warning("Kaynak taraması FloodWait (%s, kaynak=%s): %s sn ertelendi; diğer kaynaklar sürüyor.",
                    stage, chat_id, wait)

    def should_log_source_retry(chat_id: int, stage: str) -> bool:
        key = (int(chat_id), stage)
        now = time.monotonic()
        last = source_retry_log_at.get(key)
        if last is None or now - last >= 300:
            source_retry_log_at[key] = now
            return True
        return False

    while True:
        try:
            await asyncio.sleep(max(appstate.FAST_POLL_SECONDS, poll_interval))
            if not appstate.FAST_POLL:
                continue
            poll_started = time.monotonic()
            poll_round += 1
            if appstate.SOURCE_FAILURES and time.monotonic() >= source_resolution_not_before:
                await chatresolve.retry_failed_sources(rt.client, rt.store.config)
                if appstate.SOURCE_FAILURES:
                    source_resolution_attempt += 1
                    flood_delay = max((int(getattr(exc, "seconds", 0) or 0)
                                       for _, exc in appstate.SOURCE_FAILURES), default=0)
                    source_resolution_not_before = time.monotonic() + max(
                        flood_delay + 1, min(300, max(3, appstate.FAST_POLL_SECONDS * 5 * (2 ** min(source_resolution_attempt, 5)))),
                    )
                else:
                    source_resolution_attempt = 0
                    source_resolution_not_before = 0.0
            targets: list[tuple[int, Any]] = []
            for chat_id in sorted(appstate.SOURCE_IDS - appstate.CONTROL_IDS):
                if source_not_before.get(chat_id, 0.0) > time.monotonic():
                    continue
                peer = input_peers.get(chat_id)
                if peer is None:
                    try:
                        peer = await rt.client.get_input_entity(chat_id)
                    except errors.FloodWaitError as exc:
                        defer_source_after_flood(chat_id, exc, "entity")
                        continue
                    except Exception as exc:  # noqa: BLE001 - source isolated with bounded retry delay
                        _source_telemetry(chat_id)["poll_error"] = type(exc).__name__
                        attempts = source_entity_failures.get(chat_id, 0) + 1
                        source_entity_failures[chat_id] = attempts
                        delay = max(int(getattr(exc, "seconds", 0) or 0) + 1,
                                    min(300, max(6, int(appstate.FAST_POLL_SECONDS * (2 ** min(attempts, 5))))))
                        source_not_before[chat_id] = time.monotonic() + delay
                        if should_log_source_retry(chat_id, "entity"):
                            log.warning("Hızlı taramada kaynak çözümlenemedi (kaynak=%s): %s; %ss sonra yeniden denenecek.",
                                        chat_id, type(exc).__name__, delay)
                        continue
                    source_entity_failures.pop(chat_id, None)
                    input_peers[chat_id] = peer
                targets.append((chat_id, peer))
            if not targets:
                appstate.POLL_TELEMETRY["last_elapsed"] = time.monotonic() - poll_started
                continue
            dialog_started = time.monotonic()
            dialog_rows = []
            try:
                result = await rt.client(functions.messages.GetPeerDialogsRequest(
                    peers=[types.InputDialogPeer(peer) for _, peer in targets],
                ))
                dialog_rows = list(getattr(result, "dialogs", ()) or ())
            except errors.FloodWaitError:
                raise
            except (OSError, ConnectionError, TimeoutError, asyncio.TimeoutError):
                raise  # transport outage: do not multiply requests against a broken connection
            except Exception as exc:  # noqa: BLE001 - isolate a peer-specific RPC failure
                retryable_per_peer = isinstance(exc, (errors.RPCError, ValueError)) and not isinstance(
                    exc, (errors.ServerError, errors.TimedOutError),
                )
                if not retryable_per_peer:
                    raise
                log.warning("Toplu GetPeerDialogs başarısız (%s); kaynaklar tek tek sorgulanacak.",
                            type(exc).__name__)
                for chat_id, peer in targets:
                    try:
                        single = await rt.client(functions.messages.GetPeerDialogsRequest(
                            peers=[types.InputDialogPeer(peer)],
                        ))
                        dialog_rows.extend(getattr(single, "dialogs", ()) or ())
                    except errors.FloodWaitError as wait_exc:
                        defer_source_after_flood(chat_id, wait_exc, "dialog")
                    except Exception as peer_exc:  # noqa: BLE001 - one bad peer must not stop its neighbors
                        if should_log_source_retry(chat_id, "dialog"):
                            log.warning("GetPeerDialogs başarısız (kaynak=%s, %s); diğer kaynaklar sürüyor.",
                                        chat_id, type(peer_exc).__name__)
            dialog_elapsed = time.monotonic() - dialog_started
            appstate.POLL_TELEMETRY["last_dialog_elapsed"] = dialog_elapsed
            if appstate.RESTARTING:
                appstate.POLL_TELEMETRY["last_elapsed"] = time.monotonic() - poll_started
                await asyncio.sleep(0.5)
                continue
            tops = {}
            for dialog in dialog_rows:
                try:
                    tops[utils.get_peer_id(dialog.peer)] = int(dialog.top_message or 0)
                except Exception:  # noqa: BLE001 - malformed row is isolated to that source
                    continue
            # A successful batch can still omit one peer. Re-query only those peers.
            for chat_id, peer in targets:
                if chat_id in tops or source_not_before.get(chat_id, 0.0) > time.monotonic():
                    continue
                try:
                    single = await rt.client(functions.messages.GetPeerDialogsRequest(
                        peers=[types.InputDialogPeer(peer)],
                    ))
                    for dialog in getattr(single, "dialogs", ()) or ():
                        try:
                            tops[utils.get_peer_id(dialog.peer)] = int(dialog.top_message or 0)
                        except Exception:  # noqa: BLE001
                            continue
                except errors.FloodWaitError as exc:
                    defer_source_after_flood(chat_id, exc, "dialog")
                except Exception as exc:  # noqa: BLE001 - per-source failure only
                    if should_log_source_retry(chat_id, "dialog"):
                        log.warning("Diyalog yenileme başarısız (kaynak=%s, %s); sonraki turda denenecek.",
                                    chat_id, type(exc).__name__)
            events_by_source: dict[int, list[Any]] = {}
            for chat_id, peer in targets:
                if appstate.RESTARTING:
                    break
                telemetry = _source_telemetry(chat_id)
                telemetry["poll_at"] = time.time()
                top = tops.get(chat_id)
                if top is None:
                    telemetry["poll_error"] = "dialog_missing"
                    if should_log_source_retry(chat_id, "dialog"):
                        log.warning("Hızlı tarama yanıtında kaynak diyaloğu yok (kaynak=%s); sonraki turda yeniden denenecek.", chat_id)
                    continue
                telemetry["top_message"] = int(top)
                telemetry["poll_error"] = None
                source_poll_started = time.monotonic()
                cur_entry = appstate.CURSOR_RAM.get(chat_id)
                initializing = cur_entry is None or not cur_entry.get("initialized", True)
                saved_cursor = 0
                if initializing:
                    # Yalnızca ilk kez izlenen kaynakta geçmişi sınırlı bootstrap et.
                    # Persist edilmiş/restart sonrası cursor normal history pagination
                    # ile devam eder; yaş veya 100 mesaj sınırı uygulamaz.
                    # Geçmiş sorgusu hata verirse cursor'ı ilerletme.
                    try:
                        messages = await rt.client.get_messages(
                            peer, limit=appstate.FAST_POLL_BACKFILL_LIMIT, max_id=int(top) + 1,
                        )
                    except errors.FloodWaitError as exc:
                        defer_source_after_flood(chat_id, exc, "bootstrap history")
                        continue
                    except Exception as exc:  # noqa: BLE001 - retry without changing cursor
                        telemetry["poll_error"] = type(exc).__name__
                        telemetry["poll_elapsed"] = time.monotonic() - source_poll_started
                        if should_log_source_retry(chat_id, "bootstrap-history"):
                            log.warning("Başlangıç geçmişi çekilemedi (kaynak=%s): %s: %s; sonraki turda yeniden denenecek.",
                                        chat_id, type(exc).__name__, exc)
                        continue
                    cutoff = time.time() - appstate.FAST_POLL_BACKFILL_MAX_AGE
                    recent = []
                    for message in messages:
                        try:
                            stamp = message.date.timestamp()
                        except Exception:  # noqa: BLE001 - malformed/missing date is not safe to replay
                            continue
                        if stamp >= cutoff:
                            recent.append(message)
                    recent.sort(key=lambda message: int(message.id))
                    st = pollcursor._cursor_ensure(chat_id)
                    known_ids = set(st["pending"]) | set(st["failed"]) | set(st["completed"])
                    known_ids = {int(mid) for mid in known_ids if int(mid) > 0}
                    if not recent:
                        st["cursor"] = max(saved_cursor, min(int(top), min(known_ids) - 1) if known_ids else int(top))
                        st["initialized"] = True
                        st.pop("resume_check", None)
                        pollcursor._cursor_advance(chat_id)
                        telemetry["cursor"] = int(st["cursor"])
                        telemetry["poll_elapsed"] = time.monotonic() - source_poll_started
                        log.info("Yeni kaynak için cursor bootstrap: %s → %s (son %d ileti içinde son %.0f dk'da ileti yok).",
                                 chat_id, st["cursor"], appstate.FAST_POLL_BACKFILL_LIMIT, appstate.FAST_POLL_BACKFILL_MAX_AGE / 60)
                        continue
                    baseline_ids = [int(recent[0].id), *known_ids]
                    # Kayıtlı cursor pencereden yeniyse korunur (aradaki taze mesajlar hâlâ
                    # cursor'dan sonra gelir); pencereden eskiyse pencere başına atlanır.
                    st["cursor"] = max(saved_cursor, max(0, min(baseline_ids) - 1))
                    st["initialized"] = True
                    st.pop("resume_check", None)
                    # Mark stale messages that fall *inside* the recent ID
                    # range as intentionally skipped; otherwise a later
                    # min_id poll could rediscover and deliver them.
                    recent_ids = {int(message.id) for message in recent}
                    for stale_message in messages:
                        stale_id = int(getattr(stale_message, "id", 0) or 0)
                        if stale_id > st["cursor"] and stale_id not in recent_ids:
                            pollcursor._cursor_mark_success(chat_id, stale_id)
                    messages = recent
                    log.info("%s için sınırlı kurtarma: %s → cursor=%s, %d ileti (son %.0f dk).",
                             "Kayıtlı cursor" if saved_cursor else "Yeni kaynak", chat_id, st["cursor"], len(messages),
                             appstate.FAST_POLL_BACKFILL_MAX_AGE / 60)
                    cur = int(st["cursor"])
                else:
                    cur = int(cur_entry.get("cursor", 0) or 0)
                    # top_message is a useful fast gate, not an acknowledgement.
                    # Periodic history audits catch delayed/stale dialog metadata.
                    if top <= cur and poll_round % 3:
                        continue
                    try:
                        # oldest-first, capped batch: a noisy source cannot
                        # monopolize this pass; remaining IDs stay beyond cursor.
                        messages = await rt.client.get_messages(
                            peer, min_id=cur, limit=appstate.FAST_POLL_BATCH_LIMIT, reverse=True,
                        )
                    except errors.FloodWaitError as exc:
                        defer_source_after_flood(chat_id, exc, "history")
                        continue
                    except Exception as exc:  # noqa: BLE001 - don't move cursor; retry next cycle
                        telemetry["poll_error"] = type(exc).__name__
                        telemetry["poll_elapsed"] = time.monotonic() - source_poll_started
                        if should_log_source_retry(chat_id, "history"):
                            log.warning("Geçmiş çekilemedi (kaynak=%s, cursor=%s): %s: %s; sonraki turda yeniden denenecek.",
                                        chat_id, cur, type(exc).__name__, exc)
                        continue
                    messages = sorted(messages, key=lambda message: int(getattr(message, "id", 0) or 0))
                    # Never age-drop messages after an established cursor. A long
                    # outage remains a backlog and is drained in bounded pages.
                # An ID gap is not evidence of deletion. Ask Telegram for those
                # exact IDs; empty results need repeated checks before terminal
                # unavailable accounting (the API does not distinguish deleted
                # from otherwise inaccessible messages). On RPC failure retain the
                # cursor and retry later; later page messages can still dispatch.
                fetched_ids = {int(getattr(m, "id", 0) or 0) for m in messages if getattr(m, "id", None)}
                if fetched_ids:
                    telemetry["fetched_id"] = max(fetched_ids)
                    st = pollcursor._cursor_ensure(chat_id)
                    cur = int(st["cursor"])
                    first_fetched = min(fetched_ids)
                    already_accounted = (set(st["pending"]) | set(st["failed"]) |
                                         set(st["completed"]) | set(st.get("unavailable", set())))
                    gap_ids = []
                    for gap_id in range(cur + 1, first_fetched):
                        if gap_id not in already_accounted:
                            gap_ids.append(gap_id)
                            if len(gap_ids) >= 100:
                                break  # bound point-verification memory and request size
                    for start in range(0, min(len(gap_ids), 100), 100):
                        batch = gap_ids[start:start + 100]
                        if not batch:
                            continue
                        try:
                            point_results = await rt.client.get_messages(peer, ids=batch)
                        except errors.FloodWaitError as exc:
                            defer_source_after_flood(chat_id, exc, "gap verification")
                            break
                        except Exception as exc:  # noqa: BLE001 - never advance on unverifiable gaps
                            telemetry["poll_error"] = type(exc).__name__
                            if should_log_source_retry(chat_id, "gap verification"):
                                log.warning("History ID boşluğu doğrulanamadı (kaynak=%s, cursor=%s, %s); cursor korunuyor.",
                                            chat_id, cur, type(exc).__name__)
                            break
                        point_messages = [item for item in (point_results or [])
                                          if getattr(item, "id", None) and
                                          not isinstance(item, types.MessageEmpty)]
                        point_ids = {int(item.id) for item in point_messages}
                        messages.extend(point_messages)
                        for gap_id in batch:
                            if gap_id in point_ids:
                                pollcursor._cursor_clear_gap_probe(chat_id, gap_id)
                                continue
                            misses = pollcursor._cursor_note_gap_empty(chat_id, gap_id)
                            if misses >= pollcursor.GAP_EMPTY_RETRY_LIMIT:
                                log.warning("History ID boşluğu çözülemedi (kaynak=%s, mesaj=%s, boş sonuç %d/%d); "
                                            "Telegram silinmiş ve geçici erişilemeyen iletiyi ayırt etmiyor. "
                                            "Diğer iletiler işlenmeye devam eder; cursor bu açık uyarıdan sonra ilerletilecek.",
                                            chat_id, gap_id, misses, pollcursor.GAP_EMPTY_RETRY_LIMIT)
                                terminal_ids = telemetry.setdefault("terminal_unavailable_ids", [])
                                if gap_id not in terminal_ids:
                                    terminal_ids.append(gap_id)
                                    del terminal_ids[:-10]
                                pollcursor._cursor_mark_unavailable(chat_id, gap_id)
                            else:
                                log.warning("History ID şu an erişilemiyor (kaynak=%s, mesaj=%s, boş sonuç %d/%d); "
                                            "terminal saymadan yeniden sorgulanacak, sonraki iletiler bloke edilmiyor.",
                                            chat_id, gap_id, misses, pollcursor.GAP_EMPTY_RETRY_LIMIT)
                    messages = sorted({int(getattr(item, "id", 0) or 0): item for item in messages}.values(),
                                      key=lambda item: int(getattr(item, "id", 0) or 0))
                    pollcursor._cursor_advance(chat_id)
                    cur = int(st["cursor"])
                telemetry["poll_elapsed"] = time.monotonic() - source_poll_started
                telemetry["cursor"] = int(pollcursor._cursor_ensure(chat_id)["cursor"])
                for message in messages:
                    mid = int(getattr(message, "id", 0) or 0)
                    key = (chat_id, mid)
                    current_state = pollcursor._cursor_ensure(chat_id)
                    if (
                        mid <= cur
                        or mid in current_state["completed"]
                        or mid in current_state["pending"]
                        or key in appstate.LIVE_SEEN
                        or key in appstate.SOURCE_IN_FLIGHT
                        or key in appstate.SOURCE_PENDING_TASKS
                        or key in appstate.POLL_DISPATCHED
                    ):
                        continue
                    event = events.NewMessage.Event(message)
                    try:
                        event._set_client(rt.client)
                    except Exception:  # noqa: BLE001 - attach client even without entity cache
                        event._client = rt.client
                    event._fast_poll = True
                    events_by_source.setdefault(chat_id, []).append(event)
            # Interleave dispatch by source: a backlog in the first channel
            # must not put every other source behind it in the delivery lock.
            if not appstate.RESTARTING:
                source_order = sorted(events_by_source)
                capacity_full = False
                while any(events_by_source.values()) and not capacity_full:
                    for chat_id in source_order:
                        pending_events = events_by_source[chat_id]
                        if not pending_events:
                            continue
                        candidate = pending_events.pop(0)
                        task = dispatch_poll_event(rt, candidate, delivery_slots)
                        if task is None:
                            capacity_now = int(getattr(appstate, "POLL_QUEUE_CAPACITY", 128) or 0)
                            if capacity_now > 0 and int(appstate.DELIVERY_TELEMETRY.get("pending_tasks", 0) or 0) >= capacity_now:
                                capacity_full = True
                                break
                            continue
                        _source_telemetry(chat_id)["dispatched_id"] = int(candidate.id)
                        log.info("⚡ Hızlı tarama yeni mesajı yakaladı (kaynak=%s, mesaj=%s).",
                                 chat_id, int(candidate.id))
            # Measure the whole scan pass (entity resolution, dialog request,
            # and all per-source history fetches), not just GetPeerDialogs.
            poll_elapsed = time.monotonic() - poll_started
            appstate.POLL_TELEMETRY["last_elapsed"] = poll_elapsed
            if poll_elapsed >= max(2.0, appstate.FAST_POLL_SECONDS):
                poll_interval = next_poll_interval(poll_interval, poll_elapsed)
                appstate.POLL_TELEMETRY["interval"] = poll_interval
                log.info("Tam hızlı tarama turu %.1f sn sürdü (diyalog isteği %.1f sn); aralık %.0f sn'ye çıkarıldı.",
                         poll_elapsed, dialog_elapsed, poll_interval)
            else:
                recovered = recover_poll_interval(poll_interval, appstate.FAST_POLL_SECONDS)
                if recovered != poll_interval:
                    poll_interval = recovered
                    appstate.POLL_TELEMETRY["interval"] = poll_interval
            failures = 0
        except asyncio.CancelledError:
            raise
        except errors.FloodWaitError as exc:
            wait = max(1, int(getattr(exc, "seconds", 5))) + 1
            poll_interval = next_poll_interval(poll_interval, wait)
            appstate.POLL_TELEMETRY["interval"] = poll_interval
            appstate.POLL_TELEMETRY["flood_count"] += 1
            appstate.POLL_TELEMETRY["last_flood_wait"] = float(wait)
            log.warning("Hızlı tarama FloodWait: %s sn bekleniyor; yeni yoklama aralığı %.0f sn. "
                        "Canlı mesaj dinleme devam ediyor. [bu oturumda tarama FloodWait=%d]",
                        wait, poll_interval, int(appstate.POLL_TELEMETRY["flood_count"]))
            await asyncio.sleep(wait)
        except Exception as exc:  # noqa: BLE001 - geçici hata; canlı olaylar çalışmaya devam eder
            failures += 1
            for chat_id in appstate.SOURCE_IDS - appstate.CONTROL_IDS:
                telemetry = _source_telemetry(chat_id)
                telemetry["poll_at"] = time.time()
                telemetry["poll_error"] = type(exc).__name__
            if failures in {1, 5, 20}:
                log.warning("Hızlı tarama hatası (%s): %s", type(exc).__name__, exc)
            await asyncio.sleep(min(30, 2 * failures))
