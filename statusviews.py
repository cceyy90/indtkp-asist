"""Read-only, snapshot-based status views for group and DM controls."""
from __future__ import annotations

import copy
import re
import secrets
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from typing import Any

import appstate
import dm_filters
import price_filter
import timefmt
from commandtext import telegram_list_items
from confutil import chat_values, config_flag
from sanitize import utf16_length

CALLBACK_PREFIX = "cmdmenu:status:"
CALLBACK_MAX_BYTES = 64
PAGE_SIZE = 8
MAX_PAGE_UTF16 = 2800
SNAPSHOT_TTL_SECONDS = 15 * 60
MAX_SNAPSHOTS = 128
HOME_CALLBACK = "cmdmenu:page:home"
_SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,12}$")

_GROUP_SECTIONS = frozenset({"overview", "sources", "include", "exclude"})
_DM_SECTIONS = frozenset({"overview", "include", "exclude", "price", "products", "metrics"})
_LIST_SECTIONS = frozenset({"sources", "include", "exclude", "price", "products"})
LIST_SECTIONS = _LIST_SECTIONS


@dataclass(frozen=True)
class StatusRoute:
    snapshot_id: str
    domain: str
    section: str
    page: int


@dataclass(frozen=True)
class StatusButton:
    text: str
    data: str


@dataclass(frozen=True)
class _CachedSnapshot:
    snapshot_id: str
    domain: str
    chat_id: int
    sender_id: int
    created_at: float
    payload: dict[str, Any]


_SNAPSHOTS: OrderedDict[str, _CachedSnapshot] = OrderedDict()


def clear_snapshots() -> None:
    """Test/helper hook; status snapshots are process-local and disposable."""
    _SNAPSHOTS.clear()


def _config_of(rt: Any) -> dict[str, Any] | None:
    store = getattr(rt, "store", None)
    config = getattr(store, "config", None)
    return config if isinstance(config, dict) else None


def _list_value(config: dict[str, Any] | None, key: str) -> list[Any] | None:
    if config is None:
        return None
    return telegram_list_items(config, key)


def _as_display_values(values: list[Any] | None) -> list[str] | None:
    if values is None:
        return None
    return [_safe_display(value) for value in values]


def _safe_display(value: Any) -> str:
    """Render plain user config safely, masking invite tokens and preserving text."""
    text = str(value if value is not None else "")
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ↵ ")
    text = re.sub(
        r"(?i)(https?://(?:t\.me|telegram\.me)/(?:\+|joinchat/))([A-Za-z0-9_-]+)",
        r"\1•••",
        text,
    )
    return text or "(boş kayıt)"


def _membership_label(source: dict[str, Any] | None) -> str:
    if (isinstance(source, dict)
            and source.get("membership_verified") is True
            and type(source.get("membership_joined")) is bool):
        return "VAR" if source["membership_joined"] else "YOK"
    return "DOĞRULANMADI"


def _source_rows(
    configured: list[Any] | None,
    *,
    ready: bool,
    resolved: list[dict[str, Any]],
    failures: list[tuple[Any, Exception]],
) -> list[str] | None:
    if configured is None:
        if not ready:
            return None
        configured = []
    if not ready:
        return [
            f"{_safe_display(value)} · Çözümleme: BİLİNMİYOR · Üyelik: DOĞRULANMADI"
            for value in configured
        ]

    resolved_by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    failures_by_name: dict[str, list[Exception]] = defaultdict(list)
    for item in resolved:
        if isinstance(item, dict):
            key = str(item.get("requested", "")).strip()
            resolved_by_name[key].append(item)
    for requested, error in failures:
        failures_by_name[str(requested).strip()].append(error)

    rows: list[str] = []
    used_resolved: set[int] = set()
    used_failures: set[tuple[str, int]] = set()
    for value in configured:
        key = str(value).strip()
        matches = resolved_by_name.get(key) or []
        if matches:
            item = matches.pop(0)
            used_resolved.add(id(item))
            name = _safe_display(item.get("name") or value)
            requested = _safe_display(item.get("requested") or value)
            identity = name if requested == name else f"{name} · İstenen: {requested}"
            peer_id = item.get("id")
            suffix = f" [{peer_id}]" if peer_id is not None else ""
            rows.append(
                f"{identity}{suffix} · Çözümleme: ÇÖZÜLDÜ · Üyelik: {_membership_label(item)}"
            )
            continue
        errors = failures_by_name.get(key) or []
        if errors:
            error = errors.pop(0)
            used_failures.add((key, id(error)))
            rows.append(
                f"{_safe_display(value)} · Çözümleme: ÇÖZÜLEMEDİ "
                f"({type(error).__name__}) · Üyelik: DOĞRULANMADI"
            )
            continue
        rows.append(
            f"{_safe_display(value)} · Çözümleme: BİLİNMİYOR · Üyelik: DOĞRULANMADI"
        )

    # Keep runtime resolution failures visible even if config changed while a
    # retry/update was settling; do not silently lose diagnostic records.
    for requested, errors in failures_by_name.items():
        for error in errors:
            if (requested, id(error)) not in used_failures:
                rows.append(
                    f"{_safe_display(requested)} · Çözümleme: ÇÖZÜLEMEDİ "
                    f"({type(error).__name__}) · Üyelik: DOĞRULANMADI"
                )
    for items in resolved_by_name.values():
        for item in items:
            if id(item) not in used_resolved:
                name = _safe_display(item.get("name") or item.get("requested") or "kaynak")
                requested = _safe_display(item.get("requested") or name)
                identity = name if requested == name else f"{name} · İstenen: {requested}"
                peer_id = item.get("id")
                suffix = f" [{peer_id}]" if peer_id is not None else ""
                rows.append(
                    f"{identity}{suffix} · Çözümleme: ÇÖZÜLDÜ · Üyelik: {_membership_label(item)}"
                )
    return rows


