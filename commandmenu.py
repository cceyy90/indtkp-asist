"""Hierarchical Telegram inline menu for the canonical text-command catalog."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from telethon import Button

from commandtext import (
    COMMAND_ANALYZE,
    COMMAND_DM_FILTER_CLOSE,
    COMMAND_DM_FILTER_OPEN,
    COMMAND_DM_STATUS,
    COMMAND_GROUP_STATUS,
    COMMAND_HELP,
    COMMAND_ID,
    COMMAND_RESTART,
    COMMAND_SETTINGS_ADD,
    COMMAND_SETTINGS_MENU,
    COMMAND_SETTINGS_REMOVE,
    COMMAND_SETTINGS_REVERT,
    COMMAND_SETTINGS_SAVE,
    COMMAND_SOURCE_TEST,
    COMMAND_SOURCES,
    COMMAND_START,
    COMMAND_STATUS,
    COMMAND_TEST,
    COMMAND_TG_FILTER_CLOSE,
    COMMAND_TG_FILTER_OPEN,
    COMMAND_TOKEN_RENEW,
    COMMAND_UPDATE,
    COMMAND_WEB_TRACK,
    COMMAND_DESCRIPTIONS,
)

CALLBACK_PREFIX = "cmdmenu:"
HOME_PAGE = "home"


@dataclass(frozen=True)
class ButtonSpec:
    text: str
    action: str


@dataclass(frozen=True)
class PageSpec:
    title: str
    parent: str | None
    children: tuple[ButtonSpec, ...] = ()
    commands: tuple[str, ...] = ()


# Every canonical command is represented in at least one leaf page. Some shared
# actions intentionally appear in more than one place (e.g. /ekle for DM rules).
PAGES: dict[str, PageSpec] = {
    HOME_PAGE: PageSpec("Komutlar", None),
    "lists": PageSpec("Liste ve filtreler", HOME_PAGE, (
        ButtonSpec("📝 Liste düzenleme", "page:list-edit"),
        ButtonSpec("🔎 Telegram filtreleri", "page:telegram-filters"),
    )),
    "list-edit": PageSpec("Liste düzenleme", "lists", commands=(
        COMMAND_SETTINGS_MENU, COMMAND_SETTINGS_ADD, COMMAND_SETTINGS_REMOVE,
        COMMAND_SETTINGS_SAVE, COMMAND_SETTINGS_REVERT,
    )),
    "telegram-filters": PageSpec("Telegram filtreleri", "lists", commands=(
        COMMAND_TG_FILTER_OPEN, COMMAND_TG_FILTER_CLOSE,
    )),
    "dm": PageSpec("Kişisel DM", HOME_PAGE, (
        ButtonSpec("📩 DM filtreleri", "page:dm-filters"),
        ButtonSpec("📝 DM listelerini düzenle", "page:dm-edit"),
    )),
    "dm-filters": PageSpec("DM filtreleri", "dm", commands=(
        COMMAND_DM_STATUS, COMMAND_DM_FILTER_OPEN, COMMAND_DM_FILTER_CLOSE,
    )),
    "dm-edit": PageSpec("DM listelerini düzenle", "dm", commands=(
        COMMAND_SETTINGS_ADD, COMMAND_SETTINGS_REMOVE,
        COMMAND_SETTINGS_SAVE, COMMAND_SETTINGS_REVERT,
    )),
    "web": PageSpec("Web ürün takibi", HOME_PAGE, (
        ButtonSpec("🌐 Akakçe ürün takibi", "page:web-actions"),
    )),
    "web-actions": PageSpec("Akakçe ürün takibi", "web", commands=(
        COMMAND_WEB_TRACK, "/webtakipac", "/webtakipkapat", "/webtakipler",
        "/webtakipsil", "/webtakipiptal", "/webtakipyardim",
    )),
    "tracking": PageSpec("Takip ve durum", HOME_PAGE, (
        ButtonSpec("📡 Durum ve kaynaklar", "page:tracking-status"),
    )),
    "tracking-status": PageSpec("Durum ve kaynaklar", "tracking", commands=(
        COMMAND_STATUS, COMMAND_GROUP_STATUS, COMMAND_SOURCES, COMMAND_SOURCE_TEST,
    )),
    "management": PageSpec("Yönetim", HOME_PAGE, (
        ButtonSpec("⚙️ Servis işlemleri", "page:service"),
        ButtonSpec("🔐 GitHub token", "page:github-token"),
    )),
    "service": PageSpec("Servis işlemleri", "management", commands=(
        COMMAND_RESTART, COMMAND_UPDATE,
    )),
    "github-token": PageSpec("GitHub token", "management", commands=(
        COMMAND_TOKEN_RENEW,
    )),
    "help-tools": PageSpec("Yardım ve araçlar", HOME_PAGE, (
        ButtonSpec("❔ Yardım ve ayarlar", "page:help"),
        ButtonSpec("🛠️ Araçlar", "page:tools"),
    )),
    "help": PageSpec("Yardım ve ayarlar", "help-tools", commands=(
        COMMAND_START, COMMAND_HELP, COMMAND_SETTINGS_MENU,
    )),
    "tools": PageSpec("Araçlar", "help-tools", commands=(
        COMMAND_ANALYZE, COMMAND_TEST, COMMAND_ID,
    )),
}

MAIN_CATEGORIES: tuple[ButtonSpec, ...] = (
    ButtonSpec("📋 Liste ve filtreler", "page:lists"),
    ButtonSpec("📩 Kişisel DM", "page:dm"),
    ButtonSpec("🌐 Web ürün takibi", "page:web"),
    ButtonSpec("📡 Takip ve durum", "page:tracking"),
    ButtonSpec("⚙️ Yönetim", "page:management"),
    ButtonSpec("🛠️ Yardım ve araçlar", "page:help-tools"),
)

SHORT_DESCRIPTIONS = {
    COMMAND_HELP: "Bu komut menüsünü açar.",
    COMMAND_START: "Özel sohbet kullanım bilgisini gösterir.",
    COMMAND_STATUS: "Dinleme ve filtre durumunu gösterir.",
    COMMAND_GROUP_STATUS: "Etkin hedefi, kaynak çözümleme/üyelik durumunu ve grup filtrelerini gösterir.",
    COMMAND_SETTINGS_MENU: "Ayarlar için metin tabanlı yönetim merkezini açar.",
    COMMAND_SETTINGS_ADD: "Seçilen listeye kayıt ekleme taslağı başlatır.",
    COMMAND_SETTINGS_REMOVE: "Seçilen listeden kayıt çıkarma taslağı başlatır.",
    COMMAND_SETTINGS_SAVE: "Bekleyen taslağı kaydeder.",
    COMMAND_SETTINGS_REVERT: "Bekleyen taslağı iptal eder.",
    COMMAND_TG_FILTER_OPEN: "Telegram filtrelerini açma akışını başlatır.",
    COMMAND_TG_FILTER_CLOSE: "Telegram filtrelerini kapatma akışını başlatır.",
    COMMAND_DM_STATUS: "Kişisel DM filtrelerini ve kurallarını gösterir.",
    COMMAND_DM_FILTER_OPEN: "Kişisel dahil filtresini açar.",
    COMMAND_DM_FILTER_CLOSE: "Kişisel dahil filtresini kapatır.",
    COMMAND_WEB_TRACK: "Ürün takip akışını başlatır.",
    "/webtakipac": "Web ürün takibini açar.",
    "/webtakipkapat": "Web ürün takibini durdurur.",
    "/webtakipler": "Takip edilen ürünleri listeler.",
    "/webtakipsil": "Numarayla bir ürün takibini siler.",
    "/webtakipiptal": "Bekleyen ürün ekleme işlemini iptal eder.",
    "/webtakipyardim": "Web takip kullanım bilgisini gösterir.",
    COMMAND_SOURCES: "İzlenen kaynakları ve sorunları listeler.",
    COMMAND_SOURCE_TEST: "Kaynak erişimini denetler.",
    COMMAND_ANALYZE: "Kaynak mesajlarını analiz eder; isteğe bağlı argümanları metinle ekleyebilirsin.",
    COMMAND_TEST: "Hedefe bir deneme bildirimi yollar.",
    COMMAND_ID: "Sohbet ve kullanıcı kimliklerini gösterir.",
    COMMAND_RESTART: "Servisi yeniden başlatır; kodu güncellemez.",
    COMMAND_UPDATE: "Güvenli `main` güncellemesini başlatır.",
    COMMAND_TOKEN_RENEW: "Özel sohbette GitHub PAT yenileme akışını başlatır.",
}

COMMANDS_BY_NAME = dict(COMMAND_DESCRIPTIONS)


def _button_rows(specs: Iterable[ButtonSpec], *, columns: int = 2) -> list[list[ButtonSpec]]:
    items = list(specs)
    return [items[index:index + columns] for index in range(0, len(items), columns)]


def page_buttons(page_id: str) -> list[list[ButtonSpec]]:
    page = PAGES.get(page_id)
    if page is None:
        raise ValueError("unknown menu page")
    if page_id == HOME_PAGE:
        return _button_rows(MAIN_CATEGORIES)
    rows = _button_rows(page.children, columns=1) if page.children else _button_rows(
        (ButtonSpec(command, f"command:{command}") for command in page.commands),
    )
    if page.parent:
        rows.append([
            ButtonSpec("⬅️ Geri", f"page:{page.parent}"),
            ButtonSpec("🏠 Ana menü", f"page:{HOME_PAGE}"),
        ])
    return rows


def _breadcrumb(page_id: str) -> str:
    parts = []
    current = page_id
    while current:
        page = PAGES[current]
        if current != HOME_PAGE:
            parts.append(page.title)
        current = page.parent
    return " > ".join(["Komutlar", *reversed(parts)])


def render_page(page_id: str) -> tuple[str, list[list[ButtonSpec]]]:
    page = PAGES.get(page_id)
    if page is None:
        raise ValueError("unknown menu page")
    breadcrumb = _breadcrumb(page_id)
    if page_id == HOME_PAGE:
        categories = "\n".join(f"• {item.text}" for item in MAIN_CATEGORIES)
        text = f"🧭 {breadcrumb}\n\nAradığın işlemi seç:\n{categories}"
    elif page.children:
        choices = "\n".join(f"• {item.text}" for item in page.children)
        text = f"🧭 {breadcrumb}\n\nBir alt bölüm seç:\n{choices}"
    else:
        lines = [
            f"{command} — {SHORT_DESCRIPTIONS[command]}"
            for command in page.commands
        ]
        text = (
            f"🧭 {breadcrumb}\n\n"
            + "\n".join(lines)
            + "\n\nKomuta dokununca mevcut işlem akışı başlar. "
              "Parametre gerekiyorsa komutu metin olarak da gönderebilirsin."
        )
    return text, page_buttons(page_id)


def telethon_buttons(page_id: str):
    return [
        [Button.inline(button.text, data=(CALLBACK_PREFIX + button.action).encode("utf-8"))
         for button in row]
        for row in page_buttons(page_id)
    ]


def bot_api_markup(page_id: str) -> dict:
    return {
        "inline_keyboard": [
            [{"text": button.text, "callback_data": CALLBACK_PREFIX + button.action}
             for button in row]
            for row in page_buttons(page_id)
        ],
    }


def parse_callback_data(data: str | bytes | None) -> tuple[str, str] | None:
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="ignore")
    if not isinstance(data, str) or not data.startswith(CALLBACK_PREFIX):
        return None
    action = data[len(CALLBACK_PREFIX):]
    if action.startswith("page:"):
        page_id = action[5:]
        return ("page", page_id) if page_id in PAGES else None
    if action.startswith("command:"):
        command = action[8:]
        return ("command", command) if command in COMMANDS_BY_NAME else None
    return None


def leaf_command_coverage() -> set[str]:
    return {
        command
        for page in PAGES.values()
        for command in page.commands
    }
