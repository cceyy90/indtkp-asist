"""Fırsat teslimi: hedefe kopyalama/iletme, bot bildirimi ve yeniden deneme."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from typing import Any

from telethon import errors, events
from telethon.tl import types

import appstate
import botapi
import composer
from botentities import (
    bot_api_entities,
    bot_media_descriptor,
    composed_has_content,
    media_buffer,
    media_upload_name,
    reupload_attributes,
    source_name_entity,
)
from constants import BOT_API_MEDIA_LIMIT_MB, CAPTION_LIMIT, MESSAGE_LIMIT
from dmcontrol import enqueue_private_offer
from producttitle import _search_query
from runtime import Runtime
from sanitize import first_sent_entities, first_sent_text, sanitize_message, sent_message_ids
from searchbuttons import build_inline_keyboard

log = logging.getLogger("telegram-filter")

_DELIVERY_STATE_MAX = 5000
_AMBIGUOUS_ERROR_NAMES = (
    "TimeoutError",
    "ConnectionError",
    "ConnectionResetError",
    "ConnectionAbortedError",
    "BrokenPipeError",
    "URLError",
    "OSError",
    "IncompleteRead",
    "RemoteDisconnected",
    "SSLError",
)


class _AmbiguousDetail(str):
    """``str`` detail marker indicating an uncertain transport result."""

    ambiguous = True


def _delivery_key(event: Any) -> tuple[int, int] | None:
    try:
        cid = getattr(event, "chat_id", None)
        mid = getattr(event, "id", None)
        if cid is None or mid is None or isinstance(cid, bool) or isinstance(mid, bool):
            return None
        return (int(cid), int(mid))
    except (TypeError, ValueError):
        return None


def _is_ambiguous_result(result: Any, detail: Any) -> bool:
    if bool(getattr(result, "ambiguous", False)) or bool(getattr(detail, "ambiguous", False)):
        return True
    text = str(detail or "").strip()
    if text.startswith("HTTP "):
        return False
    return text in _AMBIGUOUS_ERROR_NAMES


def _is_retryable_gateway_detail(detail: Any, ambiguous: bool) -> bool:
    if ambiguous:
        return False
    text = str(detail or "")
    return any(f"HTTP {status}:" in text for status in (502, 503, 504))


def _save_delivery_state(key: tuple[int, int] | None, state: dict[str, Any]) -> None:
    if key is None:
        return
    state["updated_at"] = time.time()
    appstate.DELIVERY_STATE[key] = state
    appstate.DELIVERY_STATE.move_to_end(key)
    while len(appstate.DELIVERY_STATE) > _DELIVERY_STATE_MAX:
        appstate.DELIVERY_STATE.popitem(last=False)


def _info_from_delivery_state(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "mode": state.get("account_mode") or "account",
        "bot": state.get("bot_info") if state.get("bot_status") == "sent" else None,
        "account_ids": list(state.get("account_ids") or []),
        "account_deleted": bool(state.get("account_deleted", False)),
        "account_text": state.get("account_text"),
        "account_entities": state.get("account_entities"),
        "account_status": state.get("account_status", "none"),
        "bot_status": state.get("bot_status", "none"),
    }


async def delete_account_copy(rt: Runtime, sent_ids: Sequence[int], source_name: str) -> bool:
    """Bildirim botu gönderdikten sonra hedefteki hesap kopyasını sil.

    Böylece grupta her fırsat tek mesaj olarak kalır: botun bildirimi
    (telefonuna uyarı düşen mesaj). Bildirim gidemezse kopya SİLİNMEZ;
    mesajsız kalmaktansa iki kopya iyidir. Silme başarısız olursa yalnızca
    uyarı loglanır, ileti yine başarılı sayılır.
    """
    if not sent_ids or appstate.DESTINATION_ID is None:
        return False
    try:
        await rt.client.delete_messages(appstate.DESTINATION, list(sent_ids), revoke=True)
    except Exception as exc:  # noqa: BLE001 - silinemezse mesaj kalsın
        log.warning("Hesap kopyası silinemedi (kaynak=%s): %s: %s",
                    source_name, type(exc).__name__, exc)
        return False
    appstate.STATS["cleaned"] += 1
    log.info("Hesap kopyası silindi (%d mesaj); grupta bot bildirimi kaldı (kaynak=%s).",
             len(sent_ids), source_name)
    return True


def source_of(rt: Runtime, event: events.NewMessage.Event) -> dict[str, Any] | None:
    """Kaynak kaydını bul (kaynak adı, kullanıcı adı, t.me linki için)."""
    return next((item for item in appstate.SOURCES if item["id"] == event.chat_id), None)


def offer_link(rt: Runtime, event: events.NewMessage.Event) -> str | None:
    """Mesaj adresi satırı açıksa orijinal mesajın t.me bağlantısını, değilse None döner."""
    return composer.build_message_link(event, source_of(rt, event)) if appstate.MESSAGE_LINK_LINE else None


async def send_forward(rt: Runtime, event: events.NewMessage.Event) -> Any:
    """Mesajı hedefe iletir (forward)."""
    return await rt.client.forward_messages(appstate.DESTINATION, event.message, from_peer=event.chat_id)


async def send_copy(rt: Runtime, event: events.NewMessage.Event) -> Any:
    """Mesajı biçimiyle birlikte yeniden gönder.

    Gizli hyperlink'ler entity olarak korunur. Kaynaktaki ``reply_markup``
    kullanıcı hesabından gönderilemediği için (inline klavyeler yalnızca
    botlara açıktır) buton linkleri metne yazılır. Orijinal mesajın adresi
    en alttaki kaynak adının içine gömülür (ad yazılamazsa
    ``🔗 Mesajı Gör: <t.me>`` satırı geri gelir).
    """
    message = event.message
    media = getattr(message, "media", None)
    is_webpage = isinstance(media, types.MessageMediaWebPage)
    link = offer_link(rt, event)
    source_record = source_of(rt, event)
    footer_name = (source_record or {}).get("name") if appstate.SOURCE_FOOTER else None
    if media and not is_webpage:
        composed = composer.compose_message(
            event, limit=CAPTION_LIMIT - 24, link_kinds=appstate.LINK_KINDS,
            message_link=link, source_name=footer_name,
        )
        return await rt.client.send_file(
            appstate.DESTINATION,
            media,
            caption=composed["text"],
            formatting_entities=composed["entities"],
            force_document=False,
        )
    composed = composer.compose_message(
        event, limit=MESSAGE_LIMIT - 100, link_kinds=appstate.LINK_KINDS,
        message_link=link, source_name=footer_name,
    )
    return await rt.client.send_message(
        appstate.DESTINATION,
        composed["text"],
        formatting_entities=composed["entities"],
        link_preview=False,
    )


async def send_media(rt: Runtime, event: events.NewMessage.Event) -> Any:
    """Medyayı indirip hedefe SIFIRDAN yükle (forward kısıtını atlar).

    Önemli: indirilen veriyi düz ``bytes`` olarak ``send_file``a vermek
    fotoğrafın "unnamed" adlı bir belgeye dönüşmesine yol açar (Telethon
    dosya adını ``getattr(file, 'name', 'unnamed')`` ile tahmin eder).
    Bu yüzden uzantılı isimli bir akış kullanılır.
    """
    message = event.message
    if not getattr(message, "media", None) or isinstance(message.media, types.MessageMediaWebPage):
        raise ValueError("mesajda indirilebilir medya yok")
    size = getattr(getattr(message, "file", None), "size", None) or 0
    if appstate.MAX_MEDIA_MB and size and size > appstate.MAX_MEDIA_MB * 1024 * 1024:
        raise ValueError(f"medya {size // (1024 * 1024)} MB, sınır {appstate.MAX_MEDIA_MB} MB")
    data = await rt.client.download_media(message, bytes)
    if not data:
        raise ValueError("medya indirilemedi")
    # Aynı teslim içinde bildirim botu da aynı medyayı kullanacaksa
    # ikinci kez indirilmesin (bkz. notify_offer).
    _media_cache = appstate.MEDIA_DOWNLOAD_CACHE.get()
    if _media_cache is not None:
        try:
            _media_cache[(int(event.chat_id), int(event.id))] = data
        except (TypeError, ValueError):
            pass
    source_record = source_of(rt, event)
    footer_name = (source_record or {}).get("name") if appstate.SOURCE_FOOTER else None
    composed = composer.compose_message(
        event, limit=CAPTION_LIMIT - 24, link_kinds=appstate.LINK_KINDS,
        message_link=offer_link(rt, event), source_name=footer_name,
    )
    return await rt.client.send_file(
        appstate.DESTINATION,
        media_buffer(data, media_upload_name(message)),
        caption=composed["text"] or None,
        formatting_entities=composed["entities"],
        attributes=reupload_attributes(message),
        force_document=False,
    )


async def send_text_only(rt: Runtime, event: events.NewMessage.Event) -> Any:
    """Forward/kopya/medya yolları başarısız olduğunda yalnızca metni (gizli linkler ve kaynak adı dahil) gönderir."""
    # Gövdeye ek olarak gizli linkler (varsa) ve kaynak adına gömülü mesaj
    # adresi eklenir; ürün linki bir şekilde kaçsa bile tek dokunuşla fırsata
    # ulaşılır (ad yazılamazsa "🔗 Mesajı Gör" satırı geri gelir).
    source_record = source_of(rt, event)
    footer_name = (source_record or {}).get("name") if appstate.SOURCE_FOOTER else None
    composed = composer.compose_message(
        event, limit=MESSAGE_LIMIT - 400, link_kinds=appstate.LINK_KINDS,
        message_link=offer_link(rt, event), source_name=footer_name,
    )
    if not composed_has_content(composed):
        raise ValueError("mesajda metin yok")
    has_media = bool(getattr(event.message, "media", None))
    note = "\n\n⚠️ Kaynak medyayı korumalı işaretlediği için medya iletilemedi." if has_media else ""
    return await rt.client.send_message(
        appstate.DESTINATION,
        composed["text"] + note,
        formatting_entities=composed["entities"],
        link_preview=False,
    )


async def send_link_card(rt: Runtime, event: events.NewMessage.Event) -> Any:
    """Son çare: kaynak adı + t.me bağlantısı. Ekranda görülebilir tek şey budur."""
    link = composer.build_message_link(event, source_of(rt, event))
    if not link:
        raise ValueError("bu sohbet türü için t.me bağlantısı üretilemiyor")
    source_record = source_of(rt, event)
    footer_name = (source_record or {}).get("name") if appstate.SOURCE_FOOTER else None
    composed = composer.compose_message(
        event, limit=2000, link_kinds=appstate.LINK_KINDS,
        message_link=link, source_name=footer_name,
        hidden_links=False,  # bu ileti biçimsiz gider; URL metinde görünmeli
    )
    if composed_has_content(composed):
        body = composed["text"]
    else:
        body = f"🔗 {appstate.STATS['last_match_source'] or 'kaynak'} kanalındaki mesaj:\n{link}"
        if composed["appendix"]:
            body += f"\n{composed['appendix']}"
        body += "\n(medya korumalı olduğu için iletilemedi, bağlantıdan açabilirsin)"
    return await rt.client.send_message(appstate.DESTINATION, body[:MESSAGE_LIMIT], link_preview=False)


async def send_account_with_retry(rt: Runtime, mode: str, event: Any) -> Any:
    """Seçili yöntemle hesap üzerinden gönderir; FloodWait/SlowMode olursa bekleyip aynı fırsatı yeniden dener (gönderimler kilitle sıraya girer)."""
    # Account fallback must not silently drop an offer on FloodWait either.
    # Keep other offer sends behind this wait rather than stampeding Telegram.
    async with rt.account_send_lock:
        while True:
            try:
                return await rt.senders[mode](event)
            except (errors.FloodWaitError, errors.SlowModeWaitError) as exc:
                wait = max(1, exc.seconds) + 1
                log.warning("Hesap gönderimi hız sınırı (%s): %s sn beklenip aynı fırsat yeniden denenecek.",
                            mode, wait)
                await asyncio.sleep(wait)


async def notify_offer(rt: Runtime, 
    event: events.NewMessage.Event, source_name: str,
) -> tuple[bool, dict[str, Any]]:
    """Bildirim botuyla fırsatın kopyasını at; (gönderildi_mi, bilgi) döner.

    Tasarım (basit düzen): en üstte ÜST SATIR — ``smart_header`` açıksa
    ``₺56 — ürün adı`` (fiyat en başta; fiyat yoksa ``❓ — ürün adı``),
    kapalıysa ürün başlığı →
    altında mesaj OLDUĞU GİBİ → gizli link ekleri (varsa) →
    "🔗 Mesajı Gör: <t.me linki>" → en altta kaynak grup adı
    (etiketsiz, linksiz, yalnızca kalın).
    Tekrarlı paylaşımlarda kaynak grup adı satırı kaldırılır ve yerine
    çoklu paylaşım notu yazılır (bkz. ``_dedup_apply_badge``).

    Arama düğmeleri (Google Alışveriş / Akakçe / Cimri) kaynak mesajdan
    ayıklanan FİYATSIZ adla kurulur; üst satıra yazılan fiyat arama
    sorgusuna taşınmaz. Metin gönderiminde Telegram bağlantı önizlemesi
    kapalıdır; ürün bağlantısı ve tıklanabilirliği korunur, mesajın altında
    ikinci bir Amazon ürün kartı oluşmaz.

    Dönen ilk değer, tek mesaj modunda hesap kopyasının silinip
    silinmeyeceğini belirler (bkz. delete_account_copy). İkinci değer,
    tekrar birleştirmenin rozet işleyebilmesi için gönderilen bot
    mesajının kimlik/bilgi sözlüğüdür (boş olabilir).
    """
    no_info: dict[str, Any] = {}
    if not appstate.NOTIFY_BOT_TOKEN or appstate.DESTINATION_ID is None:
        return False, no_info, ""
    message_link = offer_link(rt, event)
    footer_name = source_name if appstate.SOURCE_FOOTER else None

    descriptor = bot_media_descriptor(event) if appstate.NOTIFY_MEDIA else None
    if descriptor is not None:
        limit_mb = min(BOT_API_MEDIA_LIMIT_MB.get(descriptor["kind"], 50),
                       appstate.MAX_MEDIA_MB or BOT_API_MEDIA_LIMIT_MB.get(descriptor["kind"], 50))
        if descriptor["size"] and descriptor["size"] > limit_mb * 1024 * 1024:
            log.info("Bildirim medyası %s MB, sınır %s MB → metin olarak gönderilecek.",
                     descriptor["size"] // (1024 * 1024), limit_mb)
            descriptor = None

    if descriptor is not None:
        composed = composer.compose_message(
            event, limit=CAPTION_LIMIT - 24, link_kinds=appstate.BOT_LINK_KINDS,
            message_link=message_link, source_name=footer_name, has_keyboard=True,
            source_name_url=message_link,
        )
        entities = bot_api_entities(composed["message"], composed["content"]) + source_name_entity(composed)
        keyboard = build_inline_keyboard(event, body_text=composed["text"], body_entities=entities)
        t_media = time.perf_counter()
        # Yedek zincirde (send_media) aynı teslim içinde indirildiyse
        # yeniden indirme; önbellek yalnızca bu deliver() bağlamında yaşar.
        data = None
        _media_cache = appstate.MEDIA_DOWNLOAD_CACHE.get()
        if _media_cache is not None:
            try:
                data = _media_cache.get((int(event.chat_id), int(event.id)))
            except (TypeError, ValueError):
                data = None
        if data is None:
            try:
                data = await rt.client.download_media(event.message, bytes)
            except Exception as exc:  # noqa: BLE001 - medya inmezse bildirim yine gitsin
                log.warning("Bildirim medyası indirilemedi (%s): %s", type(exc).__name__, exc)
                data = None
        t_downloaded = time.perf_counter()
        if data:
            log.info("⏱ Bildirim medyası: %s, %.1f MB, indirme %.1f sn.",
                     descriptor["kind"], len(data) / (1024 * 1024), t_downloaded - t_media)
            appstate.MEDIA_TIMING.set({"kind": descriptor["kind"], "mb": len(data) / (1024 * 1024),
                              "download": t_downloaded - t_media, "upload": 0.0})
            send_result = await botapi.send_bot_media(
                appstate.NOTIFY_BOT_TOKEN, appstate.DESTINATION_ID,
                kind=descriptor["kind"], filename=descriptor["filename"],
                mime_type=descriptor["mime"], data=data,
                caption=composed["text"], entities=entities, keyboard=keyboard,
            )
            ok, detail = send_result
            if ok:
                upload_seconds = time.perf_counter() - t_downloaded
                log.info("Bildirim gönderildi (medya: %s, kaynak: %s, yükleme %.1f sn).",
                         descriptor["kind"], source_name, upload_seconds)
                timing = appstate.MEDIA_TIMING.get()
                if timing:
                    timing["upload"] = upload_seconds
                return True, {
                    "message_id": getattr(send_result, "message_id", None),
                    "kind": "media",
                    "text": composed["text"],
                    "entities": entities,
                    "keyboard": keyboard,
                }, ""
            if _is_ambiguous_result(send_result, detail):
                log.warning(
                    "Bildirim medyası belirsiz ağ sonucuyla döndü (%s) → çift bildirim "
                    "riskine karşı metne düşülmüyor.", detail,
                )
                return False, no_info, _AmbiguousDetail(str(detail))
            log.warning("Bildirim medyası gönderilemedi (%s) → metne düşülüyor.", detail)

    composed = composer.compose_message(
        event, limit=MESSAGE_LIMIT - 200, link_kinds=appstate.BOT_LINK_KINDS,
        message_link=message_link, source_name=footer_name, has_keyboard=True,
        source_name_url=message_link,
    )
    entities = bot_api_entities(composed["message"], composed["content"]) + source_name_entity(composed)
    text = composed["text"] or f"🔔 Yeni fırsat – {source_name}"
    keyboard = build_inline_keyboard(event, body_text=text, body_entities=entities)
    send_result = await botapi.send_bot_ping(
        appstate.NOTIFY_BOT_TOKEN, appstate.DESTINATION_ID, text,
        entities=entities, keyboard=keyboard, link_preview=False,
    )
    ok, detail = send_result
    if ok:
        log.info("Bildirim gönderildi (metin, kaynak: %s).", source_name)
        return True, {
            "message_id": getattr(send_result, "message_id", None),
            "kind": "text",
            "text": text,
            "entities": entities,
            "keyboard": keyboard,
        }, ""
    if _is_ambiguous_result(send_result, detail):
        log.warning("Bildirim belirsiz ağ sonucuyla döndü (%s); körlemesine tekrar denenmeyecek.", detail)
        return False, no_info, _AmbiguousDetail(str(detail))
    log.warning("Bildirim gönderilemedi: %s", detail)
    return False, no_info, str(detail)


async def notify_offer_with_retry(rt: Runtime, 
    event: events.NewMessage.Event, source_name: str,
) -> tuple[bool, dict[str, Any], str]:
    """Explicit gateway failures are retryable; ambiguous network errors are not replayed."""
    retry_delays = (0.5, 2.0)
    for attempt in range(len(retry_delays) + 1):
        sent, info, detail = await notify_offer(rt, event, source_name)
        if sent:
            return True, info, ""
        # Telegram's own request_with_retry already handles 429. A definite
        # 502/503/504 can be retried without retrying timeouts/connection
        # failures whose first send may have been accepted.
        ambiguous = _is_ambiguous_result(None, detail)
        retryable = _is_retryable_gateway_detail(detail, ambiguous)
        if not retryable or attempt >= len(retry_delays):
            return False, info, detail
        delay = retry_delays[attempt]
        log.warning("Bildirim geçici HTTP ağ geçidi hatası; aynı bildirim %.1f sn sonra yeniden denenecek (%d/%d).",
                    delay, attempt + 1, len(retry_delays))
        await asyncio.sleep(delay)
    return False, {}, "yeniden deneme sınırı"


async def deliver(rt: Runtime, 
    event: events.NewMessage.Event, source_name: str,
) -> tuple[bool, str, dict[str, Any]]:
    """Sırayla iletim yollarını dene; ilk başarılı olanı kullan.

    Hesap kopyası ve bot bildirimi ``appstate.DELIVERY_STATE`` içinde ayrı
    durumlar olarak izlenir. Hesap kopyası daha önce başarıyla gittiyse bu
    fonksiyon tekrar çağrıldığında hesap kopyası YENİDEN gönderilmez; yalnızca
    kesin başarısız olmuş bot bildirimi yeniden denenir (belirsiz ağ sonucunda
    çift bildirim riski nedeniyle körlemesine tekrar yapılmaz).

    Üçüncü değer, tekrar birleştirmenin ilk mesaja rozet işleyebilmesi
    için gönderim bilgisidir: ``bot`` (bot mesajı sözlüğü ya da ``None``),
    ``account_ids`` (hesabın gönderdiği mesaj ID'leri),
    ``account_deleted`` (tek mesaj modunda silinip silinmediği),
    ``account_text``/``account_entities`` (hesap iletisinin metni/biçimi).
    """
    last_error = "denenmedi"
    event_key = _delivery_key(event)
    # P5: bu teslim boyunca geçerli medya aktarım bağlamı (kalıcı değil).
    appstate.MEDIA_DOWNLOAD_CACHE.set({})
    t_begin = time.perf_counter()
    try:
        received_lag = max(0.0, time.time() - event.message.date.timestamp())
    except Exception:  # noqa: BLE001 - tarih yoksa ölçüm atlanır
        received_lag = -1.0
    skip_bot = False
    prior_bot_status = "none"
    prior_bot_error = ""

    def note_notification_failure(detail: str = "", *, ambiguous: bool = False) -> None:
        if appstate.NOTIFY_BOT_TOKEN and appstate.DESTINATION_ID is not None:
            appstate.STATS["notification_failed"] = int(appstate.STATS.get("notification_failed", 0) or 0) + 1
            if ambiguous:
                appstate.STATS["notification_ambiguous"] = (
                    int(appstate.STATS.get("notification_ambiguous", 0) or 0) + 1
                )
            log.error(
                "Hedef içeriği iletilmiş olsa da telefon bildirimi %s (kaynak=%s, mesaj=%s, neden=%s); toplam=%d.",
                "belirsiz ağ sonucu verdi" if ambiguous else "başarısız",
                source_name, getattr(event, "id", "?"), detail or "bilinmeyen hata",
                appstate.STATS["notification_failed"],
            )

    def classify_bot_failure(detail: Any) -> tuple[bool, str]:
        ambiguous = _is_ambiguous_result(None, detail)
        if ambiguous:
            return True, "ambiguous"
        if _is_retryable_gateway_detail(detail, ambiguous=False):
            return False, "pending_retry"
        return False, "failed"

    # Hesap kopyası daha önce başarıyla teslim edildiyse ikinci kopya GÖNDERME;
    # yalnızca kesin başarısız bot bildirimini yeniden dene.
    existing = appstate.DELIVERY_STATE.get(event_key) if event_key is not None else None
    existing_bot_status = str(existing.get("bot_status") or "none") if existing else "none"
    existing_bot_error = str(existing.get("bot_error") or "") if existing else ""
    existing_bot_attempts = int(existing.get("bot_attempts", 0) or 0) if existing else 0
    bot_attempts = existing_bot_attempts
    if existing and existing.get("account_status") == "sent":
        existing_mode = str(existing.get("account_mode") or "account")
        bot_status = existing_bot_status
        if bot_status == "sent":
            return True, existing_mode, _info_from_delivery_state(existing)
        if bot_status == "ambiguous":
            log.warning(
                "Hesap kopyası zaten gönderildi; önceki bot bildirimi belirsiz sonuç verdiği "
                "için çift bildirim riskine karşı tekrar denenmiyor (kaynak=%s, mesaj=%s).",
                source_name, getattr(event, "id", "?"),
            )
            return True, existing_mode, _info_from_delivery_state(existing)
        if appstate.NOTIFY_BOT_TOKEN and appstate.DESTINATION_ID is not None:
            existing["bot_attempts"] = existing_bot_attempts + 1
            try:
                bot_sent, bot_info, bot_error = await notify_offer_with_retry(rt, event, source_name)
            except BaseException:
                existing["bot_status"] = "ambiguous"
                _save_delivery_state(event_key, existing)
                raise
            if bot_sent:
                appstate.STATS["notification_sent"] = int(appstate.STATS.get("notification_sent", 0) or 0) + 1
                existing["bot_status"] = "sent"
                existing["bot_info"] = bot_info
                existing["bot_error"] = ""
                if appstate.SINGLE_MESSAGE and not existing.get("account_deleted") and existing.get("account_ids"):
                    existing["account_deleted"] = await delete_account_copy(
                        rt, existing["account_ids"], source_name,
                    )
                _save_delivery_state(event_key, existing)
                log.info(
                    "Bot bildirimi tekrar denemede gönderildi; hesap kopyası yeniden atılmadı (kaynak=%s, mesaj=%s).",
                    source_name, getattr(event, "id", "?"),
                )
            else:
                ambiguous, next_status = classify_bot_failure(bot_error)
                existing["bot_status"] = next_status
                existing["bot_error"] = str(bot_error)
                _save_delivery_state(event_key, existing)
                note_notification_failure(str(bot_error), ambiguous=ambiguous)
        return True, existing_mode, _info_from_delivery_state(existing)

    if existing and existing_bot_status == "ambiguous":
        # Önceki denemede bot bildirimi belirsiz sonuç verdi (hesap kopyası
        # başarısız olmuş olabilir): hesap kopyası mevcut kurallara göre
        # tekrar denenebilir, ancak belirsiz bot bildirimi körlemesine tekrarlanmaz.
        skip_bot = True
        prior_bot_status = "ambiguous"
        prior_bot_error = existing_bot_error
        log.warning(
            "Önceki bot bildirimi belirsiz sonuç verdi; hesap kopyası tekrar denenirken "
            "bot bildirimi körlemesine tekrarlanmıyor (kaynak=%s, mesaj=%s).",
            source_name, getattr(event, "id", "?"),
        )

    if not skip_bot and appstate.FAST_NOTIFY and appstate.NOTIFY_BOT_TOKEN and appstate.DESTINATION_ID is not None:
        # Hızlı yol: önce bildirim botu. Başarılıysa hesap kopyası hiç atılmaz
        # (silinecek bir şey kalmaz); başarısızsa normal zincir aynen çalışır.
        bot_attempts += 1
        try:
            bot_sent, bot_info, bot_error = await notify_offer_with_retry(rt, event, source_name)
        except BaseException:
            _save_delivery_state(event_key, {
                "account_status": str(existing.get("account_status") or "none") if existing else "none",
                "account_mode": existing.get("account_mode") if existing else None,
                "account_ids": list(existing.get("account_ids") or []) if existing else [],
                "account_deleted": bool(existing.get("account_deleted", False)) if existing else False,
                "account_text": existing.get("account_text") if existing else None,
                "account_entities": existing.get("account_entities") if existing else None,
                "bot_status": "ambiguous",
                "bot_info": None,
                "bot_error": "interrupted",
                "bot_attempts": bot_attempts,
            })
            raise
        if bot_sent:
            appstate.STATS["forwarded"] += 1
            appstate.STATS["notification_sent"] = int(appstate.STATS.get("notification_sent", 0) or 0) + 1
            appstate.STATS["modes"]["bot"] = appstate.STATS["modes"].get("bot", 0) + 1
            _save_delivery_state(event_key, {
                "account_status": "skipped",
                "account_mode": "bot",
                "account_ids": [],
                "account_deleted": False,
                "account_text": None,
                "account_entities": None,
                "bot_status": "sent",
                "bot_info": bot_info,
                "bot_error": "",
                "bot_attempts": bot_attempts,
            })
            info = {
                "mode": "bot", "bot": bot_info, "account_ids": [], "account_deleted": False,
                "account_text": None, "account_entities": None,
                "account_status": "skipped", "bot_status": "sent",
            }
            try:
                enqueue_private_offer(rt, event, info)
            except Exception as exc:
                log.warning("Özel kopya kuyruğa alınamadı; grup korunuyor: %s", type(exc).__name__)
            log.info("⏱ %s | telegram→bot %.1f sn | bildirim (hızlı yol) %.1f sn",
                     source_name, received_lag, time.perf_counter() - t_begin)
            maybe_report_slow(rt.client, source_name, received_lag, [("Bildirim (hızlı yol)", time.perf_counter() - t_begin)])
            return True, "bot", info
        bot_ambiguous, prior_bot_status = classify_bot_failure(bot_error)
        prior_bot_error = str(bot_error)
        note_notification_failure(prior_bot_error, ambiguous=bot_ambiguous)
        skip_bot = True
        log.info("Hızlı bildirim gönderilemedi → normal iletim zincirine dönülüyor (kaynak: %s).", source_name)
    sanitized = sanitize_message(event)
    modes = appstate.DELIVERY_CHAIN
    product_title = _search_query(sanitized)
    if sanitized.changed or product_title:
        # Forward özgün iletiyi değiştirmeden taşır; temizleme gereken veya
        # üstüne ürün başlığı eklenecek iletilerde kopyalama zincirine geç
        # ki hem çıktı düzeni (başlık en üstte) korunsun hem de yasaklı
        # içerik kaçmasın. Zincirde yalnızca forward varsa yine forward
        # denenir: hiç iletmemektense başlıksız iletmek iyidir.
        filtered = [mode for mode in appstate.DELIVERY_CHAIN if mode != "forward"]
        modes = filtered or list(appstate.DELIVERY_CHAIN)
        reason = "temizleme" if sanitized.changed else "ürün başlığı"
        log.info("Mesaj %s gerektiriyor; 'forward' atlanacak (kaynak: %s).", reason, source_name)
    for mode in modes:
        try:
            result = await send_account_with_retry(rt, mode, event)
        except Exception as exc:  # noqa: BLE001 - bir yol patlarsa sıradakini dene
            last_error = f"{type(exc).__name__}: {exc}"
            log.info("İletim yolu '%s' başarısız (%s) → sıradaki deneniyor.", mode, last_error)
            continue
        appstate.STATS["forwarded"] += 1
        appstate.STATS["modes"][mode] = appstate.STATS["modes"].get(mode, 0) + 1
        if mode not in ("forward", "copy"):
            log.info("Mesaj '%s' yedeğiyle iletildi (kaynak: %s).", mode, source_name)
        account_ids = sent_message_ids(result)
        account_text = first_sent_text(result)
        account_entities = first_sent_entities(result)
        delivery_state = {
            "account_status": "sent",
            "account_mode": mode,
            "account_ids": list(account_ids),
            "account_deleted": False,
            "account_text": account_text,
            "account_entities": account_entities,
            "bot_status": prior_bot_status if skip_bot else "none",
            "bot_info": None,
            "bot_error": prior_bot_error if skip_bot else "",
            "bot_attempts": bot_attempts,
        }
        # Hesap kopyası başarısını bot bildiriminden ÖNCE kaydet: bildirim
        # sırasında hata/iptal olursa tekrar deneme hesap kopyasını çoğaltmasın.
        _save_delivery_state(event_key, delivery_state)
        t_account = time.perf_counter()
        # Tek mesaj modu: bildirim botu gönderdiyse hesabın attığı kopyayı sil.
        if skip_bot:
            bot_sent, bot_info = False, {}
            bot_status = prior_bot_status
        else:
            if appstate.NOTIFY_BOT_TOKEN and appstate.DESTINATION_ID is not None:
                bot_attempts += 1
                delivery_state["bot_attempts"] = bot_attempts
                try:
                    bot_sent, bot_info, bot_error = await notify_offer_with_retry(rt, event, source_name)
                except BaseException:
                    delivery_state["bot_status"] = "ambiguous"
                    _save_delivery_state(event_key, delivery_state)
                    raise
                if bot_sent:
                    appstate.STATS["notification_sent"] = int(appstate.STATS.get("notification_sent", 0) or 0) + 1
                    bot_status = "sent"
                    delivery_state["bot_info"] = bot_info
                    delivery_state["bot_error"] = ""
                else:
                    ambiguous, bot_status = classify_bot_failure(bot_error)
                    delivery_state["bot_error"] = str(bot_error)
                    note_notification_failure(str(bot_error), ambiguous=ambiguous)
                delivery_state["bot_status"] = bot_status
                _save_delivery_state(event_key, delivery_state)
            else:
                bot_sent, bot_info, bot_status = False, {}, "none"
        t_notified = time.perf_counter()
        account_deleted = False
        if bot_sent and appstate.SINGLE_MESSAGE:
            account_deleted = await delete_account_copy(rt, account_ids, source_name)
            delivery_state["account_deleted"] = account_deleted
            _save_delivery_state(event_key, delivery_state)
        log.info("⏱ %s | telegram→bot %.1f sn | hesap kopyası %.1f sn | bildirim %.1f sn | silme %.1f sn | toplam %.1f sn",
                 source_name, received_lag, t_account - t_begin, t_notified - t_account,
                 time.perf_counter() - t_notified, time.perf_counter() - t_begin)
        maybe_report_slow(rt.client, source_name, received_lag, [
            ("Hesap kopyası", t_account - t_begin), ("Bildirim", t_notified - t_account),
            ("Silme", time.perf_counter() - t_notified),
        ])
        info = {
            "mode": mode,
            "bot": bot_info if bot_sent else None,
            "account_ids": account_ids,
            "account_deleted": account_deleted,
            "account_text": account_text,
            "account_entities": account_entities,
            "account_status": "sent",
            "bot_status": bot_status,
        }
        try:
            enqueue_private_offer(rt, event, info)
        except Exception as exc:
            log.warning("Özel kopya kuyruğa alınamadı; grup korunuyor: %s", type(exc).__name__)
        return True, mode, info

    _save_delivery_state(event_key, {
        "account_status": "failed",
        "account_mode": None,
        "account_ids": [],
        "account_deleted": False,
        "account_text": None,
        "account_entities": None,
        "bot_status": prior_bot_status if skip_bot else "none",
        "bot_info": None,
        "bot_error": prior_bot_error if skip_bot else "",
        "bot_attempts": bot_attempts,
    })
    appstate.STATS["failed"] += 1
    log.error("Hiçbir iletim yolu çalışmadı (kaynak=%s, mesaj=%s). Son hata: %s",
              source_name, getattr(event, "id", "?"), last_error)
    return False, last_error, {}


def maybe_report_slow(tg_client: Any, source_name: str, lag: float, steps: list[tuple[str, float]]) -> None:
    """Toplam süre eşiği aşarsa Kayıtlı Mesajlar'a süre dökümü gönder (arka planda; en fazla dakikada 1)."""
    processing = sum(seconds for _, seconds in steps)
    total = processing + max(lag, 0.0)
    if appstate.SLOW_REPORT_SECONDS <= 0 or total < appstate.SLOW_REPORT_SECONDS:
        return
    now = time.time()
    if now - appstate._SLOW_REPORT_LAST < 60:
        return
    appstate._SLOW_REPORT_LAST = now
    lines = [f"⏱ Yavaş bildirim ({total:.0f} sn) — {source_name}"]
    if lag >= 0:
        lines.append(f"• Telegram → bot: {lag:.1f} sn")
    lines += [f"• {name}: {seconds:.1f} sn" for name, seconds in steps]
    media = appstate.MEDIA_TIMING.get()
    if media:
        lines.append(
            f"• Medya: {media.get('kind')}, {media.get('mb', 0):.1f} MB, "
            f"indirme {media.get('download', 0):.1f} sn, yükleme {media.get('upload', 0):.1f} sn"
        )
    text = "\n".join(lines)

    async def _send() -> None:
        try:
            await tg_client.send_message("me", text)
        except Exception as exc:  # noqa: BLE001 - rapor gönderilemese de akış sürsün
            log.warning("Yavaş bildirim raporu gönderilemedi: %s", type(exc).__name__)

    try:
        asyncio.get_running_loop().create_task(_send())
    except RuntimeError:
        pass