def build_group_snapshot(rt: Any, *, now: float | None = None) -> dict[str, Any]:
    """Copy current runtime/config values only; never performs Telegram queries."""
    captured = time.time() if now is None else float(now)
    config = _config_of(rt)
    configured = chat_values(config.get("source_chats")) if config is not None else None
    source_ready = getattr(appstate, "SOURCE_RESOLUTION_READY", False) is True
    resolved = copy.deepcopy(getattr(appstate, "SOURCES", []))
    failures = list(getattr(appstate, "SOURCE_FAILURES", []))
    runtime_ready = getattr(appstate, "RUNTIME_CONFIG_READY", False) is True
    destination_ready = getattr(appstate, "DESTINATION_RESOLUTION_READY", False) is True

    include = _as_display_values(_list_value(config, "include_keywords"))
    exclude = _as_display_values(_list_value(config, "exclude_keywords"))
    if config is None:
        configured_total = None
    else:
        configured_total = len(configured or [])

    target_label = None
    target_id = None
    if destination_ready:
        raw_label = getattr(appstate, "DESTINATION_LABEL", None)
        target_label = _truncate_utf16(_safe_display(raw_label), 120) if raw_label else None
        raw_id = getattr(appstate, "DESTINATION_ID", None)
        target_id = raw_id if type(raw_id) is int else None

    source_rows = _source_rows(
        configured,
        ready=source_ready,
        resolved=resolved,
        failures=failures,
    )
    return {
        "domain": "g",
        "captured_at": captured,
        "target": {
            "ready": destination_ready,
            "label": target_label,
            "id": target_id,
        },
        "sources": {
            "ready": source_ready,
            "configured_count": configured_total,
            "resolved_count": len(resolved) if source_ready else None,
            "failed_count": len(failures) if source_ready else None,
            "rows": source_rows,
        },
        "runtime_ready": runtime_ready,
        "filters": {
            "include_active": bool(appstate.FILTER_INCLUDE_ENABLED) if runtime_ready else None,
            "include_mode": str(appstate.FILTER_MODE) if runtime_ready else None,
            "exclude_active": bool(appstate.FILTER_EXCLUDE_ENABLED) if runtime_ready else None,
            "include": include,
            "exclude": exclude,
        },
        "delivery": {
            "dedup_enabled": bool(appstate.DEDUP_ENABLED) if runtime_ready else None,
            "dedup_window_seconds": appstate.DEDUP_WINDOW_SECONDS if runtime_ready else None,
            "fast_notify": bool(appstate.FAST_NOTIFY) if runtime_ready else None,
            "single_message": bool(appstate.SINGLE_MESSAGE) if runtime_ready else None,
            "chain": list(appstate.DELIVERY_CHAIN) if runtime_ready else None,
        },
        "lists": {
            "sources": {"title": "Kaynaklar · çözümleme ve üyelik", "entries": source_rows},
            "include": {"title": "Grup dahili filtre kayıtları", "entries": include},
            "exclude": {"title": "Grup harici filtre kayıtları", "entries": exclude},
        },
    }


def _dm_list_snapshot(config: dict[str, Any] | None, key: str) -> list[str] | None:
    return _as_display_values(_list_value(config, key))


def _product_rule_entries(config: dict[str, Any] | None) -> tuple[list[str] | None, int | None]:
    raw = _list_value(config, dm_filters.DM_PRODUCT_PRICE_FIELD)
    if raw is None:
        return None, None
    entries: list[str] = []
    active_count = len(dm_filters.product_price_rules(config or {}))
    for value in raw:
        text = _safe_display(value)
        try:
            rule = dm_filters.parse_product_price_rule(value)
        except (TypeError, ValueError):
            entries.append(f"{text} · GEÇERSİZ (etkin değil)")
        else:
            entries.append(rule.canonical)
    return entries, active_count


def _counter(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _dm_metrics(rt: Any) -> dict[str, int | None]:
    offers = getattr(rt, "private_offers", None)
    if offers is None:
        return {"sent": None, "failed": None, "queued": None, "dropped": None}
    queue = getattr(offers, "queue", None)
    qsize = getattr(queue, "qsize", None)
    try:
        queued = _counter(qsize()) if callable(qsize) else None
    except Exception:
        queued = None
    return {
        "sent": _counter(getattr(offers, "sent", None)),
        "failed": _counter(getattr(offers, "failed", None)),
        "queued": queued,
        "dropped": _counter(getattr(offers, "dropped", None)),
    }


def _health_summary(tracker: Any, items: list[Any] | None, *, now: float) -> str:
    if tracker is None:
        return "BİLİNMİYOR (tracker runtime'da yok)"
    if getattr(tracker, "disabled_error", None) is True:
        return "BİLİNMİYOR (takip dosyası okunamadı)"
    if getattr(tracker, "state_load_status", None) == "missing":
        return "BİLİNMİYOR (takip dosyası yok; kontrol kaydı yok)"
    if not isinstance(items, list):
        return "BİLİNMİYOR (ürün kayıtları okunamadı)"
    if not items:
        return "Kayıtlı ürün yok; kontrol kaydı yok"
    health_map = getattr(tracker, "health", None)
    if not isinstance(health_map, dict):
        return "BİLİNMİYOR (runtime kontrol kaydı yok)"

    records: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        record = health_map.get(item.get("url"))
        if not isinstance(record, dict):
            continue
        if any(key in record for key in ("checked_at", "last_attempt_at", "last_error")):
            records.append(record)
    if not records:
        return "Bu çalışmada henüz kontrol kaydı yok"

    def timestamp(record: dict[str, Any]) -> float | None:
        value = record.get("last_attempt_at")
        if not isinstance(value, (int, float)):
            value = record.get("checked_at")
        return float(value) if isinstance(value, (int, float)) else None

    latest = max(records, key=lambda record: timestamp(record) or 0.0)
    when = timestamp(latest)
    time_text = timefmt.since(when, now) if when is not None else "zaman bilinmiyor"
    error = latest.get("last_error")
    if isinstance(error, str) and error:
        safe_error = _truncate_utf16(_safe_display(error), 160)
        return f"Kayıt var · son deneme {time_text} · hata {safe_error}"
    checked = latest.get("checked_at")
    if isinstance(checked, (int, float)):
        return f"Kayıt var · son kontrol {timefmt.since(float(checked), now)} · bu kayıtta hata yok"
    return f"Kayıt var · son deneme {time_text}"


def _tracker_snapshot(rt: Any, *, now: float) -> dict[str, Any]:
    tracker = getattr(rt, "tracker", None)
    if tracker is None:
        return {
            "started": False,
            "file_status": None,
            "enabled": None,
            "product_count": None,
            "health": "BİLİNMİYOR (tracker runtime'da yok)",
        }

    load_status = getattr(tracker, "state_load_status", None)
    disabled_error = getattr(tracker, "disabled_error", None)
    if disabled_error is True or load_status == "unreadable":
        file_status = "OKUNAMADI"
        state_trusted = False
    elif load_status == "missing":
        file_status = "YOK · açılışta varsayılan state kullanıldı"
        state_trusted = False
    elif load_status == "loaded":
        file_status = "OKUNDU"
        state_trusted = True
    elif disabled_error is False:
        # Older/compatible runtime objects expose only disabled_error. This
        # reports the exact available fact without pretending the path existed.
        file_status = "YÜKLEME HATASI YOK · dosya yoksa varsayılan kullanıldı"
        state_trusted = True
    else:
        file_status = "BİLİNMİYOR"
        state_trusted = None

    state = getattr(tracker, "state", None)
    enabled = None
    items = None
    if state_trusted is True and isinstance(state, dict):
        raw_enabled = state.get("enabled")
        enabled = raw_enabled if type(raw_enabled) is bool else None
        raw_items = state.get("items")
        items = raw_items if isinstance(raw_items, list) else None
    if state_trusted is False:
        enabled = None
        items = None
    health = _health_summary(tracker, items, now=now)
    return {
        "started": True,
        "file_status": file_status,
        "enabled": enabled,
        "product_count": len(items) if items is not None else None,
        "health": health,
    }


def build_dm_snapshot(rt: Any, *, now: float | None = None) -> dict[str, Any]:
    """Copy current DM/queue/tracker runtime state; do not evaluate or send offers."""
    captured = time.time() if now is None else float(now)
    config = _config_of(rt)
    known = config is not None
    words = _dm_list_snapshot(config, "dm_keywords")
    excluded = _dm_list_snapshot(config, "dm_exclude_keywords")
    price_raw = _list_value(config, dm_filters.DM_PRICE_FIELD)
    price_values = _as_display_values(price_raw)
    threshold = dm_filters.dm_price_threshold(config) if known else None
    product_entries, active_product_count = _product_rule_entries(config)

    if not known:
        dm_enabled = None
        exclude_active = None
        price_state = "BİLİNMİYOR"
        dm_sending_enabled = None
    else:
        dm_enabled = config_flag(config.get("dm_enabled"), False)
        exclude_active = bool(excluded)
        if not price_raw:
            price_state = "KAPALI · 0 kural · eşik: (kapalı)"
        elif threshold is None:
            price_state = "GEÇERSİZ · etkin eşik bilinmiyor"
        else:
            price_state = f"AÇIK · 1 kural · Eşik: {price_filter.format_price(threshold)}"
        dm_sending_enabled = bool(
            (dm_enabled and words)
            or threshold is not None
            or (active_product_count is not None and active_product_count > 0)
        )

    if active_product_count is None:
        product_state = "BİLİNMİYOR"
    elif active_product_count:
        product_state = f"AÇIK · {active_product_count} etkin kural"
    elif product_entries:
        product_state = "GEÇERSİZ · etkin kural yok"
    else:
        product_state = "KAPALI · 0 kural"

    tracker = _tracker_snapshot(rt, now=captured)
    return {
        "domain": "d",
        "captured_at": captured,
        "config_known": known,
        "dm_enabled": dm_enabled,
        "dm_sending_enabled": dm_sending_enabled,
        "exclude_active": exclude_active,
        "price_state": price_state,
        "product_state": product_state,
        "active_product_count": active_product_count,
        "lists": {
            "include": {"title": "dmdahil · DM dahil ifadeleri", "entries": words},
            "exclude": {"title": "dmharic · DM hariç ifadeleri", "entries": excluded},
            "price": {"title": "dmfiyat · kayıtlı eşik değerleri", "entries": price_values},
            "products": {"title": "Ürün adı < fiyat kuralları", "entries": product_entries},
        },
        "metrics": _dm_metrics(rt),
        "tracker": tracker,
    }


def _short_time(captured_at: float) -> str:
    try:
        return f"{timefmt.stamp(captured_at)} TSİ"
    except (TypeError, ValueError, OverflowError):
        return "zaman bilinmiyor"


def _truncate_utf16(text: str, max_units: int) -> str:
    if max_units <= 0:
        return ""
    if utf16_length(text) <= max_units:
        return text
    suffix = "…"
    budget = max(0, max_units - utf16_length(suffix))
    result: list[str] = []
    used = 0
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if used + width > budget:
            break
        result.append(char)
        used += width
    return "".join(result) + suffix


def _count_text(values: list[str] | None) -> str:
    return "BİLİNMİYOR" if values is None else str(len(values))


def _preview_line(label: str, values: list[str] | None) -> str:
    if values is None:
        return f"{label}: BİLİNMİYOR"
    if not values:
        return f"{label}: (boş)"
    shown: list[str] = []
    shortened = False
    for value in values[:4]:
        text = str(value)
        preview = _truncate_utf16(text, 72)
        shortened = shortened or preview != text
        shown.append(preview)
    extra = len(values) - len(shown)
    suffix = f" … (+{extra}; tam liste sayfalanıyor)" if extra else ""
    if shortened:
        suffix += " (önizleme kısaltıldı)"
    return f"{label}: {', '.join(shown)}{suffix}"


def _group_overview(snapshot: dict[str, Any]) -> str:
    sources = snapshot["sources"]
    target = snapshot["target"]
    filters = snapshot["filters"]
    delivery = snapshot["delivery"]
    source_count = sources["configured_count"]
    configured_text = "BİLİNMİYOR" if source_count is None else f"{source_count} tanımlı"
    if sources["ready"]:
        resolution_text = (
            f"{sources['resolved_count']} çözüldü · {sources['failed_count']} çözülemedi"
        )
    else:
        resolution_text = "BİLİNMİYOR"
    if target["ready"] and target["label"]:
        target_text = f"{target['label']} · ID: {target['id'] if target['id'] is not None else 'BİLİNMİYOR'}"
    else:
        target_text = "BİLİNMİYOR"

    if snapshot["runtime_ready"]:
        include_active = "AÇIK" if filters["include_active"] else "KAPALI"
        exclude_active = "AÇIK" if filters["exclude_active"] else "KAPALI"
        mode_key = filters["include_mode"]
        mode = {
            "any": "herhangi biri yeterli (any)",
            "all": "tümü eşleşmeli (all)",
            "forward_all": "dahili eşleşme yok (forward_all)",
        }.get(mode_key, mode_key or "BİLİNMİYOR")
        dedup = "AÇIK" if delivery["dedup_enabled"] else "KAPALI"
        seconds = delivery["dedup_window_seconds"]
        dedup_window = f"{max(1, int(seconds // 3600))} sa" if isinstance(seconds, (int, float)) else "BİLİNMİYOR"
        fast = "AÇIK" if delivery["fast_notify"] else "KAPALI"
        single = "AÇIK" if delivery["single_message"] else "KAPALI"
        chain = " → ".join(delivery["chain"] or []) or "BİLİNMİYOR"
    else:
        include_active = exclude_active = mode = dedup = dedup_window = fast = single = chain = "BİLİNMİYOR"

    include = filters["include"]
    exclude = filters["exclude"]
    lines = [
        f"📡 GRUP AKIŞI · çalışan süreç snapshot'ı · {_short_time(snapshot['captured_at'])}",
        f"🎯 Etkin hedef: {target_text}",
        f"📚 Kaynaklar: {configured_text}",
        f"Kaynak çözümleme: {resolution_text}",
        "Kaynak çözümleme üyelik doğrulaması değildir; üyelik kanıtı yoksa DOĞRULANMADI.",
        f"🎯 Dahili filtre: {include_active} · mod {mode} · {_count_text(include)} kayıt",
        f"🔕 Harici filtre: {exclude_active} · {_count_text(exclude)} kayıt",
        _preview_line("Dahili kayıt önizlemesi", include),
        _preview_line("Harici kayıt önizlemesi", exclude),
        "🔗 Genel ürün-link şartı yok. Tam boş/teaser elenir; ayrıca dar kaynak-imzasında ürün linki, güvenli fiyat ve medya da yoksa elenir.",
        f"🔁 Dedup: {dedup} · pencere {dedup_window}",
        f"📨 fast_notify: {fast} · tek mesaj modu: {single}",
        f"İletim sırası: {chain}",
        "Şu anda hangi mesajlar gruba gider? Mevcut boş/teaser ve dar link ön kontrollerini geçen,",
        "etkin dahil/hariç eşleşmesinden ve dedup kontrolünden geçen mesajlar mevcut teslim yoluna gider.",
        "Dahili filtre kapalıysa veya dahil listesi boşsa dahil eşleşmesi zorunlu değildir; harici engel kendi durumuna göre sürer.",
        "Tam listeler için aşağıdaki sayfalı düğmeleri kullanın.",
    ]
    return "\n".join(lines)


def _dm_overview(snapshot: dict[str, Any]) -> str:
    if not snapshot["config_known"]:
        sending = "BİLİNMİYOR"
        include_status = "BİLİNMİYOR"
        exclude_status = "BİLİNMİYOR"
        words = excluded = None
    else:
        words = snapshot["lists"]["include"]["entries"]
        excluded = snapshot["lists"]["exclude"]["entries"]
        include_status = (
            f"{'AÇIK' if snapshot['dm_enabled'] else 'KAPALI'} · {_count_text(words)} kural"
        )
        exclude_status = (
            f"{'AÇIK' if snapshot['exclude_active'] else 'KAPALI'} · {_count_text(excluded)} kural"
        )
        sending = "AÇIK" if snapshot["dm_sending_enabled"] else "KAPALI"

    product_entries = snapshot["lists"]["products"]["entries"]
    product_preview = _preview_line("   Kayıtlar", product_entries)
    if product_entries is None:
        product_status = "BİLİNMİYOR"
    else:
        product_status = snapshot["product_state"]
    if snapshot["config_known"]:
        word_preview = _preview_line("DM dahil · Kelimeler", words)
        excluded_preview = _preview_line("DM hariç", excluded)
    else:
        word_preview = "DM dahil · Kelimeler: BİLİNMİYOR"
        excluded_preview = "DM hariç: BİLİNMİYOR"

    price_state = snapshot["price_state"]
    tracker = snapshot["tracker"]
    if tracker["started"]:
        tracker_started = "EVET (runtime tracker örneği mevcut; görev sağlığı ayrıca doğrulanmıyor)"
    else:
        tracker_started = "HAYIR (runtime tracker örneği yok)"
    file_status = tracker["file_status"] or "BİLİNMİYOR"
    enabled = tracker["enabled"]
    tracking_enabled = "BİLİNMİYOR" if enabled is None else ("AÇIK" if enabled else "KAPALI")
    count = tracker["product_count"]
    product_count = "BİLİNMİYOR" if count is None else str(count)

    lines = [
        "📩 KİŞİSEL DM FİLTRELERİ",
        f"🎯 DM gönderimi: {sending}",
        "Ön koşul: DM adayı mevcut grup teslim akışından gelir.",
        "Pozitif kurallar OR birleşimidir (VEYA):",
        "(dmdahil eşleşmesi ve dmharic engeli yok) VEYA",
        "(gerçek ürün fiyatı dmfiyat eşiğinde ve dmharic engeli yok) VEYA",
        "(ürün başlığı kuralı eşleşti ve gerçek ürün fiyatı kural eşiğinde).",
        f"🎯 dmdahil: {include_status}",
        word_preview,
        f"🔕 dmharic: {exclude_status} · yalnız dmdahil/dmfiyat için ortak engel",
        excluded_preview,
        f"💰 dmfiyat: {price_state}",
        f"🏷️ Ürün adı < fiyat: {product_status}",
        product_preview,
        "Örnek: dmdahil= soundbar; tam mesajda eşleşme ve dmharic yoksa bu dal uygundur.",
        "Örnek: gerçek fiyat 90 TL ≤ dmfiyat 100 TL ise dmdahil eşleşmesi gerekmez.",
        "Örnek: dmharic telefon ile eşleşse bile telefon < 1.000 TL ürün dalını engellemez.",
        "dmharic yalnız dmdahil ve dmfiyat yollarını engeller; tüm DM kararına genel veto değildir.",
        "/dmfiltreac ve /dmfiltrekapat yalnız dmdahil grubunu açar/kapatır.",
        "Tam dmdahil, dmharic, dmfiyat ve ürün kuralı listeleri sayfalıdır.",
        "",
        "🌐 AKAKÇE · DM kurallarından bağımsız",
        f"• Tracker başlatıldı mı?: {tracker_started}",
        f"• Takip dosyası: {file_status}",
        f"• Takip açık mı?: {tracking_enabled}",
        f"• Kayıtlı ürün: {product_count}",
        f"• Son kontrol/hata: {tracker['health']}",
        "Ayrıntılı takip listesi mevcut /webtakipler komutundadır.",
    ]
    return "\n".join(lines)


def _metrics_page(snapshot: dict[str, Any]) -> str:
    metrics = snapshot["metrics"]
    def value(key: str) -> str:
        current = metrics.get(key)
        return str(current) if current is not None else "BİLİNMİYOR"
    return "\n".join([
        "🧰 DM TEKNİK KUYRUK SAYAÇLARI",
        f"• Gönderilen: {value('sent')}",
        f"• Başarısız: {value('failed')}",
        f"• Kuyrukta: {value('queued')}",
        f"• Taşma: {value('dropped')}",
        "Bu sayaçlar kural sayısı veya kural eşleşme özeti değildir.",
    ])


def _split_utf16(text: str, max_units: int) -> list[str]:
    if not text:
        return [""]
    result: list[str] = []
    current: list[str] = []
    units = 0
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if current and units + width > max_units:
            result.append("".join(current))
            current = []
            units = 0
        current.append(char)
        units += width
    if current:
        result.append("".join(current))
    return result


def _paginate_records(records: list[str], *, title: str) -> list[list[str]]:
    fragments: list[str] = []
    for index, record in enumerate(records, 1):
        safe = _safe_display(record)
        chunks = _split_utf16(safe, MAX_PAGE_UTF16 - 320)
        if len(chunks) == 1:
            fragments.append(f"{index}. {chunks[0]}")
        else:
            for part, chunk in enumerate(chunks, 1):
                label = f"{index}. " if part == 1 else f"{index} ↳ "
                fragments.append(f"{label}{chunk}")

    pages: list[list[str]] = [[]]
    placeholder_header = f"📃 {title} · {len(records)} kayıt · Sayfa 99999/99999"
    for row in fragments:
        candidate = pages[-1] + [row]
        text = placeholder_header + "\n\n" + "\n".join(candidate)
        if pages[-1] and (
            len(pages[-1]) >= PAGE_SIZE
            or utf16_length(text) > MAX_PAGE_UTF16
        ):
            pages.append([row])
        else:
            pages[-1].append(row)
    return pages


def _list_page(
    snapshot: dict[str, Any], domain: str, section: str, page: int,
) -> tuple[str, int]:
    listing = snapshot.get("lists", {}).get(section)
    if not isinstance(listing, dict):
        return "Bu liste görünümünde bulunmuyor.", 1
    title = str(listing.get("title") or section)
    records = listing.get("entries")
    if records is None:
        if page != 0:
            return "Bu sayfa bilinmiyor.", 1
        return f"📃 {title} · BİLİNMİYOR\n\nListe içeriği şu anda bilinmiyor.", 1
    pages = _paginate_records(records, title=title)
    total_pages = len(pages)
    if page < 0 or page >= total_pages:
        return f"📃 {title} · Sayfa bulunamadı.", total_pages
    header = f"📃 {title} · {len(records)} kayıt · Sayfa {page + 1}/{total_pages}"
    if records:
        body = "\n".join(pages[page])
    else:
        body = "Liste boş."
    text = f"{header}\n\n{body}"
    # The packing pass reserves enough room for the actual page header.
    if utf16_length(text) > MAX_PAGE_UTF16:
        # This should only be reachable if a future header grows substantially.
        # Keep all content by splitting the page rather than truncating it.
        rows = pages[page]
        half = max(1, len(rows) // 2)
        pages[page:page + 1] = [rows[:half], rows[half:]]
        return _list_page(snapshot, domain, section, page)
    return text, total_pages


def render_page(
    snapshot: dict[str, Any], domain: str, section: str = "overview", page: int = 0,
    *, now: float | None = None,
) -> tuple[str, int]:
    """Render one frozen snapshot page and return the total page count."""
    if not isinstance(snapshot, dict) or snapshot.get("domain") != domain:
        raise ValueError("snapshot domain mismatch")
    allowed = _GROUP_SECTIONS if domain == "g" else _DM_SECTIONS if domain == "d" else frozenset()
    if section not in allowed or type(page) is not int:
        raise ValueError("invalid status page")
    if section == "overview":
        text = _group_overview(snapshot) if domain == "g" else _dm_overview(snapshot)
        if utf16_length(text) > MAX_PAGE_UTF16:
            # Overview contains fixed explanatory text and bounded previews.
            # If it grows, leave it explicit rather than relying on control_reply splitting.
            raise ValueError("status overview exceeds UTF-16 page limit")
        return text, 1
    if section == "metrics":
        return _metrics_page(snapshot), 1
    return _list_page(snapshot, domain, section, page)


def _prune_snapshots(now: float) -> None:
    expired = [
        snapshot_id for snapshot_id, item in _SNAPSHOTS.items()
        if now - item.created_at > SNAPSHOT_TTL_SECONDS
    ]
    for snapshot_id in expired:
        _SNAPSHOTS.pop(snapshot_id, None)
    while len(_SNAPSHOTS) > MAX_SNAPSHOTS:
        _SNAPSHOTS.popitem(last=False)


def create_snapshot(
    rt: Any, domain: str, *, chat_id: int, sender_id: int, now: float | None = None,
) -> str:
    """Capture one bounded-lifetime, sender/chat-bound runtime snapshot."""
    if domain == "g":
        payload = build_group_snapshot(rt, now=now)
    elif domain == "d":
        payload = build_dm_snapshot(rt, now=now)
    else:
        raise ValueError("unknown status domain")
    captured_at = time.time() if now is None else float(now)
    _prune_snapshots(captured_at)
    snapshot_id = secrets.token_urlsafe(6)
    while snapshot_id in _SNAPSHOTS:
        snapshot_id = secrets.token_urlsafe(6)
    _SNAPSHOTS[snapshot_id] = _CachedSnapshot(
        snapshot_id=snapshot_id,
        domain=domain,
        chat_id=int(chat_id),
        sender_id=int(sender_id),
        created_at=captured_at,
        payload=copy.deepcopy(payload),
    )
    _prune_snapshots(captured_at)
    return snapshot_id


def get_snapshot(
    snapshot_id: str, domain: str, *, chat_id: int, sender_id: int,
    now: float | None = None,
) -> dict[str, Any] | None:
    current = time.time() if now is None else float(now)
    _prune_snapshots(current)
    item = _SNAPSHOTS.get(snapshot_id)
    if item is None:
        return None
    if (item.domain != domain or item.chat_id != int(chat_id)
            or item.sender_id != int(sender_id)):
        return None
    _SNAPSHOTS.move_to_end(snapshot_id)
    return copy.deepcopy(item.payload)


def make_status_callback(snapshot_id: str, domain: str, section: str, page: int = 0) -> str:
    if not _SNAPSHOT_ID_RE.fullmatch(str(snapshot_id)):
        raise ValueError("invalid snapshot id")
    allowed = _GROUP_SECTIONS if domain == "g" else _DM_SECTIONS if domain == "d" else frozenset()
    if section not in allowed:
        raise ValueError("invalid status section")
    if type(page) is not int or page < 0:
        raise ValueError("invalid page")
    data = f"{CALLBACK_PREFIX}{snapshot_id}:{domain}:{section}"
    if section in _LIST_SECTIONS:
        data += f":{page}"
    if len(data.encode("utf-8")) > CALLBACK_MAX_BYTES:
        raise ValueError("status callback exceeds Telegram's 64-byte limit")
    return data


def parse_status_callback(data: str | bytes | None) -> StatusRoute | None:
    if isinstance(data, bytes):
        try:
            data = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(data, str) or len(data.encode("utf-8")) > CALLBACK_MAX_BYTES:
        return None
    if not data.startswith(CALLBACK_PREFIX):
        return None
    parts = data.split(":")
    if len(parts) not in {5, 6} or parts[:2] != ["cmdmenu", "status"]:
        return None
    _, _, snapshot_id, domain, section, *tail = parts
    if not _SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        return None
    allowed = _GROUP_SECTIONS if domain == "g" else _DM_SECTIONS if domain == "d" else frozenset()
    if section not in allowed:
        return None
    if section in _LIST_SECTIONS:
        if len(tail) != 1 or not tail[0].isdigit():
            return None
        page = int(tail[0])
    else:
        if tail:
            return None
        page = 0
    return StatusRoute(snapshot_id, domain, section, page)


def _button(text: str, data: str) -> StatusButton:
    if len(data.encode("utf-8")) > CALLBACK_MAX_BYTES:
        raise ValueError("status callback exceeds Telegram's 64-byte limit")
    return StatusButton(text, data)


def status_keyboard(
    snapshot_id: str, domain: str, section: str, page: int, total_pages: int,
) -> list[list[StatusButton]]:
    allowed = _GROUP_SECTIONS if domain == "g" else _DM_SECTIONS if domain == "d" else frozenset()
    if section not in allowed:
        raise ValueError("invalid status section")
    rows: list[list[StatusButton]] = []
    if section == "overview":
        targets = (
            [("📚 Kaynaklar", "sources"), ("🎯 Dahili", "include"), ("🔕 Harici", "exclude")]
            if domain == "g" else
            [("🎯 dmdahil", "include"), ("🔕 dmharic", "exclude"),
             ("💰 dmfiyat", "price"), ("🏷️ Ürün adı < fiyat", "products"),
             ("🧰 Teknik sayaçlar", "metrics")]
        )
        for index in range(0, len(targets), 2):
            rows.append([
                _button(label, make_status_callback(snapshot_id, domain, target, 0))
                for label, target in targets[index:index + 2]
            ])
    elif section in _LIST_SECTIONS:
        back_data = (
            make_status_callback(snapshot_id, domain, section, page - 1)
            if page > 0 else make_status_callback(snapshot_id, domain, "overview")
        )
        nav = [_button("◀ Geri", back_data)]
        if page + 1 < total_pages:
            nav.append(_button("İleri ▶", make_status_callback(snapshot_id, domain, section, page + 1)))
        rows.append(nav)
    else:
        rows.append([_button("◀ Geri", make_status_callback(snapshot_id, domain, "overview"))])
    rows.append([_button("🏠 Ana Menü", HOME_CALLBACK)])
    return rows


def telethon_buttons(
    snapshot_id: str, domain: str, section: str, page: int, total_pages: int,
):
    from telethon import Button

    return [
        [Button.inline(button.text, data=button.data.encode("utf-8")) for button in row]
        for row in status_keyboard(snapshot_id, domain, section, page, total_pages)
    ]


def bot_api_markup(
    snapshot_id: str, domain: str, section: str, page: int, total_pages: int,
) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": button.text, "callback_data": button.data} for button in row]
            for row in status_keyboard(snapshot_id, domain, section, page, total_pages)
        ],
    }
