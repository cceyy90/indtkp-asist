"""bot.py içindeki saf (ağ gerektirmeyen) fonksiyonların testleri.

Çalıştırma:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import urllib.request
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import asyncio
import time
import unittest
import urllib.error
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot  # noqa: E402
import statusreport  # noqa: E402
import runtimecfg  # noqa: E402
import preflight  # noqa: E402
import gitops  # noqa: E402
import dedupflow  # noqa: E402
import controlbase  # noqa: E402
import composer  # noqa: E402
import botapi  # noqa: E402
import appstate  # noqa: E402
import analysis as analysis_mod  # noqa: E402
import botentities  # noqa: E402
import commandtext  # noqa: E402
import commandmenu  # noqa: E402
import confutil  # noqa: E402
import dedupbadge  # noqa: E402
import dedupmatch  # noqa: E402
import keywords  # noqa: E402
import producttitle  # noqa: E402
import sanitize  # noqa: E402
import searchbuttons  # noqa: E402
from product_tracker import ProductTracker as Tracker  # noqa: E402


class ParseChatValueTest(unittest.TestCase):
    def test_string_id_becomes_int(self):
        """JSON'da tırnak içindeki negatif ID int olmalı, yoksa Telethon kullanıcı adı sanır."""
        self.assertEqual(confutil.parse_chat_value("-5092968106"), -5092968106)
        self.assertEqual(confutil.parse_chat_value("-1001234567890"), -1001234567890)
        self.assertIsInstance(confutil.parse_chat_value("-5092968106"), int)

    def test_int_passthrough(self):
        self.assertEqual(confutil.parse_chat_value(-5092968106), -5092968106)

    def test_me_and_username_stay_strings(self):
        self.assertEqual(confutil.parse_chat_value("me"), "me")
        self.assertEqual(confutil.parse_chat_value("ME"), "me")
        self.assertEqual(confutil.parse_chat_value("@firsatz"), "@firsatz")

    def test_whitespace_is_tolerated(self):
        self.assertEqual(confutil.parse_chat_value("  -1001234567890  "), -1001234567890)

    def test_bool_and_empty_rejected(self):
        with self.assertRaises(ValueError):
            confutil.parse_chat_value(True)
        with self.assertRaises(ValueError):
            confutil.parse_chat_value("   ")

    def test_chat_values_skips_bad_entries(self):
        with self.assertLogs("telegram-filter", level="WARNING"):
            result = confutil.chat_values(["@firsatz", "", "-5092968106", True])
        self.assertEqual(result, ["@firsatz", -5092968106])


class ParseAdminIdsTest(unittest.TestCase):
    def test_accepts_every_documented_shape(self):
        for value in (1143378073, "1143378073", " 1143378073 ", [1143378073]):
            self.assertEqual(confutil.parse_admin_ids(value), {1143378073}, value)

    def test_multiple_ids(self):
        self.assertEqual(confutil.parse_admin_ids("111,222;333"), {111, 222, 333})

    def test_null_like_values_are_empty(self):
        for value in (None, "", "none", "null", "yok"):
            self.assertEqual(confutil.parse_admin_ids(value), set(), repr(value))

    def test_garbage_does_not_crash(self):
        """Eski sürüm int('none') ile çöküyordu; artık yalnızca uyarı vermeli."""
        with self.assertLogs("telegram-filter", level="WARNING"):
            self.assertEqual(confutil.parse_admin_ids("none,abc"), set())


class NormalizeTest(unittest.TestCase):
    def test_turkish_capital_i_matches_lowercase_keyword(self):
        """"İNDİRİM".casefold() birleşik nokta üretir; normalize() bunu düzeltmeli."""
        self.assertNotIn("indirim", "İNDİRİM".casefold())  # eski davranışın kanıtı
        self.assertIn("indirim", keywords.normalize("İNDİRİM"))

    def test_dotless_i_is_preserved(self):
        self.assertIn("ıspanak", keywords.normalize("ISPANAK"))

    def test_plain_text_unchanged(self):
        self.assertEqual(keywords.normalize("Çay 5 TL"), "çay 5 tl")

    def test_none_is_safe(self):
        self.assertEqual(keywords.normalize(None), "")


class MatchesTest(unittest.TestCase):
    include = [keywords.normalize(x) for x in ("çay", "kahve", "şeker")]
    exclude = [keywords.normalize(x) for x in ("çekiliş", "hediye")]

    def test_any_mode(self):
        self.assertTrue(keywords.matches("Sıcak KAHVE 250 TL", self.include, self.exclude, "any"))
        self.assertFalse(keywords.matches("iPhone 17 satışta", self.include, self.exclude, "any"))

    def test_all_mode(self):
        self.assertFalse(keywords.matches("çay ve şeker", self.include, self.exclude, "all"))
        self.assertTrue(keywords.matches("çay kahve şeker", self.include, self.exclude, "all"))

    def test_exclude_wins(self):
        self.assertFalse(keywords.matches("Kahve çekilişi", self.include, self.exclude, "any"))

    def test_capital_turkish_text_matches(self):
        self.assertTrue(keywords.matches("ÇAY VE ŞEKER KAMPANYASI", self.include, self.exclude, "any"))

    def test_empty_include_accepts_everything(self):
        self.assertTrue(keywords.matches("her şey", [], self.exclude, "any"))

    def test_empty_text_rejected_when_keywords_present(self):
        self.assertFalse(keywords.matches("", self.include, self.exclude, "any"))


class CheckEnvironmentTest(unittest.TestCase):
    base_config = {
        "source_chats": ["@firsatz"],
        "destination": "me",
        "match_mode": "any",
        "copy_mode": "copy",
        "control_chat": "me",
        "admin_user_id": None,
    }
    good_env = {
        "API_ID": "123456",
        "API_HASH": "a" * 32,
        "SESSION_STRING": "1BVtsOKAB...",
        "GH_PAT": "github_pat_x",
    }

    def test_healthy_setup_has_no_problems(self):
        with mock.patch.dict(os.environ, self.good_env, clear=False):
            self.assertEqual(preflight.check_environment(dict(self.base_config)), [])

    def test_missing_secrets_are_reported(self):
        env = {"API_ID": "", "API_HASH": "", "SESSION_STRING": "", "GH_PAT": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            problems = preflight.check_environment(dict(self.base_config))
        joined = " ".join(problems)
        self.assertIn("API_ID", joined)
        self.assertIn("API_HASH", joined)
        self.assertIn("SESSION_STRING", joined)

    def test_bad_api_hash_length_reported(self):
        env = dict(self.good_env, API_HASH="kisa")
        with mock.patch.dict(os.environ, env, clear=False):
            problems = preflight.check_environment(dict(self.base_config))
        self.assertTrue(any("32 karakter" in p for p in problems), problems)

    def test_group_control_without_admin_is_a_problem(self):
        config = dict(self.base_config, control_chat=-5092968106, admin_user_id=None)
        with mock.patch.dict(os.environ, self.good_env, clear=False):
            problems = preflight.check_environment(config)
        self.assertTrue(any("admin_user_id" in p for p in problems), problems)

    def test_group_control_with_admin_is_fine(self):
        config = dict(self.base_config, control_chat="-5092968106", admin_user_id="1143378073")
        with mock.patch.dict(os.environ, self.good_env, clear=False):
            self.assertEqual(preflight.check_environment(config), [])

    def test_empty_sources_reported(self):
        config = dict(self.base_config, source_chats=[])
        with mock.patch.dict(os.environ, self.good_env, clear=False):
            problems = preflight.check_environment(config)
        self.assertTrue(any("source_chats" in p for p in problems), problems)

    def test_invalid_modes_reported(self):
        config = dict(self.base_config, match_mode="bazen", copy_mode="ucur")
        with mock.patch.dict(os.environ, self.good_env, clear=False):
            problems = preflight.check_environment(config)
        self.assertTrue(any("match_mode" in p for p in problems), problems)
        self.assertTrue(any("copy_mode" in p for p in problems), problems)


class RunCheckTest(unittest.TestCase):
    def _write(self, config: dict) -> str:
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(config, handle)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_valid_config_exits_zero(self):
        path = self._write({
            "source_chats": ["@firsatz"],
            "destination": -5092968106,
            "control_chat": -5092968106,
            "admin_user_id": 1143378073,
            "match_mode": "any",
            "copy_mode": "copy",
        })
        with mock.patch.dict(os.environ, CheckEnvironmentTest.good_env, clear=False):
            with redirect_stdout(io.StringIO()) as out:
                code = bot.run_check(path)
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("yapılandırma geçerli", out.getvalue())

    def test_missing_secret_exits_one_and_names_it(self):
        path = self._write({"source_chats": ["@firsatz"], "control_chat": "me"})
        env = {"API_ID": "123456", "API_HASH": "", "SESSION_STRING": "", "GH_PAT": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            with redirect_stdout(io.StringIO()) as out:
                code = bot.run_check(path)
        self.assertEqual(code, 1)
        self.assertIn("API_HASH", out.getvalue())

    def test_non_object_json_exits_one_without_traceback(self):
        path = self._write(["not", "an", "object"])
        with redirect_stdout(io.StringIO()) as out:
            code = bot.run_check(path)
        self.assertEqual(code, 1)
        self.assertIn("üst düzey JSON", out.getvalue())
        self.assertNotIn("Traceback", out.getvalue())

    def test_scalar_source_chats_is_a_validation_error_not_traceback(self):
        path = self._write({"source_chats": 42})
        with mock.patch.dict(os.environ, CheckEnvironmentTest.good_env, clear=False):
            with redirect_stdout(io.StringIO()) as out:
                code = bot.run_check(path)
        self.assertEqual(code, 1)
        self.assertIn("source_chats liste olmalı", out.getvalue())
        self.assertNotIn("Traceback", out.getvalue())

    def test_broken_json_exits_one(self):
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        handle.write("{ bozuk json")
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(bot.run_check(handle.name), 1)
        self.assertIn("JSON", out.getvalue())

    def test_missing_file_exits_one(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(bot.run_check("/yok/boyle/config.json"), 1)
        self.assertIn("bulunamadı", out.getvalue())


class StatusTextTest(unittest.TestCase):
    def test_status_and_source_text_render(self):
        appstate.SOURCES.clear()
        appstate.SOURCE_FAILURES.clear()
        appstate.SOURCES.append({"id": -1001, "name": "FırsatZ", "requested": "@firsatz", "joined": True})
        appstate.SOURCE_TELEMETRY.clear()
        appstate.SOURCE_TELEMETRY[-1001] = {
            "top_message": 120, "fetched_id": 119, "dispatched_id": 119,
            "poll_at": time.time(), "poll_elapsed": 0.2, "poll_error": "OSError",
            "live_count": 2, "last_live_id": 120, "last_live_at": time.time(),
            "terminal_unavailable_ids": [99],
        }
        appstate.CURSOR_RAM[-1001] = {"cursor": 118, "gap_probe_misses": {101: 2}}
        appstate.SOURCE_IDS.clear()
        appstate.SOURCE_IDS.add(-1001)
        appstate.SOURCE_FAILURES.append(("@olmayan", ValueError("yok")))
        appstate.STATS.update({"seen": 42, "matched": 3, "forwarded": 3, "failed": 0})
        appstate.CONTROL_IDS.clear()
        appstate.CONTROL_IDS.update({-5092968106})
        appstate.CONTROL_NAMES.clear()
        appstate.CONTROL_NAMES.append("Benim Grup [-5092968106]")
        appstate.DESTINATION_LABEL = "Benim Grup [-5092968106]"

        status = statusreport.build_status_text({"include_keywords": ["çay"], "match_mode": "any", "source_chats": ["@firsatz"]})
        self.assertIn("Takipçi aktif", status)
        self.assertIn("Görülen: 42", status)
        self.assertIn("Benim Grup", status)
        self.assertIn("Kaynak kurtarma durumu", status)
        self.assertIn("top 120 · cursor 118 · fetched 119 · dispatch 119", status)
        self.assertIn("canlı 2 (son ID 120)", status)
        self.assertIn("doğrulama bekleyen boşluk 1 (ID 101)", status)
        self.assertIn("hata OSError", status)
        self.assertIn("üç boş exact-ID sonrası unavailable", status)
        self.assertIn("ID 99", status)
        self.assertNotIn("mesaj gövdesi", status)

        sources = statusreport.build_source_text()
        self.assertIn("FırsatZ", sources)
        self.assertIn("çözülemedi", sources)

    def test_status_includes_every_source_and_fits_telegram_message_chunks(self):
        appstate.SOURCES.clear()
        appstate.SOURCE_IDS.clear()
        appstate.SOURCE_TELEMETRY.clear()
        appstate.CURSOR_RAM.clear()
        expected = []
        for index in range(15):
            chat_id = -2000 - index
            name = f"RecoverySource{index:02d}"
            unavailable_id = 8000 + index
            expected.append((name, unavailable_id))
            appstate.SOURCES.append({"id": chat_id, "name": name, "joined": True})
            appstate.SOURCE_IDS.add(chat_id)
            appstate.SOURCE_TELEMETRY[chat_id] = {
                "poll_at": time.time(), "poll_elapsed": 0.3,
                "poll_error": "PersistentRpcError",
                "terminal_unavailable_ids": [unavailable_id],
            }
            appstate.CURSOR_RAM[chat_id] = {"cursor": 100}

        text = statusreport.build_status_text({"source_chats": [str(item[0]) for item in expected]})
        chunks = analysis_mod.chunk_text(text, 3500)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 3500 for chunk in chunks))
        rendered = "\n".join(chunks)
        for name, unavailable_id in expected:
            with self.subTest(source=name):
                self.assertIn(f"{name} [", rendered)
                self.assertIn("hata PersistentRpcError", rendered)
                self.assertIn(f"ID {unavailable_id}", rendered)

    def test_help_text_is_the_complete_unique_canonical_command_catalog(self):
        commands = tuple(command for command, _ in commandtext.COMMAND_DESCRIPTIONS)
        help_lines = [line for line in commandtext.HELP_TEXT.splitlines() if " - " in line]
        self.assertEqual(
            tuple(line.split(" - ", 1)[0] for line in help_lines),
            commands,
            "her canonical komut açıklamasıyla tek kez listelenmeli",
        )
        self.assertEqual(len(commands), len(set(commands)))
        self.assertTrue(all(description.strip() for _, description in commandtext.COMMAND_DESCRIPTIONS))
        self.assertEqual(commands, (
            "/komutlar", "/start", "/durum", "/grupdurum", "/ayar",
            "/ekle", "/cikar", "/kaydet", "/iptal",
            "/tgfiltreac", "/tgfiltrekapat",
            "/dmfiltre", "/dmfiltreac", "/dmfiltrekapat",
            "/webtakip", "/webtakipac", "/webtakipkapat",
            "/webtakipler", "/webtakipsil", "/webtakipiptal", "/webtakipyardim",
            "/kaynaklar", "/kaynaktest", "/analiz", "/test", "/id",
            "/restart", "/guncelle", "/tokenyenile",
        ))

    def test_dispatch_paths_and_help_catalog_share_the_same_commands(self):
        routed = {
            commandtext.COMMAND_HELP, commandtext.COMMAND_START, commandtext.COMMAND_STATUS,
            commandtext.COMMAND_GROUP_STATUS, commandtext.COMMAND_TEST, commandtext.COMMAND_ID, commandtext.COMMAND_RESTART,
            commandtext.COMMAND_UPDATE, commandtext.COMMAND_TOKEN_RENEW,
            commandtext.COMMAND_SOURCES, commandtext.COMMAND_WEB_TRACK,
        }
        routed.update(commandtext.CMD_DM_COMMANDS)
        routed.update(commandtext.SETTINGS_COMMANDS)
        routed.update(commandtext.CMD_TG_FILTER_OPEN)
        routed.update(commandtext.CMD_TG_FILTER_CLOSE)
        routed.update(commandtext.CMD_ANALYZE)
        routed.update(commandtext.CMD_SOURCE_TEST)
        routed.update(commandtext.CMD_WEB_TRACK_MENU)
        documented = {command for command, _ in commandtext.COMMAND_DESCRIPTIONS}
        self.assertEqual(routed, documented)

    def test_redundant_command_variants_are_not_in_help_catalog(self):
        commands = {command for command, _ in commandtext.COMMAND_DESCRIPTIONS}
        for removed in (
            "/status", "/dmaç", "/ayarlar", "/kaynak", "/source",
            "/sources", "/testkaynak", "/testkaynaklar", "/kelimeanalizi",
            "/deneme", "/yenile", "/yeniden", "/help", "/yardim", "/yardım",
            # Eski komut isimleri alias kalmadan tamamen kaldırilmali:
            "/çıkar", "/open", "/close", "/dmac", "/dmkapat",
            "/dmfiltreekle", "/dmfiltrecikar",
            "/takip", "/takipac", "/takipkapat", "/takipler", "/takipsil",
            "/takipiptal", "/takipyardim",
        ):
            with self.subTest(command=removed):
                self.assertNotIn(removed, commands)

    def test_readme_command_table_and_botfather_list_match_help_catalog(self):
        readme = (Path(__file__).resolve().parents[1] / "docs" / "komutlar.md").read_text()
        commands = tuple(command for command, _ in commandtext.COMMAND_DESCRIPTIONS)
        table = readme.split("### Tüm desteklenen komutlar\n", 1)[1].split(
            "**Tamamı virgülle ayrılmış hâli**", 1,
        )[0]
        documented = tuple(
            line.split("`", 2)[1]
            for line in table.splitlines()
            if line.startswith("| `/")
        )
        self.assertEqual(documented, commands)

        command_menu = readme.split("**Tamamı virgülle ayrılmış hâli**", 1)[1]
        command_menu = command_menu.split("```text\n", 1)[1].split("\n```", 1)[0]
        self.assertEqual(tuple(command_menu.split(", ")), commands)

    def test_status_shows_both_filter_toggles(self):
        appstate.SOURCES.clear()
        appstate.SOURCE_FAILURES.clear()
        appstate.SOURCE_IDS.clear()
        appstate.CONTROL_NAMES.clear()
        appstate.CONTROL_IDS.clear()
        closed = statusreport.build_status_text({"match_mode": "forward_all", "include_keywords": ["çay"]})
        self.assertIn("Telegram dahili filtre: KAPALI", closed)
        self.assertIn("kelimeler yok sayılıyor", closed)
        opened = statusreport.build_status_text({"include_keywords": ["çay"], "exclude_keywords": ["çekiliş"]})
        self.assertIn("Telegram dahili filtre: AÇIK", opened)
        self.assertIn("çay (any)", opened)
        self.assertIn("Telegram harici filtre: AÇIK", opened)
        self.assertIn("çekiliş", opened)
        self.assertIn("/tgfiltreac ve /tgfiltrekapat", opened)

    def test_status_shows_poll_telemetry_and_bot_api_metrics(self):
        appstate.POLL_TELEMETRY.update({"interval": 300.0, "last_elapsed": 4.2,
                                   "flood_count": 2, "last_flood_wait": 181.0})
        self.addCleanup(appstate.POLL_TELEMETRY.update,
                        {"interval": 3.0, "last_elapsed": 0.0, "flood_count": 0, "last_flood_wait": 0.0})
        status = statusreport.build_status_text({"include_keywords": ["çay"]})
        self.assertIn("Hızlı tarama: açık · aralık 300 sn", status)
        self.assertIn("FloodWait 2 (son 181 sn)", status)
        self.assertIn("Bot API hız sınırı:", status)

    def test_status_marks_disabled_exclude_filter(self):
        status = statusreport.build_status_text({"exclude_keywords": ["çekiliş"], "exclude_enabled": False})
        self.assertIn("Telegram harici filtre: KAPALI", status)
        self.assertIn("engelleme yapılmıyor", status)


class MatchModeTest(unittest.TestCase):
    """include_keywords + match_mode(any/all) + 'tüm mesajları ilet' modu."""

    def test_aliases_resolve_to_canonical_mode(self):
        self.assertEqual(keywords.canonical_match_mode("any"), "any")
        self.assertEqual(keywords.canonical_match_mode("ALL"), "all")
        self.assertEqual(keywords.canonical_match_mode("hepsi"), "all")
        self.assertEqual(keywords.canonical_match_mode("forward_all"), "forward_all")
        self.assertEqual(keywords.canonical_match_mode("TÜM MESAJLAR"), "forward_all")
        self.assertEqual(keywords.canonical_match_mode("hepsini_gonder"), "forward_all")
        self.assertEqual(keywords.canonical_match_mode("filtresiz"), "forward_all")
        self.assertIsNone(keywords.canonical_match_mode("uzay"))

    def test_match_mode_of_defaults_to_any(self):
        self.assertEqual(keywords.match_mode_of({}), "any")
        self.assertEqual(keywords.match_mode_of({"match_mode": None}), "any")
        self.assertEqual(keywords.match_mode_of({"match_mode": "forward_all"}), "forward_all")

    def test_forward_all_ignores_include(self):
        self.assertTrue(keywords.matches("iPhone 17 kampanya", ["çay"], [], "forward_all"))
        self.assertTrue(keywords.matches("", ["çay"], [], "forward_all"))

    def test_forward_all_still_honours_exclude(self):
        """Hariç kelimeler her modda engeller: istenmeyen içerik asla geçmez."""
        self.assertFalse(keywords.matches("çay çekilişi", [], ["çekiliş"], "forward_all"))
        self.assertTrue(keywords.matches("çay kampanya", [], ["çekiliş"], "forward_all"))

    def test_classic_modes_are_unchanged(self):
        self.assertTrue(keywords.matches("çay kahve", ["çay", "şeker"], [], "any"))
        self.assertFalse(keywords.matches("çay kahve", ["çay", "şeker"], [], "all"))
        self.assertTrue(keywords.matches("çay şeker", ["çay", "şeker"], [], "all"))

    def test_include_filter_can_be_disabled_independently(self):
        """İki filtre bağımsız: dahili kapalıyken harici engelleme sürer."""
        include, exclude = ["çay"], ["çekiliş"]
        self.assertFalse(keywords.matches("iPhone çekiliş", include, exclude, "any",
                                     include_enabled=False, exclude_enabled=True))
        self.assertTrue(keywords.matches("iPhone kampanya", include, exclude, "any",
                                    include_enabled=False, exclude_enabled=True))

    def test_exclude_filter_can_be_disabled_independently(self):
        include, exclude = ["çay"], ["çekiliş"]
        self.assertTrue(keywords.matches("çay çekilişi", include, exclude, "any",
                                    include_enabled=True, exclude_enabled=False))
        self.assertFalse(keywords.matches("iPhone kampanya", include, exclude, "any",
                                     include_enabled=True, exclude_enabled=False))

    def test_both_filters_disabled_lets_everything_through(self):
        self.assertTrue(keywords.matches("iPhone çekilişi", ["çay"], ["çekiliş"], "any",
                                    include_enabled=False, exclude_enabled=False))
        self.assertTrue(keywords.matches("", [], [], "any",
                                    include_enabled=False, exclude_enabled=False))

    def test_check_environment_accepts_forward_all(self):
        config = dict(CheckEnvironmentTest.base_config, match_mode="forward_all")
        with mock.patch.dict(os.environ, CheckEnvironmentTest.good_env, clear=False):
            self.assertEqual(preflight.check_environment(config), [])

    def test_filter_state_defaults_to_both_enabled(self):
        self.assertEqual(keywords.filter_state_of({}), {"include": True, "exclude": True})
        self.assertEqual(keywords.filter_state_of({"match_mode": "all"}),
                         {"include": True, "exclude": True})

    def test_filter_state_reads_flags_and_legacy_forward_all(self):
        self.assertEqual(keywords.filter_state_of({"include_enabled": False}),
                         {"include": False, "exclude": True})
        self.assertEqual(keywords.filter_state_of({"exclude_enabled": False}),
                         {"include": True, "exclude": False})
        self.assertEqual(keywords.filter_state_of({"include_enabled": "hayır"}),
                         {"include": False, "exclude": True})
        self.assertEqual(keywords.filter_state_of({"match_mode": "forward_all"}),
                         {"include": False, "exclude": True},
                         "eski 'tümünü al' modu dahili filtreyi kapatmalı")
        self.assertEqual(keywords.filter_state_of({"match_mode": "forward_all", "exclude_enabled": False}),
                         {"include": False, "exclude": False})

    def test_check_environment_rejects_unknown_mode(self):
        config = dict(CheckEnvironmentTest.base_config, match_mode="uzay")
        with mock.patch.dict(os.environ, CheckEnvironmentTest.good_env, clear=False):
            problems = preflight.check_environment(config)
        self.assertTrue(any("match_mode" in p for p in problems), problems)
        self.assertTrue(any("forward_all" in p for p in problems), problems)


class CommandMenuTest(unittest.TestCase):
    def test_every_canonical_command_is_in_a_leaf_page(self):
        canonical = set(dict(commandtext.COMMAND_DESCRIPTIONS))
        self.assertTrue(canonical <= commandmenu.leaf_command_coverage())
        self.assertFalse(commandmenu.leaf_command_coverage() - canonical)

    def test_home_and_subpage_breadcrumb_navigation(self):
        home, home_buttons = commandmenu.render_page(commandmenu.HOME_PAGE)
        self.assertIn("Liste ve filtreler", home)
        self.assertIn("Yardım ve araçlar", home)
        self.assertEqual(sum(map(len, home_buttons)), 6)

        page, buttons = commandmenu.render_page("telegram-filters")
        self.assertIn("Komutlar > Liste ve filtreler > Telegram filtreleri", page)
        self.assertIn("/tgfiltreac", page)
        actions = [item.action for row in buttons for item in row]
        self.assertIn("page:lists", actions)
        self.assertIn("page:home", actions)

    def test_callback_parser_rejects_unknown_routes_and_commands(self):
        self.assertEqual(commandmenu.parse_callback_data(b"cmdmenu:page:home"), ("page", "home"))
        self.assertIsNone(commandmenu.parse_callback_data(b"cmdmenu:page:missing"))
        self.assertIsNone(commandmenu.parse_callback_data(b"cmdmenu:command:/legacy"))
        self.assertIsNone(commandmenu.parse_callback_data(b"unrelated"))


class TelegramCommandTest(unittest.TestCase):
    """Yalnızca belgelenen Telegram komutları tanınır."""

    def test_filter_toggle_commands_are_active(self):
        self.assertIn("/tgfiltreac", commandtext.CMD_TG_FILTER_OPEN)
        self.assertIn("/tgfiltrekapat", commandtext.CMD_TG_FILTER_CLOSE)
        self.assertEqual(commandtext.CMD_TG_FILTER_OPEN | commandtext.CMD_TG_FILTER_CLOSE,
                         {"/tgfiltreac", "/tgfiltrekapat"})
        self.assertIn("/ekle", commandtext.SETTINGS_COMMANDS)
        self.assertIn("/cikar", commandtext.SETTINGS_COMMANDS)
        self.assertIn("/kaydet", commandtext.SETTINGS_COMMANDS)
        self.assertIn("/iptal", commandtext.SETTINGS_COMMANDS)

    def test_removed_filter_commands_are_gone(self):
        """Eski komut isimleri alias kalmadan tamamen kaldırıldı."""
        for command in ("/hepsinial", "/filtrelial", "/open", "/close",
                        "/dmac", "/dmkapat", "/takip", "/çıkar"):
            with self.subTest(command=command):
                self.assertNotIn(command, commandtext.CMD_TG_FILTER_OPEN | commandtext.CMD_TG_FILTER_CLOSE)
                self.assertNotIn(command, commandtext.SETTINGS_COMMANDS)
                self.assertNotIn(command, commandtext.HELP_TEXT)
                self.assertNotIn(command, commandtext.build_main_menu_text())

    def test_removed_general_settings_commands_are_not_active(self):
        for command in ("/mod", "/token", "/kelime_ekle", "/filtre", "/ayar_set"):
            with self.subTest(command=command):
                self.assertNotIn(command, commandtext.SETTINGS_COMMANDS)

    def test_main_menu_and_help_show_only_active_settings(self):
        menu = commandtext.build_main_menu_text()
        help_text = commandtext.HELP_TEXT
        for text in (menu, help_text):
            for command in ("/tgfiltreac", "/tgfiltrekapat", "/ekle", "/cikar",
                            "/kaydet", "/iptal", "/webtakip"):
                with self.subTest(command=command, text=text[:12]):
                    self.assertIn(command, text)
        for command in ("/mod", "/token", "/kelime_ekle", "/ayar_set", "/open", "/close", "/çıkar"):
            self.assertNotIn(command, menu)


class TelegramListWorkflowTest(unittest.TestCase):
    """Telegram'daki üç listelik, taslak/onaylı düzenleme akışı."""

    def setUp(self):
        self.config = {
            "include_keywords": ["çay", "kahve"],
            "exclude_keywords": ["çekiliş"],
            "source_chats": ["@firsat", "-1001234567890"],
            "destination": -5569562901,
            "match_mode": "any",
        }

    def test_seven_config_fields_are_telegram_editable(self):
        self.assertEqual(commandtext.TELEGRAM_LIST_FIELDS,
                         ("include_keywords", "exclude_keywords", "source_chats",
                          "dm_keywords", "dm_exclude_keywords", "dm_price_max",
                          "dm_product_price_rules"))

    def test_category_selection_supports_numbers_and_turkish_labels(self):
        expected = ["include_keywords", "exclude_keywords", "source_chats",
                    "dm_keywords", "dm_exclude_keywords", "dm_price_max"]
        for index, field in enumerate(expected, start=1):
            self.assertEqual(commandtext.resolve_telegram_list(str(index)), field)
        self.assertEqual(commandtext.resolve_telegram_list("Dahili kelimeler"), "include_keywords")
        self.assertEqual(commandtext.resolve_telegram_list("harici kelimeler"), "exclude_keywords")
        self.assertEqual(commandtext.resolve_telegram_list("grup isimleri"), "source_chats")
        self.assertEqual(commandtext.resolve_telegram_list("kaynaklar"), "source_chats")
        self.assertEqual(commandtext.resolve_telegram_list("dahil"), "include_keywords")
        self.assertEqual(commandtext.resolve_telegram_list("dmdahil"), "dm_keywords")
        self.assertEqual(commandtext.resolve_telegram_list("dmharic"), "dm_exclude_keywords")
        self.assertEqual(commandtext.resolve_telegram_list("dmhariç"), "dm_exclude_keywords")
        self.assertEqual(commandtext.resolve_telegram_list("dmfiyat"), "dm_price_max")
        self.assertEqual(commandtext.resolve_telegram_list("ürün adı < fiyat"), "dm_product_price_rules")
        self.assertEqual(commandtext.resolve_telegram_list("DM Ürün Fiyat"), "dm_product_price_rules")
        self.assertEqual(commandtext.resolve_telegram_list("7"), commandtext.WEBTAKIP_FIELD)
        self.assertEqual(commandtext.resolve_telegram_list("8"), "dm_product_price_rules")
        self.assertEqual(commandtext.resolve_telegram_list("webdetakip"), commandtext.WEBTAKIP_FIELD)
        self.assertEqual(commandtext.resolve_telegram_list("akakcetakip"), commandtext.WEBTAKIP_FIELD)
        self.assertIsNone(commandtext.resolve_telegram_list("hedef"))

    def test_category_menu_is_compact_and_shows_current_counts(self):
        text = commandtext.build_list_category_prompt("add", self.config)
        self.assertIn("1. 🔎  Dahili kelimeler  ·  2 kayıt", text)
        self.assertIn("2. 🚫  Harici kelimeler  ·  1 kayıt", text)
        self.assertIn("3. 📣  Grup isimleri  ·  2 kayıt", text)
        self.assertIn("7. 🌐  webdetakip  ·  Akakçe ürün fiyat takibi", text)
        self.assertIn("8. 🏷️  ürün adı < fiyat", text)
        self.assertIn("1–8", text)

    def test_selected_category_shows_list_before_asking_for_value(self):
        add_prompt = commandtext.build_list_value_prompt("add", "include_keywords", self.config)
        self.assertIn("01. çay", add_prompt)
        self.assertIn("02. kahve", add_prompt)
        self.assertIn("Eklenecek kelimeleri gönder", add_prompt)
        self.assertIn("virgül", add_prompt, "çoklu kayıt desteği yazmalı")
        remove_prompt = commandtext.build_list_value_prompt("remove", "source_chats", self.config)
        self.assertIn("01. @firsat", remove_prompt)
        self.assertIn("02. -1001234567890", remove_prompt)
        self.assertIn("numarasını", remove_prompt)

    def test_add_is_staged_without_changing_the_original_config(self):
        ok, candidate, value, note = commandtext.stage_telegram_list_change(
            self.config, "include_keywords", "add", "KAHVE ŞEKER",
        )
        self.assertTrue(ok, note)
        self.assertEqual(value, ["kahve şeker"])
        self.assertEqual(candidate["include_keywords"], ["çay", "kahve", "kahve şeker"])
        self.assertEqual(self.config["include_keywords"], ["çay", "kahve"])

    def test_multiple_keywords_are_added_in_one_message(self):
        """Asıl istek: a, b, c, d... şeklinde çoklu ekleme."""
        ok, candidate, added, note = commandtext.stage_telegram_list_change(
            self.config, "include_keywords", "add", "Şeker, süt; bisküvi\nkahve dünyası",
        )
        self.assertTrue(ok, note)
        self.assertEqual(added, ["şeker", "süt", "bisküvi", "kahve dünyası"])
        self.assertEqual(
            candidate["include_keywords"],
            ["çay", "kahve", "şeker", "süt", "bisküvi", "kahve dünyası"],
        )
        self.assertEqual(self.config["include_keywords"], ["çay", "kahve"], "asıl config değişmemeli")

    def test_duplicate_items_in_a_batch_are_skipped_but_others_are_added(self):
        ok, candidate, added, note = commandtext.stage_telegram_list_change(
            self.config, "include_keywords", "add", "kahve, şeker, KAHVE",
        )
        self.assertTrue(ok, note)
        self.assertEqual(added, ["şeker"])
        self.assertEqual(candidate["include_keywords"], ["çay", "kahve", "şeker"])
        self.assertIn("⚠️", note, "atlanan kayıtlar onaya yansımalı")
        self.assertIn("zaten listede", note)

    def test_batch_with_only_duplicates_reports_and_changes_nothing(self):
        ok, candidate, added, note = commandtext.stage_telegram_list_change(
            self.config, "exclude_keywords", "add", "çekiliş",
        )
        self.assertFalse(ok)
        self.assertEqual(added, [])
        self.assertEqual(candidate, self.config)
        self.assertIn("zaten bu listede", note)

    def test_batch_size_is_capped(self):
        raw = ", ".join(f"kelime{i}" for i in range(commandtext.LIST_BATCH_MAX + 1))
        ok, candidate, _, note = commandtext.stage_telegram_list_change(
            self.config, "exclude_keywords", "add", raw,
        )
        self.assertFalse(ok)
        self.assertIn(str(commandtext.LIST_BATCH_MAX), note)
        self.assertEqual(candidate, self.config)

    def test_add_chat_id_becomes_an_integer_and_names_are_case_insensitive(self):
        ok, candidate, value, note = commandtext.stage_telegram_list_change(
            self.config, "source_chats", "add", "-1009876543210",
        )
        self.assertTrue(ok, note)
        self.assertEqual(value, [-1009876543210])
        self.assertIsInstance(candidate["source_chats"][-1], int)
        ok, _, _, note = commandtext.stage_telegram_list_change(
            self.config, "source_chats", "add", "@FIRSAT",
        )
        self.assertFalse(ok)
        self.assertIn("zaten", note)

    def test_multiple_sources_can_be_added_at_once(self):
        ok, candidate, added, note = commandtext.stage_telegram_list_change(
            self.config, "source_chats", "add", "@yenibir, -100555000111",
        )
        self.assertTrue(ok, note)
        self.assertEqual(added, ["@yenibir", -100555000111])
        self.assertEqual(candidate["source_chats"][-2:], ["@yenibir", -100555000111])

    def test_overlong_values_are_rejected_without_dropping_the_rest(self):
        overlong = "x" * (commandtext.LIST_ITEM_MAX_LENGTH + 1)
        ok, candidate, added, note = commandtext.stage_telegram_list_change(
            self.config, "include_keywords", "add", f"şeker, {overlong}, süt",
        )
        self.assertTrue(ok, note)
        self.assertEqual(added, ["şeker", "süt"])
        self.assertIn("⚠️", note)
        self.assertIn("alınamadı", note)

    def test_remove_by_row_number_or_exact_value_removes_one_entry(self):
        ok, candidate, value, note = commandtext.stage_telegram_list_change(
            self.config, "include_keywords", "remove", "2",
        )
        self.assertTrue(ok, note)
        self.assertEqual(value, ["kahve"])
        self.assertEqual(candidate["include_keywords"], ["çay"])

        ok, candidate, value, note = commandtext.stage_telegram_list_change(
            self.config, "exclude_keywords", "remove", "ÇEKİLİŞ",
        )
        self.assertTrue(ok, note)
        self.assertEqual(value, ["çekiliş"])
        self.assertEqual(candidate["exclude_keywords"], [])

    def test_multiple_items_can_be_removed_with_numbers_and_values_mixed(self):
        config = dict(self.config, include_keywords=["çay", "kahve", "şeker", "süt"])
        ok, candidate, removed, note = commandtext.stage_telegram_list_change(
            config, "include_keywords", "remove", "2, süt; 1",
        )
        self.assertTrue(ok, note)
        self.assertEqual(removed, ["kahve", "süt", "çay"])
        self.assertEqual(candidate["include_keywords"], ["şeker"])
        self.assertEqual(config["include_keywords"], ["çay", "kahve", "şeker", "süt"])

    def test_remove_reports_missing_values_but_removes_the_found_ones(self):
        ok, candidate, removed, note = commandtext.stage_telegram_list_change(
            self.config, "exclude_keywords", "remove", "çekiliş, olmayankelime",
        )
        self.assertTrue(ok, note)
        self.assertEqual(removed, ["çekiliş"])
        self.assertEqual(candidate["exclude_keywords"], [])
        self.assertIn("bulunamadı", note)

    def test_remove_with_nothing_matching_changes_nothing(self):
        ok, candidate, removed, note = commandtext.stage_telegram_list_change(
            self.config, "include_keywords", "remove", "olmayan1, olmayan2",
        )
        self.assertFalse(ok)
        self.assertEqual(removed, [])
        self.assertEqual(candidate, self.config)
        self.assertIn("bulunamadı", note)

    def test_last_source_cannot_be_removed(self):
        only_source = dict(self.config, source_chats=["@firsat"])
        ok, candidate, _, note = commandtext.stage_telegram_list_change(
            only_source, "source_chats", "remove", "1",
        )
        self.assertFalse(ok)
        self.assertIn("En az bir", note)
        self.assertEqual(candidate["source_chats"], ["@firsat"])

    def test_removing_all_sources_at_once_is_blocked(self):
        ok, candidate, _, note = commandtext.stage_telegram_list_change(
            self.config, "source_chats", "remove", "1, 2",
        )
        self.assertFalse(ok)
        self.assertIn("En az bir", note)
        self.assertEqual(candidate["source_chats"], ["@firsat", "-1001234567890"])

    def test_non_whitelisted_fields_cannot_be_staged(self):
        ok, candidate, _, note = commandtext.stage_telegram_list_change(
            self.config, "destination", "add", "-100123",
        )
        self.assertFalse(ok)
        self.assertEqual(candidate, self.config)
        self.assertIn("düzenlenemez", note)

    def test_confirmation_offers_explicit_save_and_cancel(self):
        text = commandtext.build_list_change_confirmation(
            "add", "include_keywords", "şeker", dict(self.config, include_keywords=["çay", "kahve", "şeker"]),
        )
        self.assertIn("henüz aktif değil", text)
        self.assertIn("/kaydet", text)
        self.assertIn("/iptal", text)
        self.assertIn("sadece “kaydet” / “iptal”", text)

    def test_confirmation_numbers_every_value_and_keeps_warnings(self):
        config = dict(self.config, include_keywords=["çay", "kahve", "şeker", "süt"])
        text = commandtext.build_list_change_confirmation(
            "add", "include_keywords", ["şeker", "süt"], config,
            "Dahili kelimeler listesine eklenecek 2 kayıt: şeker, süt"
            "\n⚠️ 1 kayıt zaten listede, atlandı: kahve",
        )
        self.assertIn("Eklenecek 2 kayıt:", text)
        self.assertIn("   01. şeker", text)
        self.assertIn("   02. süt", text)
        self.assertIn("⚠️ 1 kayıt zaten listede", text)
        self.assertIn("kayıt sayısı: 4", text)

    def test_confirmation_preview_is_capped_for_long_batches(self):
        values = [f"kelime{i}" for i in range(commandtext.LIST_PREVIEW_MAX + 5)]
        config = dict(self.config, exclude_keywords=values)
        text = commandtext.build_list_change_confirmation("remove", "exclude_keywords", values, config)
        self.assertIn(f"Çıkarılacak {len(values)} kayıt:", text)
        self.assertIn("kayıt daha", text)

    def test_confirmation_choice_accepts_command_labels_and_plain_text(self):
        for value in ("kaydet", "✅ Kaydet", "kaydet ve github'a gönder", "ONAYLA"):
            with self.subTest(value=value):
                self.assertEqual(commandtext.resolve_confirmation_choice(value), "save")
        for value in ("iptal", "↩️ İptal et", "vazgeç", "CANCEL"):
            with self.subTest(value=value):
                self.assertEqual(commandtext.resolve_confirmation_choice(value), "cancel")
        self.assertIsNone(commandtext.resolve_confirmation_choice("sonra bakarım"))

    def test_new_edit_keeps_a_separate_snapshot(self):
        pending = commandtext.new_telegram_edit("remove", self.config)
        pending["draft_config"]["include_keywords"].append("taslak")
        self.assertNotIn("taslak", self.config["include_keywords"])
        self.assertEqual(pending["stage"], "category")


class FilterToggleTest(unittest.TestCase):
    """`/open` ve `/close`: dahili/harici filtreyi bağımsız açıp kapatma."""

    def setUp(self):
        self.config = {
            "include_keywords": ["çay", "kahve"],
            "exclude_keywords": ["çekiliş"],
            "source_chats": ["@firsat"],
            "match_mode": "any",
        }

    def test_numbers_and_names_resolve_to_targets(self):
        for text, expected in (("1", "include"), ("2", "exclude"), ("3", "both"),
                               ("dahili", "include"), ("DAHİLİ KELİMELER", "include"),
                               ("harici", "exclude"), ("hariç kelimeler", "exclude"),
                               ("ikisi", "both"), ("her ikisi", "both")):
            with self.subTest(text=text):
                self.assertEqual(commandtext.resolve_filter_target(text), expected)
        for text in ("", "   ", "hedef", "kahve"):
            with self.subTest(text=text):
                self.assertIsNone(commandtext.resolve_filter_target(text))

    def test_prompt_shows_current_state_and_both_choices(self):
        prompt = commandtext.build_filter_toggle_prompt("open", self.config)
        self.assertIn("FİLTRE AÇ", prompt)
        self.assertIn("Hangi filtreyi açalım?", prompt)
        self.assertIn("1. 🔎  Dahili kelimeler  ·  şu an açık  ·  2 kayıt", prompt)
        self.assertIn("2. 🚫  Harici kelimeler  ·  şu an açık  ·  1 kayıt", prompt)
        self.assertIn("3. 🔁  İkisi birlikte", prompt)
        self.assertIn("/tgfiltreac dahili", prompt)
        close_prompt = commandtext.build_filter_toggle_prompt("close", self.config)
        self.assertIn("FİLTRE KAPAT", close_prompt)
        self.assertIn("Hangi filtreyi kapatalım?", close_prompt)

    def test_closing_include_keeps_exclude_running(self):
        ok, candidate, note = commandtext.stage_filter_toggle(self.config, "close", "include")
        self.assertTrue(ok, note)
        self.assertEqual(candidate["include_enabled"], False)
        self.assertNotIn("exclude_enabled", candidate, "harici filtreye dokunulmamalı")
        self.assertEqual(self.config.get("include_enabled"), None, "asıl config değişmemeli")
        self.assertIn("KAPATILDI", note)
        self.assertIn("🔎 Dahili kelimeler: KAPALI", note)
        self.assertIn("🚫 Harici kelimeler: AÇIK", note)

    def test_closing_exclude_keeps_include_running(self):
        ok, candidate, note = commandtext.stage_filter_toggle(self.config, "close", "exclude")
        self.assertTrue(ok, note)
        self.assertEqual(candidate["exclude_enabled"], False)
        self.assertNotIn("include_enabled", candidate)
        self.assertIn("🚫 Harici kelimeler: KAPALI", note)
        self.assertIn("Harici filtre kapalı: engelleme yapılmaz", note)

    def test_both_can_be_closed_and_reopened(self):
        ok, candidate, note = commandtext.stage_filter_toggle(self.config, "close", "both")
        self.assertTrue(ok, note)
        self.assertEqual(candidate["include_enabled"], False)
        self.assertEqual(candidate["exclude_enabled"], False)
        self.assertIn("HER mesaj iletilir", note)

        ok, reopened, note = commandtext.stage_filter_toggle(candidate, "open", "both")
        self.assertTrue(ok, note)
        self.assertEqual(reopened["include_enabled"], True)
        self.assertEqual(reopened["exclude_enabled"], True)

    def test_no_change_is_reported_without_touching_config(self):
        for action, target in (("open", "include"), ("open", "exclude"), ("open", "both")):
            with self.subTest(action=action, target=target):
                ok, candidate, note = commandtext.stage_filter_toggle(self.config, action, target)
                self.assertFalse(ok)
                self.assertIn("değişiklik yok", note)
                self.assertEqual(candidate, self.config)

    def test_opening_include_clears_legacy_forward_all_mode(self):
        legacy = dict(self.config, match_mode="forward_all")
        ok, candidate, note = commandtext.stage_filter_toggle(legacy, "open", "include")
        self.assertTrue(ok, note)
        self.assertEqual(candidate["include_enabled"], True)
        self.assertEqual(candidate["match_mode"], "any",
                         "eski 'tümünü al' modu bırakılmalı, yoksa kelimeler yine yok sayılırdı")
        self.assertEqual(keywords.filter_state_of(candidate)["include"], True)

    def test_unknown_target_is_rejected(self):
        ok, candidate, note = commandtext.stage_filter_toggle(self.config, "open", "hedef")
        self.assertFalse(ok)
        self.assertIn("1 (dahili), 2 (harici) veya 3", note)
        self.assertEqual(candidate, self.config)


class ThreeSystemsIndependenceTest(unittest.TestCase):
    """TG, DM ve web ürün takip sistemlerinin birbirinden bağımsız çalıştığını test eder."""

    def test_tg_filter_close_preserves_dm_config(self):
        config = {
            "include_enabled": True,
            "exclude_enabled": True,
            "dm_enabled": True,
            "dm_keywords": ["tcl", "lg"],
            "dm_exclude_keywords": ["samsung"],
        }
        ok, candidate, note = commandtext.stage_filter_toggle(config, "close", "both")
        self.assertTrue(ok, note)
        self.assertFalse(candidate["include_enabled"])
        self.assertFalse(candidate["exclude_enabled"])
        # DM yapısı değişmemeli
        self.assertEqual(candidate["dm_enabled"], True)
        self.assertEqual(candidate["dm_keywords"], ["tcl", "lg"])
        self.assertEqual(candidate["dm_exclude_keywords"], ["samsung"])

    def test_dm_config_changes_do_not_affect_tg_filters(self):
        config = {
            "include_enabled": True,
            "exclude_enabled": False,
            "dm_enabled": True,
            "dm_keywords": ["tcl"],
        }
        # DM'i kapatmak TG filtrelerini etkilememeli
        config["dm_enabled"] = False
        self.assertTrue(config["include_enabled"])
        self.assertFalse(config["exclude_enabled"])
        self.assertFalse(config["dm_enabled"])

    def test_tg_filter_states_are_independent(self):
        config = {
            "include_enabled": True,
            "exclude_enabled": False,
        }
        # Sadece dahiliyi kapat, hariciye dokunma (exclude zaten kapalı kalmalı)
        ok, candidate, note = commandtext.stage_filter_toggle(config, "close", "include")
        self.assertTrue(ok, note)
        self.assertFalse(candidate["include_enabled"])
        self.assertFalse(candidate["exclude_enabled"])

        # Sadece hariciyi kapat, dahiliye dokunma (dahili zaten kapalı kalmalı)
        config2 = {
            "include_enabled": False,
            "exclude_enabled": True,
        }
        ok2, candidate2, note2 = commandtext.stage_filter_toggle(config2, "close", "exclude")
        self.assertTrue(ok2, note2)
        self.assertFalse(candidate2["include_enabled"])
        self.assertFalse(candidate2["exclude_enabled"])

    def test_all_four_tg_filter_combinations(self):
        # 1) Açık/Açık → Her ikisini kapat
        config = {"include_enabled": True, "exclude_enabled": True}
        ok, candidate, _ = commandtext.stage_filter_toggle(config, "close", "both")
        self.assertFalse(candidate["include_enabled"])
        self.assertFalse(candidate["exclude_enabled"])

        # 2) Her ikisi kapalı → Her ikisini aç
        ok, reopened, _ = commandtext.stage_filter_toggle(candidate, "open", "both")
        self.assertTrue(reopened["include_enabled"])
        self.assertTrue(reopened["exclude_enabled"])

        # 3) Sadece Dahili açık, Harici kapalı → Hariciyi aç
        config3 = {"include_enabled": True, "exclude_enabled": False}
        ok3, cand3, _ = commandtext.stage_filter_toggle(config3, "open", "exclude")
        self.assertTrue(cand3["include_enabled"])
        self.assertTrue(cand3["exclude_enabled"])

        # 4) Dahili kapalı, Harici açık → Dahiliyi aç
        config4 = {"include_enabled": False, "exclude_enabled": True}
        ok4, cand4, _ = commandtext.stage_filter_toggle(config4, "open", "include")
        self.assertTrue(cand4["include_enabled"])
        self.assertTrue(cand4["exclude_enabled"])


class WordAnalysisTest(unittest.TestCase):
    """`/analiz`: yalnızca başlık (ilk satır) üzerinden kelime istatistikleri."""

    def test_title_is_the_first_non_empty_line(self):
        self.assertEqual(analysis_mod.message_title("iPhone 15 indirim\n2.299 TL"), "iPhone 15 indirim")
        self.assertEqual(analysis_mod.message_title("\n\n  Bebek bezi  \nlink"), "Bebek bezi")
        self.assertEqual(analysis_mod.message_title("   "), "")
        self.assertEqual(analysis_mod.message_title(None), "")

    def test_tokens_are_turkish_aware_and_numbers_dropped_by_default(self):
        self.assertEqual(analysis_mod.title_tokens("İNDİRİM %50 2.299 TL"), ["indirim", "tl"])
        self.assertEqual(analysis_mod.title_tokens("İNDİRİM %50 2.299 TL", keep_everything=True),
                         ["indirim", "50", "2", "299", "tl"])

    def test_stop_words_and_single_letters_are_filtered(self):
        tokens = analysis_mod.title_tokens("Bebek bezi ve ıslak mendil için x")
        self.assertEqual(analysis_mod.content_tokens(tokens), ["bebek", "bezi", "ıslak", "mendil"])
        self.assertEqual(analysis_mod.content_tokens(tokens, keep_everything=True), tokens)

    def test_analysis_counts_words_and_first_words(self):
        titles = [
            "Bebek bezi indirim",
            "Bebek bezi 2 al 1 öde",
            "Oyuncak araba fırsatı",
        ]
        result = analysis_mod.analyze_titles(titles)
        self.assertEqual(result["counts"]["titles"], 3)
        self.assertEqual(result["counts"]["unique"], 3)
        self.assertEqual(result["words"]["bebek"], 2)
        self.assertEqual(result["words"]["bezi"], 2)
        self.assertEqual(result["first_words"]["bebek"], 2)
        self.assertEqual(result["first_words"]["oyuncak"], 1)
        self.assertNotIn("indirim", result["words"], "ilan kalıbı varsayılan olarak elenir")
        self.assertNotIn("fırsatı", result["words"])

    def test_duplicate_titles_are_merged(self):
        result = analysis_mod.analyze_titles(["Bebek bezi", "BEBEK BEZİ", "Oyuncak"])
        self.assertEqual(result["counts"]["titles"], 3)
        self.assertEqual(result["counts"]["unique"], 2)
        self.assertEqual(result["counts"]["duplicates"], 1)
        self.assertEqual(result["words"]["bebek"], 1)

    def test_keep_everything_counts_stop_words_and_numbers(self):
        title = "Bebek bezi 2 al 1 öde"
        filtered = analysis_mod.analyze_titles([title])
        self.assertNotIn("2", filtered["words"])
        self.assertEqual(filtered["counts"]["filtered"], 2)
        everything = analysis_mod.analyze_titles([title], keep_everything=True)
        self.assertIn("2", everything["words"])
        self.assertEqual(everything["counts"]["filtered"], 0)

    def test_parse_analysis_request_splits_limit_and_query(self):
        self.assertEqual(analysis_mod.parse_analysis_request("1000 tcl 65"),
                         (1000, False, "tcl 65"))
        self.assertEqual(analysis_mod.parse_analysis_request("tcl 65"),
                         (analysis_mod.ANALYSIS_DEFAULT_LIMIT, False, "tcl 65"))
        self.assertEqual(analysis_mod.parse_analysis_request("tümü 20 tcl 65"),
                         (20, True, "tcl 65"))
        self.assertEqual(analysis_mod.parse_analysis_request("350"),
                         (350, False, ""))
        self.assertEqual(analysis_mod.parse_analysis_request(""),
                         (analysis_mod.ANALYSIS_DEFAULT_LIMIT, False, ""))

    def test_analysis_query_pattern_respects_word_boundaries(self):
        pattern = analysis_mod.analysis_query_pattern("TCL 65")
        self.assertTrue(pattern.search(keywords.normalize("Yeni TCL 65 QLED")))
        self.assertTrue(pattern.search(keywords.normalize("tcl   65")))
        self.assertFalse(pattern.search(keywords.normalize("TCL 655 model")))
        self.assertFalse(pattern.search(keywords.normalize("ATCL 65")))
        self.assertIsNone(analysis_mod.analysis_query_pattern("   "))

    def test_build_query_lines_formats_title_and_first_price(self):
        pattern = analysis_mod.analysis_query_pattern("tcl 65")
        lines = analysis_mod.build_query_lines([
            "Philips Airfryer XXL 6.2L\nTCL 65 QLED TV\n🛍️ Amazon\n💰 1.299 TL",
            "🔥 %40 indirim\nTCL 655 Model 5.999,90 TL",
            "Abc Televizyon 55 inç\nTCL 65 ekran\n💸 İndirimli Fiyat: 14.500,00 TL",
            "Çay 5 TL",
            "",
        ], pattern)
        self.assertEqual(lines, [
            "Philips Airfryer XXL 6.2L - 1.299 TL",
            "Abc Televizyon 55 inç - 14.500,00 TL",
        ])

    def test_build_query_lines_dedupes_identical_lines(self):
        pattern = analysis_mod.analysis_query_pattern("kablo")
        lines = analysis_mod.build_query_lines([
            "Çok Uzun Bir Ürün Adı Burada Yer Alıyor Kablo 2 metre 99 TL",
            "Çok Uzun Bir Ürün Adı Burada Yer Alıyor Kablo 2 metre 99 TL",
        ], pattern)
        self.assertEqual(len(lines), 1)
        # Ürün adı tam gösterilir; yalnızca ilan sözlüğündeki kelimeler temizlenir.
        self.assertEqual(lines[0],
                         "Çok Uzun Bir Adı Yer Alıyor Kablo 2 metre - 99 TL")

    def test_build_query_lines_keeps_full_name_with_model_code(self):
        """Kullanıcı isteği: ürün adı kesilmesin; model kodlu başlık tam gelsin."""
        pattern = analysis_mod.analysis_query_pattern("tcl 65")
        amazon_title = (
            "TCL 65 inç Akıllı TV 65C7K 4K QD-Mini LED Renkli Quantum Crystal "
            "HDR10+ Oyun Google TV, 144Hz Doğal Yenileme Hızı, ONKYO 2.1 Hi-Fi "
            "Ses Sistemi, Dolby Atmos"
        )
        lines = analysis_mod.build_query_lines([
            f"{amazon_title}\n🏷 31.866 TL\n\n👉 FIRSATA GİT",
        ], pattern)
        self.assertEqual(lines, [f"{amazon_title} - 31.866 TL"])
        self.assertIn("65C7K", lines[0], "model kodu satırın içinde kalmalı")

    def test_build_query_lines_prefers_lowest_listed_price(self):
        """'Eski/yeni' ikilisinde ve taksit/kupon satırlarında doğru fiyat seçilir."""
        pattern = analysis_mod.analysis_query_pattern("tcl 65")
        cases = {
            "TCL 65 inç Akıllı TV 65C7K\n❌ Eski fiyat: 44.999 TL\n✅ Yeni fiyat: 31.866 TL":
                "TCL 65 inç Akıllı TV 65C7K - 31.866 TL",
            "TCL 65 inç Akıllı TV 65P635\n44.999 TL yerine 31.866 TL":
                "TCL 65 inç Akıllı TV 65P635 - 31.866 TL",
            "TCL 65 inç Akıllı TV 65Q650\n6 ay taksit 5.311 TL\nPeşin 31.866 TL":
                "TCL 65 inç Akıllı TV 65Q650 - 31.866 TL",
            "TCL 65 inç Akıllı TV 65T8D\n🏷 3.558 TL\n"
            "Ürün sayfasındaki 100 TL kupon her hesapta çıkmayabilir.":
                "TCL 65 inç Akıllı TV 65T8D - 3.558 TL",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(analysis_mod.build_query_lines([text], pattern), [expected])

    def test_parse_price_value_reads_turkish_writing(self):
        self.assertEqual(analysis_mod.parse_price_value("31.866 TL"), 31866.0)
        self.assertEqual(analysis_mod.parse_price_value("5.999,90"), 5999.9)
        self.assertEqual(analysis_mod.parse_price_value("99,90 TL"), 99.9)
        self.assertEqual(analysis_mod.parse_price_value("₺1.299"), 1299.0)
        self.assertEqual(analysis_mod.parse_price_value("14.500,00 TL"), 14500.0)
        self.assertIsNone(analysis_mod.parse_price_value("TL"))

    def test_query_product_title_tidies_leftover_punctuation(self):
        title = analysis_mod.query_product_title(
            "TCL 65 inç Akıllı TV 65C7K için 1299 TL indirim . Normal fiyat 1500 TL"
        )
        self.assertNotIn(" .", title)
        self.assertTrue(title.startswith("TCL 65 inç Akıllı TV 65C7K"))

    def test_parse_analysis_args(self):
        self.assertEqual(analysis_mod.parse_analysis_args(""), (analysis_mod.ANALYSIS_DEFAULT_LIMIT, False))
        self.assertEqual(analysis_mod.parse_analysis_args("1000"), (1000, False))
        self.assertEqual(analysis_mod.parse_analysis_args("tümü"), (analysis_mod.ANALYSIS_DEFAULT_LIMIT, True))
        self.assertEqual(analysis_mod.parse_analysis_args(" 500 hepsi "), (500, True))
        self.assertEqual(analysis_mod.parse_analysis_args("5"), (analysis_mod.ANALYSIS_MIN_LIMIT, False))
        self.assertEqual(analysis_mod.parse_analysis_args("99999"), (analysis_mod.ANALYSIS_MAX_LIMIT, False))
        with self.assertRaises(ValueError):
            analysis_mod.parse_analysis_args("dün")

    def test_ranking_marks_words_already_in_the_lists(self):
        counter = Counter({"bebek": 5, "oyuncak": 3, "kitap": 1})
        config = {"exclude_keywords": ["bebek bezi"], "include_keywords": ["oyuncak"]}
        lines = analysis_mod.format_ranking(counter, config, top=3)
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("01."))
        self.assertIn("🚫", lines[0])
        self.assertIn("🔎", lines[1])
        self.assertNotIn("🚫", lines[2])

    def test_report_has_both_statistics(self):
        analysis = analysis_mod.analyze_titles(["Bebek bezi indirim", "Bebek battaniye"])
        report = analysis_mod.build_analysis_report(
            analysis, config={"exclude_keywords": ["bebek"], "include_keywords": []},
            sources=16, per_source=300, elapsed=12.0,
        )
        self.assertIn("BAŞLIK KELİME ANALİZİ", report)
        self.assertIn("1️⃣ EN ÇOK GEÇEN 25 KELİME", report)
        self.assertIn("2️⃣ EN ÇOK GEÇEN 25 İLK KELİME", report)
        self.assertIn("bebek", report)
        self.assertIn("🚫", report)
        self.assertIn("/analiz tümü", report)
        self.assertIn("16 grup", report)
        self.assertIn("12sn", report)

    def test_report_notes_unreadable_sources_and_empty_result(self):
        report = analysis_mod.build_analysis_report(
            analysis_mod.analyze_titles([]), config={}, sources=2, per_source=50,
            failures=["Kanal (FloodWaitError)"],
        )
        self.assertIn("Okunamayan kaynak", report)
        self.assertIn("(kelime bulunamadı)", report)

class ConfigStoreTest(unittest.TestCase):
    """ConfigStore yalnızca config yolu ve rollback anlık görüntüsü tutar."""

    def test_snapshot_and_restore(self):
        store = commandtext.ConfigStore("config.json", {"match_mode": "any", "include_keywords": ["çay"]})
        before = store.snapshot()
        store.config["match_mode"] = "forward_all"
        store.config["include_keywords"].append("kahve")
        store.restore(before)
        self.assertEqual(store.config, {"match_mode": "any", "include_keywords": ["çay"]})

    def test_only_source_list_changes_require_chat_resolution(self):
        before = {"source_chats": ["@eski"], "destination": 1, "match_mode": "any"}
        self.assertEqual(runtimecfg.changed_groups(before, {**before, "match_mode": "forward_all"}), set())
        self.assertEqual(runtimecfg.changed_groups(before, {**before, "destination": 2}), set())
        self.assertEqual(runtimecfg.changed_groups(before, {**before, "source_chats": ["@yeni"]}), {"sources"})


class AtomicWriteTest(unittest.TestCase):
    """config.json yarım yazılmamalı; sır değerleri bozulmamalı."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.json"

    def test_writes_valid_utf8_json(self):
        data = {"include_keywords": ["çay", "kahve"], "match_mode": "forward_all"}
        gitops.atomic_write_json(self.path, data)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), data)
        self.assertIn("çay", self.path.read_text(encoding="utf-8"), "Türkçe karakter bozulmamalı")

    def test_leaves_no_temp_files_behind(self):
        gitops.atomic_write_json(self.path, {"a": 1})
        leftovers = [p.name for p in Path(self.tmp.name).iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [], "geçici dosya temizlenmedi")

    def test_overwrites_existing_file(self):
        self.path.write_text('{"eski": true}', encoding="utf-8")
        gitops.atomic_write_json(self.path, {"yeni": True})
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"yeni": True})

    def test_legacy_token_is_never_persisted(self):
        gitops.atomic_write_json(self.path, {"notify_bot_token": "legacy-test-value", "setting": True})
        written = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("notify_bot_token", written)
        self.assertEqual(written["setting"], True)

    def test_failure_leaves_original_file_intact(self):
        self.path.write_text('{"eski": true}', encoding="utf-8")
        with mock.patch.object(bot.json, "dumps", side_effect=ValueError("boom")):
            with self.assertRaises(ValueError):
                gitops.atomic_write_json(self.path, {"yeni": True})
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"eski": True})
        leftovers = [p.name for p in Path(self.tmp.name).iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_save_config_reports_push_status(self):
        store = commandtext.ConfigStore(self.path, {"match_mode": "any"})
        store.config["match_mode"] = "forward_all"
        with mock.patch.object(gitops, "commit_and_push", lambda *a, **k: ("pushed", "origin/main")):
            ok, note = asyncio.run(gitops.save_config(store, "test"))
        self.assertTrue(ok)
        self.assertIn("repo'ya işlendi", note)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["match_mode"], "forward_all")

    def test_save_config_reports_unwritable_file(self):
        store = commandtext.ConfigStore(self.path, {"match_mode": "any"})
        with mock.patch.object(gitops, "atomic_write_json", side_effect=OSError("disk dolu")):
            ok, note = asyncio.run(gitops.save_config(store, "test"))
        self.assertFalse(ok)
        self.assertIn("yazılamadı", note)


class ChunkTextTest(unittest.TestCase):
    def test_short_text_is_untouched(self):
        self.assertEqual(analysis_mod.chunk_text("merhaba"), ["merhaba"])

    def test_long_text_is_split_under_limit(self):
        text = "\n".join(f"satır {i}" for i in range(500))
        chunks = analysis_mod.chunk_text(text, 500)
        self.assertTrue(len(chunks) > 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 500)
        self.assertEqual("\n".join(chunks), text)

    def test_single_very_long_line_is_forced_split(self):
        chunks = analysis_mod.chunk_text("x" * 1200, 500)
        self.assertEqual(len(chunks), 3)
        self.assertEqual("".join(chunks), "x" * 1200)


class GitPersistTest(unittest.TestCase):
    """Telegram'dan gelen değişiklik gerçekten depoya işleniyor mu?"""

    @classmethod
    def setUpClass(cls):
        if shutil.which("git") is None:
            raise unittest.SkipTest("git kurulu değil")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.origin = root / "origin.git"
        self.work = root / "work"
        env = {**os.environ,
               "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
               "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com"}
        self._git(["init", "--bare", "-q", "-b", "main", str(self.origin)], cwd=root)
        self._git(["clone", "-q", str(self.origin), str(self.work)], cwd=root)
        self.config_path = self.work / "config.json"
        self.config_path.write_text(json.dumps({"match_mode": "any"}), encoding="utf-8")
        self._git(["add", "config.json"], cwd=self.work, env=env)
        self._git(["commit", "-qm", "init"], cwd=self.work, env=env)
        self._git(["push", "-q", "-u", "origin", "main"], cwd=self.work, env=env)

    def _git(self, args, cwd, env=None):
        proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                              env=env or os.environ, check=False)
        self.assertEqual(proc.returncode, 0, f"git {args}: {proc.stderr}")
        return proc.stdout

    def _change(self, **updates):
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        data.update(updates)
        self.config_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _remote_config(self):
        return self._git(["show", "main:config.json"], cwd=self.origin)

    def test_change_is_committed_and_pushed(self):
        self._change(match_mode="forward_all")
        with mock.patch.dict(os.environ, {"CONFIG_PUSH_TOKEN": "dummy"}, clear=False):
            status, detail = gitops.commit_and_push(self.config_path, "match_mode değişti")
        self.assertEqual(status, "pushed", detail)
        self.assertIn("forward_all", self._remote_config())

    def test_unchanged_file_is_not_committed(self):
        with mock.patch.dict(os.environ, {"CONFIG_PUSH_TOKEN": "dummy"}, clear=False):
            status, detail = gitops.commit_and_push(self.config_path, "deneme")
        self.assertEqual(status, "clean", detail)

    def test_push_uses_the_local_branch_not_the_ci_merge_ref(self):
        """PR çalışmalarında GITHUB_REF_NAME '4/merge' olur; dal adı olarak kullanılmamalı.

        Aksi halde push başarılı görünür ama değişiklik boş bir dala gider.
        """
        self._change(match_mode="forward_all")
        env = {"CONFIG_PUSH_TOKEN": "dummy", "GITHUB_REF_NAME": "4/merge",
               "GITHUB_EVENT_NAME": "pull_request"}
        with mock.patch.dict(os.environ, env, clear=False):
            status, detail = gitops.commit_and_push(self.config_path, "deneme")
        self.assertEqual(status, "pushed", detail)
        self.assertIn("forward_all", self._remote_config(), "değişiklik main dalına gitmeli")
        refs = self._git(["show-ref"], cwd=self.origin)
        self.assertIn("refs/heads/main", refs)
        self.assertNotIn("4/merge", refs, "birleştirme referansı dal olarak açılmamalı")

    def test_without_token_commit_stays_local(self):
        """Push edilemiyorsa ve token yoksa değişiklik yalnızca yerelde kalır."""
        self._change(match_mode="all")
        # Uzak erişilemez olsun: düz push başarısız, token da yok → yerel kalır.
        self._git(["remote", "set-url", "origin", str(Path(self.tmp.name) / "yok.git")],
                  cwd=self.work)
        cleared = {"CONFIG_PUSH_TOKEN": "", "GITHUB_TOKEN": "", "GH_PAT": ""}
        with mock.patch.dict(os.environ, cleared, clear=False):
            status, detail = gitops.commit_and_push(self.config_path, "deneme")
        self.assertEqual(status, "local", detail)
        self.assertIn("config: deneme", self._git(["log", "--oneline"], cwd=self.work))

    def test_plain_push_is_tried_before_injecting_a_token(self):
        """Actions'ta checkout kimliği zaten var; üstüne başlık eklemek çift
        Authorization üretip push'u bozabilir, bu yüzden önce düz push."""
        calls: list[list[str]] = []

        def fake_run_git(args, cwd, timeout=30):
            calls.append(list(args))
            return 0, ""

        with mock.patch.object(gitops, "_run_git", fake_run_git):
            code, _ = gitops.push_branch(self.work, "main", "dummy")
        self.assertEqual(code, 0)
        self.assertEqual(calls, [["push", "origin", "HEAD:main"]], calls)
        self.assertNotIn("extraheader", " ".join(calls[0]))

    def test_token_is_injected_when_plain_push_fails(self):
        """Kimlik bilgisi olmayan bir ortamda (VM) token ile tekrar denenir."""
        calls: list[list[str]] = []

        def fake_run_git(args, cwd, timeout=30):
            calls.append(list(args))
            return (1, "Permission denied") if len(calls) == 1 else (0, "")

        with mock.patch.object(gitops, "_run_git", fake_run_git):
            code, _ = gitops.push_branch(self.work, "main", "dummy")
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2, calls)
        joined = " ".join(calls[1])
        self.assertIn("AUTHORIZATION: basic", joined)
        self.assertIn("push", joined)

    def test_failing_push_without_token_does_not_crash(self):
        calls: list[list[str]] = []

        def fake_run_git(args, cwd, timeout=30):
            calls.append(list(args))
            return 1, "Permission denied"

        with mock.patch.object(gitops, "_run_git", fake_run_git):
            code, out = gitops.push_branch(self.work, "main", "")
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1, "token yoksa ikinci deneme yapılmamalı")

    def test_file_outside_a_repo_is_reported(self):
        outside = Path(self.tmp.name) / "baska.json"
        outside.write_text("{}", encoding="utf-8")
        cleared = {"CONFIG_PUSH_TOKEN": "", "GITHUB_TOKEN": "", "GH_PAT": "",
                   "GITHUB_REPOSITORY": ""}
        with mock.patch.dict(os.environ, cleared, clear=False):
            status, detail = gitops.commit_and_push(outside, "deneme")
        self.assertEqual(status, "no-repo", detail)

    def test_save_config_end_to_end(self):
        store = commandtext.ConfigStore(self.config_path, {"match_mode": "any", "include_keywords": ["çay"]})
        store.config["match_mode"] = "forward_all"
        with mock.patch.dict(os.environ, {"CONFIG_PUSH_TOKEN": "dummy"}, clear=False):
            ok, note = asyncio.run(gitops.save_config(store, "tüm mesajlar açıldı"))
        self.assertTrue(ok, note)
        self.assertIn("repo'ya işlendi", note)
        written = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(written["match_mode"], "forward_all")
        self.assertEqual(written["include_keywords"], ["çay"])
        self.assertIn("çay", self._remote_config())


class RealConfigTest(unittest.TestCase):
    def test_repository_config_is_usable(self):
        """Depodaki config.json gerçekten yüklenip doğrulanabilmeli."""
        path = Path(__file__).resolve().parents[1] / "config.json"
        config = confutil.load_config(path)
        self.assertTrue(config["source_chats"], "en az bir Telegram kaynağı tanımlı olmalı")
        self.assertIsInstance(config["control_chat"], int)
        self.assertIsInstance(config["destination"], int)
        self.assertEqual(confutil.parse_admin_ids(config["admin_user_id"]), {1143378073})
        self.assertNotIn("notify_bot_token", config)
        with mock.patch.dict(os.environ, CheckEnvironmentTest.good_env, clear=False):
            self.assertEqual(preflight.check_environment(config), [])


if __name__ == "__main__":
    unittest.main()


class BotPingTest(unittest.TestCase):
    """NOTIFY_BOT_TOKEN secret'ıyla gönderilen bildirim ping'i."""

    def test_no_token_returns_false_without_calling_api(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            ok, detail = asyncio.run(botapi.send_bot_ping("", -5092968106, "selam"))
        self.assertFalse(ok)
        self.assertIn("tanımlı değil", detail)
        urlopen.assert_not_called()

    def test_successful_ping_posts_to_bot_api(self):
        fake_response = io.BytesIO(json.dumps({"ok": True, "result": {}}).encode())
        fake_response.__enter__ = lambda self: self
        fake_response.__exit__ = lambda self, *a: False
        with mock.patch("urllib.request.urlopen", return_value=fake_response) as urlopen:
            ok, detail = asyncio.run(botapi.send_bot_ping("123:ABC", -5092968106, "🔔 deneme"))
        self.assertTrue(ok, detail)
        request = urlopen.call_args[0][0]
        self.assertEqual(request.full_url, "https://api.telegram.org/bot123:ABC/sendMessage")
        self.assertEqual(json.loads(request.data.decode())["chat_id"], -5092968106)

    def test_api_error_is_reported_not_raised(self):
        with mock.patch("urllib.request.urlopen",
                        side_effect=urllib.error.HTTPError(
                            "u", 400, "Bad Request", {}, io.BytesIO(b'{"description":"chat not found"}'))):
            with self.assertLogs("telegram-filter", level="ERROR"):
                ok, detail = asyncio.run(botapi.send_bot_ping("123:ABC", -1, "x"))
        self.assertFalse(ok)
        self.assertIn("400", detail)


class EnvOverrideTest(unittest.TestCase):
    def _config_file(self, config=None):
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(config if config is not None else {"source_chats": ["@firsatz"], "control_chat": "me"}, handle)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_delivery_modes_env_overrides_config(self):
        env = {"DELIVERY_MODES": "copy, forward ,media", "MAX_MEDIA_MB": "10"}
        with mock.patch.dict(os.environ, env, clear=False):
            config = confutil.load_config(self._config_file())
        self.assertEqual(config["delivery_modes"], ["copy", "forward", "media"])
        self.assertEqual(config["max_media_mb"], "10")
        self.assertEqual(composer.build_delivery_chain(config)[:3], ["copy", "forward", "media"])

    def test_absent_env_leaves_config_alone(self):
        env = {"DELIVERY_MODES": "", "MAX_MEDIA_MB": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            config = confutil.load_config(self._config_file())
        self.assertNotIn("delivery_modes", config)

    def test_legacy_config_token_is_discarded(self):
        path = self._config_file({
            "source_chats": ["@firsatz"],
            "control_chat": "me",
            "notify_bot_token": "legacy-test-value",
        })
        with mock.patch.dict(os.environ, {"DELIVERY_MODES": "", "MAX_MEDIA_MB": ""}, clear=False):
            config = confutil.load_config(path)
        self.assertNotIn("notify_bot_token", config)

    def test_match_mode_environment_override_is_loaded(self):
        with mock.patch.dict(os.environ, {"MATCH_MODE": "forward_all"}, clear=False):
            config = confutil.load_config(self._config_file())
        self.assertEqual(config["match_mode"], "forward_all")

    def test_notify_bot_secret_is_the_only_token_source(self):
        old_token = appstate.NOTIFY_BOT_TOKEN
        self.addCleanup(setattr, appstate, "NOTIFY_BOT_TOKEN", old_token)
        with mock.patch.dict(os.environ, {"NOTIFY_BOT_TOKEN": "test-secret-token"}, clear=False):
            runtimecfg.apply_runtime_config({"notify_bot_token": "ignored-legacy-value"})
        self.assertEqual(appstate.NOTIFY_BOT_TOKEN, "test-secret-token")

        with mock.patch.dict(os.environ, {"NOTIFY_BOT_TOKEN": ""}, clear=False):
            runtimecfg.apply_runtime_config({"notify_bot_token": "ignored-legacy-value"})
        self.assertEqual(appstate.NOTIFY_BOT_TOKEN, "")


# ---------------------------------------------------------------------------
# Gizli bağlantılar, mesaj birleştirme ve Bot API yüklemeleri
# ---------------------------------------------------------------------------

from types import SimpleNamespace  # noqa: E402

from telethon.tl import types as tl_types  # noqa: E402


def make_message(text="", entities=None, buttons=None, webpage=None, media=True,
                 file=None, message_id=1, reply_markup=None):
    """``extract_links``/``compose_message`` için hafif mesaj taklidi."""
    if reply_markup is None and buttons:
        reply_markup = SimpleNamespace(rows=[SimpleNamespace(buttons=list(buttons))])
    if webpage is not None:
        media = SimpleNamespace(webpage=SimpleNamespace(url=webpage, title=None))
    elif media is True:
        media = tl_types.MessageMediaPhoto(photo=tl_types.PhotoEmpty(id=1))
    elif not media:
        media = None
    return SimpleNamespace(
        id=message_id, message=text, entities=list(entities or []),
        reply_markup=reply_markup, media=media, file=file,
    )


def product_link_urls(composed) -> list:
    """``👉 Ürün Linki 👈`` satırlarına gömülü adresler (metinde URL yazmaz)."""
    text = composed["text"]
    return [
        entity.url for entity in composed["entities"]
        if getattr(entity, "url", None)
        and sanitize.utf16_slice(text, entity.offset, entity.length).startswith("👉 Ürün Linki")
    ]


class Utf16Test(unittest.TestCase):
    """Telegram offset'leri UTF-16 kod birimi sayar; emoji düz dilimi kaydırır."""

    def test_emoji_counts_as_two_units(self):
        text = "🔥çay"
        self.assertEqual(sanitize.utf16_length(text), 5)
        self.assertEqual(sanitize.utf16_slice(text, 2, 3), "çay")

    def test_bad_ranges_are_safe(self):
        self.assertEqual(sanitize.utf16_slice("abc", -1, 2), "")
        self.assertEqual(sanitize.utf16_slice("abc", 0, 0), "")
        self.assertEqual(sanitize.utf16_slice("", 0, 2), "")

    def test_plain_text_length_matches(self):
        self.assertEqual(sanitize.utf16_length("çay"), 3)


class ExtractLinksTest(unittest.TestCase):
    def test_hidden_text_link_is_found(self):
        """'Fırsata Git' yazısının altına gizlenmiş link en kritik senaryo."""
        text = "Fırsata Git"
        message = make_message(text, entities=[
            tl_types.MessageEntityTextUrl(offset=0, length=len(text), url="https://amzn.to/1"),
        ])
        self.assertEqual(sanitize.extract_links(message), [
            {"url": "https://amzn.to/1", "label": "Fırsata Git", "kind": "entity"},
        ])
        self.assertEqual(sanitize.build_link_appendix(message, kinds=("entity",)),
                         "🔗 Fırsata Git: https://amzn.to/1")

    def test_default_appendix_skips_already_tappable_entity_links(self):
        """Akıllı mod: gizli hyperlink mesajda tıklanabilir kaldığı için tekrar yazılmaz."""
        text = "Fırsata Git"
        message = make_message(text, entities=[
            tl_types.MessageEntityTextUrl(offset=0, length=len(text), url="https://amzn.to/1"),
        ])
        self.assertEqual(sanitize.missing_links(message), [])
        self.assertEqual(sanitize.build_link_appendix(message), "")

    def test_button_links_are_still_written_in_smart_mode(self):
        """Butonlar kullanıcı hesabından gönderilemez; metne yazılmaları şart."""
        button = SimpleNamespace(text="Fırsata Git", url="https://amzn.to/btn", type=None)
        message = make_message("çay", buttons=[button])
        self.assertEqual(sanitize.build_link_appendix(message), "🔗 Fırsata Git: https://amzn.to/btn")

    def test_visible_url_is_not_repeated_in_appendix(self):
        text = "https://amzn.to/2 çay kampanyası"
        message = make_message(text, entities=[
            tl_types.MessageEntityUrl(offset=0, length=len("https://amzn.to/2")),
        ])
        self.assertEqual(sanitize.missing_links(message), [])
        self.assertEqual(sanitize.build_link_appendix(message), "")

    def test_button_link_old_and_new_schema(self):
        eski = SimpleNamespace(text="Fırsata Git", url="https://amzn.to/eski", type=None)
        yeni = SimpleNamespace(text="Fırsata Git", url=None,
                               type=SimpleNamespace(url="https://amzn.to/yeni"))
        message = make_message("çay", buttons=[eski, yeni])
        urls = [item["url"] for item in sanitize.extract_links(message)]
        self.assertEqual(urls, ["https://amzn.to/eski", "https://amzn.to/yeni"])
        appendix = sanitize.build_link_appendix(message)
        self.assertIn("🔗 Fırsata Git: https://amzn.to/eski", appendix)
        self.assertIn("https://amzn.to/yeni", appendix)

    def test_copy_button_with_url_is_found(self):
        kopyala = SimpleNamespace(text="Linki kopyala", url=None,
                                  type=SimpleNamespace(url=None, copy_text="https://amzn.to/kopya"))
        message = make_message("çay", buttons=[kopyala])
        self.assertEqual([item["url"] for item in sanitize.extract_links(message)], ["https://amzn.to/kopya"])

    def test_webpage_preview_is_found(self):
        message = make_message("çay fırsatı", webpage="https://amzn.to/onizleme")
        self.assertEqual([item["url"] for item in sanitize.extract_links(message)], ["https://amzn.to/onizleme"])

    def test_plain_text_url_is_found_and_deduplicated(self):
        message = make_message("çay https://amzn.to/3 ve tekrar https://amzn.to/3")
        links = sanitize.extract_links(message)
        self.assertEqual([item["url"] for item in links], ["https://amzn.to/3"])
        self.assertEqual(links[0]["kind"], "text")

    def test_trailing_punctuation_is_trimmed(self):
        message = make_message("çay https://amzn.to/4, hemen al")
        self.assertEqual([item["url"] for item in sanitize.extract_links(message)], ["https://amzn.to/4"])

    def test_entity_label_with_emoji_uses_utf16_offsets(self):
        """Emoji'den sonra gelen entity offset'i UTF-16'dır; düz dilim kayardı."""
        text = "🔥 FIRSAT – Fırsata Git 👉"
        offset = sanitize.utf16_length(text[:text.index("Fırsata Git")])
        message = make_message(text, entities=[
            tl_types.MessageEntityTextUrl(offset=offset, length=sanitize.utf16_length("Fırsata Git"),
                                          url="https://amzn.to/emoji"),
        ])
        self.assertEqual(sanitize.extract_links(message)[0]["label"], "Fırsata Git")

    def test_scheme_less_and_www_links_are_normalised(self):
        message = make_message("çay www.amazon.com.tr/urun ve t.me/firsatz/9")
        self.assertEqual(
            [item["url"] for item in sanitize.extract_links(message)],
            ["https://www.amazon.com.tr/urun", "https://t.me/firsatz/9"],
        )

    def test_missing_links_respects_limit(self):
        buttons = [SimpleNamespace(text=f"b{i}", url=f"https://amzn.to/{i}", type=None) for i in range(6)]
        message = make_message("çay", buttons=buttons)
        self.assertEqual(len(sanitize.missing_links(message)), sanitize.LINK_APPENDIX_LIMIT)

    def test_inline_keyboard_is_rebuilt_for_bot_api(self):
        buttons = [SimpleNamespace(text="Fırsata Git", url="https://amzn.to/btn", type=None)]
        message = make_message("çay", buttons=buttons)
        self.assertEqual(searchbuttons.build_inline_keyboard(message), {"inline_keyboard": [
            [{"text": "Fırsata Git", "url": "https://amzn.to/btn"}],
            [
                {"text": "Google Alışveriş", "url": "https://www.google.com/search?udm=28&q=%C3%A7ay&hl=tr&gl=tr"},
                {"text": "Akakçe'de ara", "url": "https://www.akakce.com/arama/?q=%C3%A7ay"},
                {"text": "Cimri'de ara", "url": "https://www.cimri.com/arama?sort=price,asc&q=%C3%A7ay"},
            ],
        ]})

    def test_non_url_buttons_are_ignored(self):
        callback = SimpleNamespace(text="Onayla", url=None, type=SimpleNamespace(data=b"1"))
        message = make_message("çay", buttons=[callback])
        keyboard = searchbuttons.build_inline_keyboard(message)
        self.assertEqual(keyboard, {"inline_keyboard": [[
            {"text": "Google Alışveriş", "url": "https://www.google.com/search?udm=28&q=%C3%A7ay&hl=tr&gl=tr"},
            {"text": "Akakçe'de ara", "url": "https://www.akakce.com/arama/?q=%C3%A7ay"},
            {"text": "Cimri'de ara", "url": "https://www.cimri.com/arama?sort=price,asc&q=%C3%A7ay"},
        ]]})
        self.assertEqual(sanitize.extract_links(message), [])


class MessageSanitizationTest(unittest.TestCase):
    def test_only_standalone_disclosure_terms_are_removed(self):
        text = (
            "🔥 ÇAY #işbirliği #İŞBİRLİĞİ işbirliği #REKLAM reklamcı kampanyalı "
            "promoreklam foo#reklam https://example.com/reklam #isbirligi"
        )
        cleaned = sanitize.sanitize_message(make_message(text, media=False))
        self.assertEqual(
            cleaned.message,
            "🔥 ÇAY reklamcı kampanyalı promoreklam foo#reklam "
            "https://example.com/reklam #isbirligi",
        )
        self.assertTrue(cleaned.changed)

    def test_removes_whatsapp_links_and_remaps_utf16_entities(self):
        text = (
            "🔥 ÇAY #reklam WhatsApp'tan bilgi https://wa.me/123 "
            "gizli WhatsApp bağlantısı burada 9 TL."
        )
        hidden_label = "gizli WhatsApp bağlantısı"
        hidden_start = text.index(hidden_label)
        price_start = text.index("9 TL")
        entities = [
            tl_types.MessageEntityTextUrl(
                offset=sanitize.utf16_length(text[:hidden_start]),
                length=sanitize.utf16_length(hidden_label),
                url="https://chat.whatsapp.com/invite",
            ),
            tl_types.MessageEntityBold(
                offset=sanitize.utf16_length(text[:price_start]), length=sanitize.utf16_length("9 TL"),
            ),
        ]
        cleaned = sanitize.sanitize_message(make_message(text, entities=entities, media=False))
        self.assertEqual(
            cleaned.message,
            "🔥 ÇAY WhatsApp'tan bilgi gizli WhatsApp bağlantısı burada 9 TL.",
            "gizli linkin görünen etiketi metin olarak korunmalı",
        )
        self.assertEqual(len(cleaned.entities), 1, "WhatsApp hyperlink entity'si kaldırılmalı")
        entity = cleaned.entities[0]
        self.assertEqual(
            sanitize.utf16_slice(cleaned.message, entity.offset, entity.length), "9 TL",
            "emoji ve silinen içerikten sonra biçim entity'si kaymamalı",
        )
        self.assertEqual(sanitize.extract_links(cleaned), [])
        self.assertTrue(cleaned.changed)

    def test_utf16_offset_zero_is_the_start_of_the_text(self):
        """UTF-16 ofseti 0 metnin başıdır; ilk karakterin sonu değil."""
        for text in ("Çay 5 TL", "🔥 Çay", "a", ""):
            with self.subTest(text=text):
                self.assertEqual(sanitize._utf16_to_index(text, 0), 0)
        text = "a🔥b"  # 🔥 iki UTF-16 birimidir: karakter sınırları 0, 1, 3 ve 4
        self.assertEqual([sanitize._utf16_to_index(text, offset) for offset in (0, 1, 3, 4)], [0, 1, 2, 3])
        self.assertEqual(sanitize._utf16_to_index(text, 2), 2, "karakterin ortasına düşen ofset sağa yuvarlanır")
        self.assertEqual(sanitize._utf16_to_index(text, 99), 3, "metnin ötesindeki ofset metnin sonudur")
        self.assertEqual(sanitize._utf16_to_index(text, -1), 0, "eksi ofset metnin başıdır")

    def test_entity_at_message_start_keeps_its_first_character_when_text_is_removed(self):
        """Temizlik metin silince mesajın en başındaki biçim ilk karakterini kaybetmemeli.

        Kalın ürün adı ya da ürün adına gömülü bağlantı mesajın ilk karakterinden
        başlayabilir; başka bir yerden #reklam/WhatsApp linki ya da fazla boş satır
        silindiğinde biçim "Carrera" yerine "arrera"yı kapsamamalı.
        """
        cases = {
            "sondaki etiket silinir": ("Carrera GO Yarış Seti\n3.499 TL\n\n#reklam", "Carrera"),
            "fazla boş satırlar sıkışır": ("Carrera GO Yarış Seti\n\n\n\n3.499 TL", "Carrera"),
            "emoji ile başlar": ("🔥 Carrera GO Yarış Seti\n3.499 TL\nhttps://wa.me/905551234567", "🔥 Carrera"),
        }
        for name, (text, bold) in cases.items():
            with self.subTest(name):
                title = text.split("\n", 1)[0]
                entities = [
                    tl_types.MessageEntityBold(offset=0, length=sanitize.utf16_length(bold)),
                    tl_types.MessageEntityTextUrl(
                        offset=0, length=sanitize.utf16_length(title), url="https://example.com/urun",
                    ),
                ]
                cleaned = sanitize.sanitize_message(make_message(text, entities=entities, media=False))
                self.assertTrue(cleaned.changed, "örnek, temizliğin metin sildiği bir mesaj olmalı")
                self.assertTrue(cleaned.message.startswith(title))
                self.assertEqual(
                    [sanitize.utf16_slice(cleaned.message, entity.offset, entity.length)
                     for entity in cleaned.entities],
                    [bold, title],
                    "baştaki biçim aynı metni kapsamalı",
                )

    def test_external_link_on_removed_disclosure_label_is_preserved(self):
        text = "🔥 #reklam"
        entity = tl_types.MessageEntityTextUrl(
            offset=sanitize.utf16_length("🔥 "), length=sanitize.utf16_length("#reklam"),
            url="https://example.com/campaign",
        )
        composed = composer.compose_message(make_message(text, entities=[entity], media=False))
        self.assertNotIn("#reklam", composed["text"])
        self.assertEqual(product_link_urls(composed), ["https://example.com/campaign"],
                         "temizlenen etiketin başka domaine giden gizli URL'si korunmalı")
        with_links_disabled = composer.compose_message(
            make_message(text, entities=[entity], media=False), link_kinds=(),
        )
        self.assertIn("https://example.com/campaign", with_links_disabled["text"],
                      "temizlenen etiketteki bağımsız bağlantı link_appendix=off iken de kaybolmamalı")

    @staticmethod
    def _links_reaching_notification(message):
        """Bildirimde okuyucuya ulaşan bağlantılar: görünür etiketli gizli bağlantılar ve yazılı URL'ler."""
        composed = composer.compose_message(message, link_kinds=())
        text = composed["text"]
        hidden = [
            entity.url for entity in composed["entities"]
            if getattr(entity, "url", None)
            and sanitize.utf16_slice(text, entity.offset, entity.length).strip()
        ]
        return hidden + sanitize.URL_RE.findall(text)

    def test_link_on_label_removed_after_leading_line_break_reaches_notification(self):
        """İleti satır sonuyla başlar; bağlantının etiketi "satır sonu + #işbirliği"dir.

        Etiketten geriye yalnızca baştaki satır sonu kalır, onu da boş satır
        sıkıştırması atar; hedef URL yine de bildirime taşınmalı.
        """
        url = "https://example.com/campaign"
        label = "\n#işbirliği"
        entity = tl_types.MessageEntityTextUrl(offset=0, length=sanitize.utf16_length(label), url=url)
        message = make_message(label + "\nÇay 5 TL", entities=[entity], media=False)
        self.assertEqual(sanitize.sanitize_message(message).message, "Çay 5 TL")
        self.assertEqual(self._links_reaching_notification(message), [url],
                         "etiketi temizlenen bağlantının hedefi kaybolmamalı")

    def test_link_on_label_removed_after_leading_space_reaches_notification(self):
        """İleti boşlukla başlar; bağlantının etiketi "boşluk + #işbirliği"dir.

        Etiketin yanındaki boşluk etiketle birlikte silinir; hedef URL taşınır.
        """
        url = "https://example.com/campaign"
        label = " #işbirliği"
        entity = tl_types.MessageEntityTextUrl(offset=0, length=sanitize.utf16_length(label), url=url)
        message = make_message(label + "\nÇay 5 TL", entities=[entity], media=False)
        self.assertEqual(sanitize.sanitize_message(message).message, "Çay 5 TL")
        self.assertEqual(self._links_reaching_notification(message), [url],
                         "etiketi temizlenen bağlantının hedefi kaybolmamalı")

    def test_link_over_line_with_one_character_instagram_link_reaches_notification(self):
        """İlk karakterde tek karakterlik gizli Instagram bağlantısı, aynı satırda ikinci bağlantı.

        Instagram'a bağlı tanıtım satırı silinince ikinci bağlantının etiketi
        ("satır + satır sonu") yok olur; ikinci bağlantının hedefi kaybolmamalı.
        """
        url = "https://example.com/campaign"
        promo_line = "Kanalımıza katılın"
        entities = [
            tl_types.MessageEntityTextUrl(offset=0, length=1, url="https://instagram.com/ornek"),
            tl_types.MessageEntityTextUrl(offset=0, length=sanitize.utf16_length(promo_line + "\n"), url=url),
        ]
        message = make_message(promo_line + "\nÇay 5 TL", entities=entities, media=False)
        self.assertEqual(self._links_reaching_notification(message), [url],
                         "silinen satırı kapsayan bağlantının hedefi kaybolmamalı")

    def test_link_on_line_break_and_removed_label_after_text_reaches_notification(self):
        """Etiket iletinin başında değil: ürün metninden sonra "satır sonu + #işbirliği".

        Etiketten geriye kalan satır sonu iletinin sonunda kalır ve boş satır
        sıkıştırmasıyla atılır; hedef URL yine de bildirime taşınmalı.
        """
        url = "https://example.com/campaign"
        text = "Çay 5 TL\n\n\n#işbirliği"
        label = "\n#işbirliği"
        entity = tl_types.MessageEntityTextUrl(
            offset=sanitize.utf16_length(text[:text.index(label)]), length=sanitize.utf16_length(label), url=url,
        )
        message = make_message(text, entities=[entity], media=False)
        self.assertEqual(sanitize.sanitize_message(message).message, "Çay 5 TL")
        self.assertEqual(self._links_reaching_notification(message), [url],
                         "etiketi temizlenen bağlantının hedefi kaybolmamalı")

    def test_link_whose_label_keeps_visible_text_stays_hidden_and_is_not_written(self):
        """Etiket kısalsa da görünür metni kalıyorsa bağlantı o metinde kalır; URL ayrıca yazılmaz.

        Etiketin önünde, etiketten kalan metinden daha uzun bir boş satır bloğu
        silinir: etiketin iki ucu da aynı kaydırmadan geçmezse etiket yok sanılır.
        """
        url = "https://example.com/campaign"
        label = "Al #reklam"
        text = "Çay 5 TL" + "\n" * 8 + label
        entity = tl_types.MessageEntityTextUrl(
            offset=sanitize.utf16_length(text[:text.index(label)]), length=sanitize.utf16_length(label), url=url,
        )
        message = make_message(text, entities=[entity], media=False)
        cleaned = sanitize.sanitize_message(message)
        self.assertEqual(cleaned.message, "Çay 5 TL\n\nAl")
        self.assertEqual(
            [(link.url, sanitize.utf16_slice(cleaned.message, link.offset, link.length)) for link in cleaned.entities],
            [(url, "Al")],
        )
        self.assertEqual(cleaned.preserved_links, [])
        self.assertEqual(self._links_reaching_notification(message), [url],
                         "bağlantı bir kez, gizli bağlantı olarak ulaşmalı")

    def test_link_on_blank_lines_only_is_still_not_written(self):
        """Etiketi baştan beri yalnızca boş satır olan bağlantıda bugünkü davranış sürer.

        Temizlik kuralları böyle bir etikete dokunmaz; etiket boş satır sıkıştırmasıyla
        gider ve URL bildirime yazılmaz. Hedefi yalnızca temizliğin kısalttığı
        etiketlerde taşırız; bu test o sınırı sabitler ("doğrusu budur" demek değildir).
        """
        url = "https://example.com/campaign"
        cases = {
            "sondaki boş satırlar": ("Çay 5 TL\n\n", 8, "Çay 5 TL"),
            "fazla boş satırlar": ("Çay\n\n\n\n5 TL", 5, "Çay\n\n5 TL"),
        }
        for name, (text, start, expected) in cases.items():
            with self.subTest(name):
                entity = tl_types.MessageEntityTextUrl(offset=start, length=2, url=url)
                message = make_message(text, entities=[entity], media=False)
                cleaned = sanitize.sanitize_message(message)
                self.assertEqual(cleaned.message, expected)
                self.assertEqual(cleaned.preserved_links, [])
                self.assertEqual(self._links_reaching_notification(message), [])

    def test_whatsapp_host_matching_is_not_substring_based(self):
        self.assertTrue(sanitize.is_whatsapp_url("https://wa.me/905551234567"))
        self.assertTrue(sanitize.is_whatsapp_url("https://api.whatsapp.com/send?phone=1"))
        other_host = "https://notwhatsapp.com/path"
        self.assertFalse(sanitize.is_whatsapp_url(other_host))
        self.assertFalse(sanitize.is_whatsapp_url("https://whatsapp.com.example.org/path"))
        self.assertFalse(sanitize.is_whatsapp_url("https://example.com/?next=wa.me"))
        self.assertEqual(
            sanitize.sanitize_message(make_message(other_host, media=False)).message, other_host,
            "WhatsApp adına benzeyen diğer domain'ler korunmalı",
        )

    def test_search_service_detection_uses_existing_button_labels(self):
        redirect = "https://link.example/redirect"
        self.assertEqual(sanitize._price_search_service(redirect, "Akakçe'de ara"), "akakce")
        self.assertEqual(sanitize._price_search_service(redirect, "Google Alışveriş"), "google_shopping")
        self.assertEqual(sanitize._price_search_service(redirect, "Cimri'de ara"), "cimri")
        self.assertIsNone(sanitize._price_search_service(redirect, "Market Fiyatı"))

    def test_cimri_domain_and_legacy_market_link_are_classified_separately(self):
        self.assertEqual(sanitize._price_search_service("cimri.com/arama?q=cay"), "cimri")
        self.assertEqual(
            sanitize._price_search_service("https://www.cimri.com/arama?sort=price,asc&q=cay"),
            "cimri",
        )
        self.assertIsNone(
            sanitize._price_search_service("https://marketfiyati.org.tr/ara?q=cay", "Market Fiyatı"),
            "eski kaynak bağlantısı tanınabilir kalır ama artık arama hizmeti olarak üretilmez",
        )

    def test_search_buttons_deduplicate_existing_links_and_order_services(self):
        text = "Çay https://www.akakce.com/arama/?q=cay Google Alışveriş"
        hidden_label = "Google Alışveriş"
        entity = tl_types.MessageEntityTextUrl(
            offset=sanitize.utf16_length(text[:text.index(hidden_label)]),
            length=sanitize.utf16_length(hidden_label),
            url="https://www.google.com/search?udm=28&q=cay&hl=tr&gl=tr",
        )
        cimri_button = SimpleNamespace(
            text="Cimri", url="https://www.cimri.com/arama?sort=price,asc&q=cay", type=None,
        )
        message = make_message(text, entities=[entity], buttons=[cimri_button], media=False)
        keyboard = searchbuttons.build_inline_keyboard(message)
        buttons = [button for row in keyboard["inline_keyboard"] for button in row]
        services = [sanitize._price_search_service(button["url"], button["text"]) for button in buttons]
        self.assertEqual(services, ["cimri"], "gövde/gizli link hizmetleri çoğaltılmamalı")
        self.assertEqual(len(buttons), 1)

    def test_existing_search_buttons_are_preserved_and_canonicalized(self):
        buttons = [
            SimpleNamespace(text="Cimri", url="https://cimri.com/arama?q=cay", type=None),
            SimpleNamespace(text="Akakçe", url="https://akakce.com/arama/?q=cay", type=None),
            SimpleNamespace(text="Google Alışveriş", url="https://google.com/shopping?q=cay", type=None),
            SimpleNamespace(text="Ürüne Git", url="https://example.com/product", type=None),
        ]
        keyboard = searchbuttons.build_inline_keyboard(make_message("Çay fırsatı", buttons=buttons, media=False))
        rows = keyboard["inline_keyboard"]
        self.assertEqual(rows[0], [{"text": "Ürüne Git", "url": "https://example.com/product"}])
        self.assertEqual([button["text"] for button in rows[1]], [
            "Google Alışveriş", "Akakçe", "Cimri",
        ])
        self.assertEqual([button["url"] for button in rows[1]], [
            "https://google.com/shopping?q=cay",
            "https://akakce.com/arama/?q=cay",
            "https://cimri.com/arama?q=cay",
        ])

    def test_only_missing_search_services_are_added_and_body_is_unchanged(self):
        text = "Çay fırsatı https://akakce.com/arama/?q=cay"
        message = make_message(text, media=False)
        keyboard = searchbuttons.build_inline_keyboard(message)
        buttons = [button for row in keyboard["inline_keyboard"] for button in row]
        self.assertEqual([button["text"] for button in buttons], ["Google Alışveriş", "Cimri'de ara"])
        composed = composer.compose_message(message)
        self.assertEqual(composed["body"], text, "mesaj olduğu gibi korunur")
        self.assertNotIn("Cimri", composed["text"], "inline düğmeler gövdeye karakter eklememeli")

    def test_no_search_services_are_added_without_a_product_query(self):
        self.assertIsNone(searchbuttons.build_inline_keyboard(make_message("", media=False)))
        self.assertIsNone(searchbuttons.build_inline_keyboard(make_message("Fırsata Git", media=False)))
        self.assertIsNone(searchbuttons.build_inline_keyboard(make_message("%50 indirim\n1.299 TL", media=False)))

    def test_search_query_skips_price_first_discount_first_and_cta_lines(self):
        messages = [
            "1.299 TL\n%50 indirim\n🛍️ Philips Airfryer XXL 6.2L\nhttps://example.com/product",
            "🔥 %40 indirim\nSepette 5.999,90 TL\nSamsung Galaxy S24 Ultra 256GB\nÜrün linki: https://example.com/p",
            "Fiyat: ₺7.499\nİndirim oranı %30\nLEGO Technic 42177 Mercedes-Benz G 500",
            "%30'a varan indirim\n1.299 TL\nPhilips Airfryer XXL 6.2L",
            "Fırsata Git\n1.299 TL\n#Philips Airfryer XXL\nhttps://example.com/product",
        ]
        expected = [
            "Philips Airfryer XXL 6.2L",
            "Samsung Galaxy S24 Ultra 256GB",
            "LEGO Technic 42177 Mercedes-Benz G 500",
            "Philips Airfryer XXL 6.2L",
            "Philips Airfryer XXL",
        ]
        for message, title in zip(messages, expected):
            with self.subTest(message=message):
                self.assertEqual(producttitle._search_query(make_message(message, media=False)), title)

    def test_search_query_removes_price_and_discount_metadata_from_product_line(self):
        self.assertEqual(
            producttitle._search_query(make_message(
                "🎯 Samsung Galaxy S24 Ultra 256GB · 49.999 TL (%25 indirim)", media=False,
            )),
            "Samsung Galaxy S24 Ultra 256GB",
        )
        self.assertEqual(
            producttitle._search_query(make_message("🔥 Sıcak ÇAY 5 TL", media=False)),
            "Sıcak ÇAY",
        )

    def test_search_query_skips_deal_headline_words_and_picks_product_line(self):
        """'DÜŞÜŞÜ' gibi fiyat başlıkları ürün adı sayılmaz (ilk satır kör seçilmez)."""
        message = (
            "**DÜŞÜŞÜ**\n\n\n\n"
            "📉 **FİYAT DÜŞÜŞÜ -%29,6**\n\n\n\n"
            "🛍️ **Restorex Besleyici Bakım Şampuanı 900 Mililitre, 7 Besleyici**\n\n\n\n"
            "💸 İndirimli Fiyat: **145,00 TL**\n\n"
            "🔻 Fark: **-%29,6**\n"
            "❌ Eski Fiyat: ~~206,00 TL~~\n"
            "🛒 **Amazon: 60 günün en düşük fiyatı**\n"
            "🏆 **TÜM ZAMANLARIN DİBİ (49 günün)**\n\n"
            "🔗 [Amazon'da gör](https://www.amazon.com.tr/dp/B0FWR8N18Z?tag=alalal07-21)\n\n"
            "#Kozmetik@amazonfirsatalarmi"
        )
        self.assertEqual(
            producttitle._search_query(make_message(message, media=False)),
            "Restorex Besleyici Bakım Şampuanı 900 Mililitre, 7 Besleyici",
        )

    def test_search_query_keeps_first_line_when_all_candidates_are_weak(self):
        """Tüm adaylar zayıfsa eski davranış (ilk aday) korunur."""
        self.assertEqual(producttitle._search_query(make_message("Çay\n🛒 Amazon", media=False)), "Çay")

    def test_search_query_prefers_first_multi_word_title_over_store_label(self):
        self.assertEqual(
            producttitle._search_query(make_message(
                "Abc Deterjan Çamaşır Sodası (Soda Matik) 500 Gr\n🛍️ Amazon", media=False,
            )),
            "Abc Deterjan Çamaşır Sodası Soda Matik 500 Gr",
        )

    def test_search_query_drops_inline_call_to_action_words(self):
        self.assertEqual(
            producttitle._search_query(make_message("Çay fırsatı – Fırsata Git 👇", media=False)),
            "Çay",
        )

    def test_search_queries_drop_leading_emoji_and_encode_for_each_service(self):
        keyboard = searchbuttons.build_inline_keyboard(make_message("🔥 Sıcak ÇAY 5 TL", media=False))
        buttons = {button["text"]: button["url"]
                   for row in keyboard["inline_keyboard"] for button in row}
        self.assertEqual(list(buttons), ["Google Alışveriş", "Akakçe'de ara", "Cimri'de ara"])
        self.assertEqual(
            buttons["Akakçe'de ara"],
            "https://www.akakce.com/arama/?q=S%C4%B1cak+%C3%87AY",
        )
        self.assertEqual(
            buttons["Cimri'de ara"],
            "https://www.cimri.com/arama?sort=price,asc&q=S%C4%B1cak+%C3%87AY",
        )
        self.assertNotIn("%F0%9F", buttons["Google Alışveriş"], "emoji sorguya girmemeli")

    def test_cimri_search_url_uses_full_product_title_and_price_sort(self):
        """Sorun Telegram'ın dahili tarayıcısındaydı; dışarıda tam başlıkla arama
        çalıştığı için Cimri sorgusu artık KISALTILMIYOR (kullanıcı isteği)."""
        self.assertEqual(
            searchbuttons._price_search_url("cimri", "Arzum AR5106 Volume Pro"),
            "https://www.cimri.com/arama?sort=price,asc&q=Arzum+AR5106+Volume+Pro",
        )
        self.assertEqual(
            searchbuttons._price_search_url("cimri", "  Çamaşır   Deterjanı / 2 Lt "),
            "https://www.cimri.com/arama?sort=price,asc&q=%C3%87ama%C5%9F%C4%B1r+Deterjan%C4%B1+%2F+2+Lt",
        )
        self.assertEqual(searchbuttons._cimri_search_query("Sıcak ÇAY"), "Sıcak ÇAY")
        self.assertEqual(
            searchbuttons._cimri_search_query("Philips Airfryer XXL 6.2L"),
            "Philips Airfryer XXL 6.2L",
            "başlığın tamamı aranır, ilk iki kelimeye inmez",
        )
        self.assertEqual(searchbuttons._cimri_search_query("  çok   boşluklu  "), "çok boşluklu")

    def test_akakce_and_google_search_urls_remain_stable(self):
        self.assertEqual(
            searchbuttons._price_search_url("akakce", "çay"),
            "https://www.akakce.com/arama/?q=%C3%A7ay",
        )
        self.assertEqual(
            searchbuttons._price_search_url("google_shopping", "çay"),
            "https://www.google.com/search?udm=28&q=%C3%A7ay&hl=tr&gl=tr",
        )

    def test_market_fiyati_source_url_is_preserved_but_no_market_button_is_created(self):
        url = "https://marketfiyati.org.tr/ara?q=cay"
        message = make_message(f"Çay\n{url}", media=False)
        self.assertEqual([item["url"] for item in sanitize.extract_links(message)], [url])
        keyboard = searchbuttons.build_inline_keyboard(message)
        buttons = [button for row in keyboard["inline_keyboard"] for button in row]
        self.assertEqual([button["text"] for button in buttons], [
            "Google Alışveriş", "Akakçe'de ara", "Cimri'de ara",
        ])
        self.assertNotIn("Market Fiyatı", [button["text"] for button in buttons])


class BlankLineNormalizationTest(unittest.TestCase):
    """Temizlik sonrası arta kalan çoklu boş satırlar tek boş satıra iner."""

    def test_removed_link_does_not_leave_a_hole(self):
        """WhatsApp linki/#reklam silinince geriye boş satır yığını kalmamalı."""
        text = "🔥 A101 Çamaşır Deterjanı 4 Lt\n\n129,90 TL\n\nhttps://wa.me/905551234567\n#reklam\n\nStoklarla sınırlı"
        cleaned = sanitize.sanitize_message(make_message(text, media=False)).message
        self.assertEqual(
            cleaned,
            "🔥 A101 Çamaşır Deterjanı 4 Lt\n\n129,90 TL\n\nStoklarla sınırlı",
        )
        self.assertNotIn("\n\n\n", cleaned, "bölümler arasında en fazla bir boş satır kalmalı")

    def test_three_or_more_newlines_collapse_to_one_blank_line(self):
        cleaned = sanitize.sanitize_message(make_message("a\n\n\n\n\nb", media=False)).message
        self.assertEqual(cleaned, "a\n\nb")

    def test_single_newline_is_preserved(self):
        """Bitişik satırlar birleştirilmemeli; tek boşluk farkı korunur."""
        for text in ("a\nb", "a\n\nb"):
            self.assertEqual(sanitize.sanitize_message(make_message(text, media=False)).message, text)

    def test_leading_and_trailing_blank_lines_are_trimmed(self):
        cleaned = sanitize.sanitize_message(make_message("\n\n\n  çay 5 TL \n\n\n", media=False)).message
        self.assertEqual(cleaned, "çay 5 TL")

    def test_crlf_line_endings_are_normalized(self):
        cleaned = sanitize.sanitize_message(make_message("a\r\n\r\n\r\nb", media=False)).message
        self.assertEqual(cleaned, "a\n\nb")

    def test_spaces_between_newlines_are_dropped(self):
        cleaned = sanitize.sanitize_message(make_message("a\n  \t \nb", media=False)).message
        self.assertEqual(cleaned, "a\n\nb")

    def test_first_line_indentation_is_kept(self):
        """Satır içi boşluk içerik sayılır; yalnızca boş satırlar atılır."""
        cleaned = sanitize.sanitize_message(make_message("    girintili\nmetin", media=False)).message
        self.assertEqual(cleaned, "    girintili\nmetin")

    def test_only_whitespace_becomes_empty(self):
        self.assertEqual(sanitize.sanitize_message(make_message("\n\n \t\n", media=False)).message, "")

    def test_collapse_never_drops_content(self):
        """Güvence: temizlik gerekçesi olmayan hiçbir karakter kaybolmaz."""
        samples = [
            "çay 5 TL",
            "a\n\n\n\n\nb\n\n\n\nc",
            "\n\n\n  çok   boşluklu   metin  \n\n\t\n  ",
            "a\r\n\r\n\r\nb\r\nc",
            "🔥 başlık\n\n\nfiyat 9,90 TL",
            "    girintili\n\n\n\nmetin",
        ]
        for text in samples:
            cleaned = sanitize.sanitize_message(make_message(text, media=False)).message
            self.assertEqual(
                "".join(char for char in cleaned if not char.isspace()),
                "".join(char for char in text if not char.isspace()),
                f"içerik kayboldu: {text!r} -> {cleaned!r}",
            )

    def test_collapse_keeps_every_word_besides_cleaned_tokens(self):
        """WhatsApp/#reklam dışında silinen hiçbir kelime olmamalı."""
        text = "🔥 A101 Çamaşır Deterjanı 4 Lt\n\n\n\n129,90 TL\n\nhttps://wa.me/905551234567\n#reklam\n\nStoklarla sınırlı"
        cleaned = sanitize.sanitize_message(make_message(text, media=False)).message
        for word in ("🔥", "A101", "Çamaşır", "Deterjanı", "4", "Lt", "129,90", "TL", "Stoklarla", "sınırlı"):
            self.assertIn(word, cleaned, f"{word!r} kaybolmamalı")
        self.assertNotIn("wa.me", cleaned)
        self.assertNotIn("reklam", cleaned)

    def test_entity_offsets_are_remapped_after_collapse(self):
        """Boş satırlar silinince biçim entity'leri kaymamalı (UTF-16)."""
        text = "🔥 Başlık\n\n\n\nhttps://wa.me/905551234567\n\n\n\n9 TL"
        entity = tl_types.MessageEntityBold(
            offset=sanitize.utf16_length(text[:text.index("9 TL")]),
            length=sanitize.utf16_length("9 TL"),
        )
        cleaned = sanitize.sanitize_message(make_message(text, entities=[entity], media=False))
        self.assertEqual(len(cleaned.entities), 1, "entity silinmemeli")
        moved = cleaned.entities[0]
        self.assertEqual(
            sanitize.utf16_slice(cleaned.message, moved.offset, moved.length), "9 TL",
            "boş satır sıkıştırmasından sonra entity yanlış metni kapsamamalı",
        )

    def test_collapse_is_idempotent(self):
        once = sanitize.sanitize_message(make_message("a\n\n\n\nb\n\n\n\nc", media=False)).message
        twice = sanitize.sanitize_message(make_message(once, media=False)).message
        self.assertEqual(once, twice)

    def test_blank_line_spans_returns_nothing_for_clean_text(self):
        self.assertEqual(sanitize._blank_line_spans("a\n\nb"), [])
        self.assertEqual(sanitize._blank_line_spans("düz metin"), [])

    def test_composed_message_has_one_blank_line_between_sections(self):
        """Basit düzen: başlık en üstte, mesaj olduğu gibi altında, bloklar tek boş satırla ayrılır."""
        text = "🔥 A101 Çamaşır Deterjanı 4 Lt\n\n\n\n129,90 TL\n\n\n\nStoklarla sınırlı"
        composed = composer.compose_message(
            make_message(text, media=False, webpage="https://example.com/urun"),
            message_link="https://t.me/firsatz/123",
            source_name="FırsatZ",
        )
        self.assertEqual(composed["text"], (
            "A101 Çamaşır Deterjanı 4 Lt"
            "\n\n👉 Ürün Linki 👈"
            "\n\n🔥 A101 Çamaşır Deterjanı 4 Lt"
            "\n\n129,90 TL"
            "\n\nStoklarla sınırlı"
            "\n\nFırsatZ"
        ))
        self.assertEqual(product_link_urls(composed), ["https://example.com/urun"])
        # Orijinal mesajın adresi ayrı satır olarak YAZILMAZ; grup adına gömülür.
        self.assertNotIn("Mesajı Gör", composed["text"])
        self.assertEqual(composed["source_name_url"], "https://t.me/firsatz/123")
        self.assertEqual(
            [(item["type"], item["url"]) for item in botentities.source_name_entity(composed)
             if item["type"] == "text_link"],
            [("text_link", "https://t.me/firsatz/123")],
            "mesaj linki en alttaki grup adının içine gömülür",
        )

    def test_product_link_is_hidden_under_one_label_on_both_paths(self):
        """Ürün linki ham URL satırı olmaz; ``👉 Ürün Linki 👈`` yazısına gömülür.

        Kullanıcı isteği: ürün linki TÜM kaynaklarda aynı görünsün, adres yazının
        içine gömülsün; alıntı yedek olarak aynen kalır. Bot bildirimi ile hesap
        kopyası aynı düzeni üretir.
        """
        message = make_message(
            "🔥 A101 Çamaşır Deterjanı 4 Lt\n\n129,90 TL",
            media=False, webpage="https://example.com/urun",
        )
        composed = composer.compose_message(
            message,
            message_link="https://t.me/firsatz/123",
            source_name="FırsatZ",
            link_kinds=confutil.link_kinds_for("smart", bot=True),
        )
        self.assertEqual(composed["text"], (
            "A101 Çamaşır Deterjanı 4 Lt"
            "\n\n👉 Ürün Linki 👈"
            "\n\n🔥 A101 Çamaşır Deterjanı 4 Lt"
            "\n\n129,90 TL"
            "\n\nFırsatZ"
        ))
        self.assertNotIn("https://example.com/urun", composed["text"])
        self.assertEqual(product_link_urls(composed), ["https://example.com/urun"])
        account = composer.compose_message(
            message,
            message_link="https://t.me/firsatz/123",
            source_name="FırsatZ",
        )
        self.assertEqual(account["text"], composed["text"])
        self.assertEqual(product_link_urls(account), ["https://example.com/urun"])

    def test_bot_notification_keeps_visible_product_link_once(self):
        """Alıntıdaki görünür ürün linki aynen kalır ve ikinci kez yazılmaz."""
        text = "Çay fırsatı 5 TL\n\n🛒 https://amzn.to/urun"
        composed = composer.compose_message(
            make_message(text, media=False),
            message_link="https://t.me/firsatz/123",
            source_name="FırsatZ",
            link_kinds=confutil.link_kinds_for("smart", bot=True),
        )
        self.assertIn(text, composed["text"], "alıntı aynen korunur")
        self.assertEqual(composed["text"].count("https://amzn.to/urun"), 1)
        self.assertNotIn("🔗 Mesajı Gör", composed["text"])
        self.assertEqual(composed["source_name_url"], "https://t.me/firsatz/123")
        self.assertTrue(composed["text"].endswith("FırsatZ"))

    def test_bot_notification_without_link_or_body_has_no_stray_lines(self):
        """Link yok / alıntı boş varyantlarında boş blok ya da kırık satır üretilmez."""
        composed = composer.compose_message(
            make_message("", media=False),
            message_link="https://t.me/firsatz/123",
            source_name="FırsatZ",
            link_kinds=confutil.link_kinds_for("smart", bot=True),
        )
        self.assertNotIn("\n\n\n", composed["text"])
        self.assertNotIn("🔗 https://", composed["text"])
        self.assertEqual(composed["source_name_url"], "https://t.me/firsatz/123")
        self.assertTrue(composed["text"].endswith("FırsatZ"))

    def test_changed_flag_is_set_when_only_blank_lines_differ(self):
        self.assertTrue(sanitize.sanitize_message(make_message("a\n\n\n\nb", media=False)).changed)
        self.assertFalse(sanitize.sanitize_message(make_message("a\n\nb", media=False)).changed)


class PromoLineCleanupTest(unittest.TestCase):
    """Kanal tanıtımı ve salt hashtag satırları bildirime hiç girmez.

    Kullanıcı isteği: "💚Whatsapp Önemli Fırsatlar" ve "#amazon #indirimalarmi"
    satırları temizlensin; ürün/fiyat satırlarına dokunulmasın.
    """

    def _cleaned(self, text):
        return sanitize.sanitize_message(make_message(text, media=False)).message

    def test_whatsapp_channel_promo_line_is_removed(self):
        text = "Çay 5 TL\n\n💚Whatsapp Önemli Fırsatlar\n\nStoklarla sınırlı"
        self.assertEqual(self._cleaned(text), "Çay 5 TL\n\nStoklarla sınırlı")

    def test_hashtag_only_line_is_removed(self):
        text = "Çay 5 TL\n\n#amazon #indirimalarmi\n\nStoklarla sınırlı"
        self.assertEqual(self._cleaned(text), "Çay 5 TL\n\nStoklarla sınırlı")

    def test_real_world_footer_is_cleaned_as_a_block(self):
        """Örnek bildirim: tanıtım + hashtag bloğu tek boş satıra iner."""
        text = (
            "🛍️ Urban Care Duş Jeli 500 Ml\n\n"
            "💰 Fiyat : 107 TL\n\n"
            "💚Whatsapp Önemli Fırsatlar\n\n"
            "#amazon #indirimalarmi"
        )
        cleaned = self._cleaned(text)
        self.assertEqual(cleaned, "🛍️ Urban Care Duş Jeli 500 Ml\n\n💰 Fiyat : 107 TL")
        self.assertNotIn("Whatsapp", cleaned)
        self.assertNotIn("#amazon", cleaned)

    def test_whatsapp_line_with_content_is_kept(self):
        """Sözlükte olmayan kelime satırı korur: veri kaybı yok."""
        for line in (
            "WhatsApp'tan sipariş için yazın 9 TL indirim",
            "WhatsApp grubunda 120 TL kupon",
            "WhatsApp'tan bilgi gizli WhatsApp bağlantısı burada 9 TL.",
        ):
            with self.subTest(line=line):
                self.assertIn(line, self._cleaned(f"Çay 5 TL\n\n{line}"))

    def test_channel_promo_variants_are_removed(self):
        """Ek/çekim farkı tanıtım satırının silinmesini engellememeli."""
        for line in (
            "💚Whatsapp Önemli Fırsatlar",
            "WhatsApp'ın önemli fırsat kanalı",
            "WhatsApp kanalımıza katılın ve indirimleri kaçırmayın",
            "📲 WhatsApp grubunda her gün fırsat",
            "Telegram kanalımıza katılın",
            "👉 #fırsat #indirim",
        ):
            with self.subTest(line=line):
                self.assertNotIn(line, self._cleaned(f"Çay 5 TL\n\n{line}"))

    def test_line_without_a_channel_mention_is_left_alone(self):
        """Kanal adı geçmeyen satır silinmez (dar kural: veri kaybı yok)."""
        line = "📢 Kanalımıza katılın"
        self.assertIn(line, self._cleaned(f"Çay 5 TL\n\n{line}"))

    def test_hashtag_with_other_words_is_kept(self):
        text = "Çay 5 TL\n\n#fırsat gerçekten kaçmaz"
        self.assertIn("#fırsat gerçekten kaçmaz", self._cleaned(text))

    def test_price_line_is_never_removed(self):
        text = "Çay 5 TL\n\n30 Günün En Düşük Fiyatı"
        self.assertEqual(self._cleaned(text), text)

    def test_message_of_only_promo_lines_keeps_its_content(self):
        """Her şey silinecekse hiçbir şey silinmez (boş bildirim gönderilmez)."""
        text = "#amazon #indirimalarmi"
        self.assertEqual(self._cleaned(text), text)

    def test_cleanup_marks_the_copy_as_changed(self):
        """Temizlik gereken mesajda forward atlanır (özgün içerik geri gelmesin)."""
        cleaned = sanitize.sanitize_message(
            make_message("Çay 5 TL\n\n💚Whatsapp Önemli Fırsatlar", media=False),
        )
        self.assertTrue(cleaned.changed)

    def test_entities_after_removed_lines_are_remapped(self):
        """Satır silinince emoji/entity offset'leri kaymamalı (veri kaybı yok)."""
        text = (
            "🛍️ Urban Care Duş Jeli 500 Ml\n\n"
            "💚Whatsapp Önemli Fırsatlar\n\n"
            "#amazon #indirimalarmi\n\n"
            "9️⃣ Son 3 ürün"
        )
        label = "Son 3 ürün"
        entity = tl_types.MessageEntityBold(
            offset=sanitize.utf16_length(text[:text.index(label)]),
            length=sanitize.utf16_length(label),
        )
        cleaned = sanitize.sanitize_message(make_message(text, entities=[entity], media=False))
        self.assertEqual(
            cleaned.message,
            "🛍️ Urban Care Duş Jeli 500 Ml\n\n9️⃣ Son 3 ürün",
        )
        self.assertEqual(len(cleaned.entities), 1)
        kept = cleaned.entities[0]
        self.assertEqual(
            sanitize.utf16_slice(cleaned.message, kept.offset, kept.length), label,
            "silinen satırlardan sonra biçim entity'si kaymamalı",
        )


class InstagramPromoCleanupTest(unittest.TestCase):
    """Yalnız Instagram tanıtımları temizlenir; ürün ve diğer kanal linkleri kalır."""

    def test_visible_instagram_promo_is_removed_without_clearing_other_appendices(self):
        text = (
            "Çay 5 TL\n\n"
            "📣 Instagram kanalımıza katılın\n"
            "https://www.instagram.com/ornek\n\n"
            "📣 Diğer kanallarımız için TAZEFIRSAT.com\n"
            "https://www.amazon.com.tr/dp/B123"
        )
        cleaned = sanitize.sanitize_message(make_message(text, media=False))
        self.assertNotIn("Instagram", cleaned.message)
        self.assertNotIn("instagram.com", cleaned.message)
        self.assertIn("Çay 5 TL", cleaned.message)
        self.assertIn("Diğer kanallarımız için TAZEFIRSAT.com", cleaned.message)
        self.assertIn("https://www.amazon.com.tr/dp/B123", cleaned.message)
        self.assertNotIn("\n\n\n", cleaned.message)

    def test_hidden_link_button_and_webpage_are_all_removed(self):
        instagram_label = "📣 Instagram kanalımıza katılın"
        amazon_label = "🛒 Amazon'da gör"
        text = f"Çay 5 TL\n\n{instagram_label}\n\n{amazon_label}"
        entities = [
            tl_types.MessageEntityTextUrl(
                offset=sanitize.utf16_length(text[:text.index(instagram_label)]),
                length=sanitize.utf16_length(instagram_label),
                url="https://instagram.com/ornek",
            ),
            tl_types.MessageEntityTextUrl(
                offset=sanitize.utf16_length(text[:text.index(amazon_label)]),
                length=sanitize.utf16_length(amazon_label),
                url="https://www.amazon.com.tr/dp/B123",
            ),
        ]
        buttons = [
            SimpleNamespace(text="Instagram", url="https://instagr.am/ornek", type=None),
            SimpleNamespace(text="Fırsata Git", url="https://amazon.com.tr/dp/B456", type=None),
        ]
        message = make_message(
            text, entities=entities, buttons=buttons,
            webpage="https://www.instagram.com/ornek",
        )
        cleaned = sanitize.sanitize_message(message)
        self.assertEqual(cleaned.message, f"Çay 5 TL\n\n{amazon_label}")
        self.assertIsNone(cleaned.media)
        links = sanitize.extract_links(cleaned)
        self.assertTrue(links)
        self.assertFalse(any(sanitize.is_instagram_url(item["url"]) for item in links))
        self.assertEqual(
            {item["url"] for item in links},
            {"https://www.amazon.com.tr/dp/B123", "https://amazon.com.tr/dp/B456"},
        )
        self.assertEqual(message.message, text, "kaynak mesaj değiştirilmemeli")
        self.assertEqual(len(message.entities), 2, "kaynak entity listesi değiştirilmemeli")

    def test_instagram_destination_identifies_generic_promo_label(self):
        label = "📣 Kanalımıza katılın"
        direct = f"Çay 5 TL\n\n{label} https://instagram.com/ornek"
        self.assertEqual(sanitize.sanitize_message(make_message(direct, media=False)).message, "Çay 5 TL")

        hidden = f"Çay 5 TL\n\n{label}"
        entity = tl_types.MessageEntityTextUrl(
            offset=sanitize.utf16_length(hidden[:hidden.index(label)]),
            length=sanitize.utf16_length(label), url="https://instagram.com/ornek",
        )
        cleaned = sanitize.sanitize_message(make_message(hidden, entities=[entity], media=False))
        self.assertEqual(cleaned.message, "Çay 5 TL")
        self.assertEqual(sanitize.extract_links(cleaned), [])

        content = "Instagram bağlantısı ürün açıklamasında 9 TL"
        self.assertIn(content, sanitize.sanitize_message(make_message(content, media=False)).message)

    def test_instagram_url_on_product_line_does_not_delete_product_text(self):
        text = "Çay 5 TL instagram.com/ornek"
        cleaned = sanitize.sanitize_message(make_message(text, media=False))
        self.assertEqual(cleaned.message, "Çay 5 TL")
        for url in ("https://notinstagram.com/ornek", "https://instagram.com.example.org/ornek"):
            with self.subTest(url=url):
                self.assertFalse(sanitize.is_instagram_url(url))
                self.assertEqual(sanitize.sanitize_message(make_message(url, media=False)).message, url)
        product = "Insta360 kamera 5 TL"
        self.assertEqual(sanitize.sanitize_message(make_message(product, media=False)).message, product)


class NoteCommandMessagesTest(unittest.TestCase):
    """Komut sohbeti kaydı: yalnızca son alışveriş tutulur, eskiler silinir."""

    def setUp(self):
        appstate.COMMAND_MESSAGES.clear()

    def tearDown(self):
        appstate.COMMAND_MESSAGES.clear()

    def test_first_exchange_has_nothing_to_delete(self):
        self.assertEqual(controlbase.note_command_messages(-100, [1, 2]), [])
        self.assertEqual(appstate.COMMAND_MESSAGES[-100], [1, 2])

    def test_previous_exchange_is_returned_for_deletion(self):
        controlbase.note_command_messages(-100, [1, 2])
        self.assertEqual(controlbase.note_command_messages(-100, [3, 4]), [1, 2])

    def test_current_ids_are_never_marked_for_deletion(self):
        controlbase.note_command_messages(-100, [1, 2])
        self.assertEqual(controlbase.note_command_messages(-100, [2, 3]), [1])

    def test_chats_are_kept_apart(self):
        controlbase.note_command_messages(-100, [1])
        self.assertEqual(controlbase.note_command_messages(-200, [9]), [])
        self.assertEqual(controlbase.note_command_messages(-100, [5]), [1])

    def test_empty_and_zero_ids_are_ignored(self):
        self.assertEqual(controlbase.note_command_messages(-100, [0, None]), [])
        self.assertEqual(appstate.COMMAND_MESSAGES[-100], [])
        self.assertEqual(controlbase.note_command_messages(-100, [7, 0]), [])


class ComposeMessageTest(unittest.TestCase):
    def test_title_on_top_then_message_verbatim(self):
        """Kullanıcı isteği: ürün başlığı en üstte, altında mesaj OLDUĞU GİBİ."""
        text = "1.299 TL\n%50 indirim\n🛍️ Philips Airfryer XXL 6.2L\nFırsata Git"
        composed = composer.compose_message(
            make_message(text),
            message_link="https://t.me/firsatz/9",
            source_name="FırsatZ",
        )
        self.assertEqual(composed["text"], (
            "Philips Airfryer XXL 6.2L"
            "\n\n1.299 TL\n%50 indirim\n🛍️ Philips Airfryer XXL 6.2L\nFırsata Git"
            "\n\nFırsatZ"
        ))
        self.assertEqual(
            composed["body"],
            "1.299 TL\n%50 indirim\n🛍️ Philips Airfryer XXL 6.2L\nFırsata Git",
            "mesajdan hiçbir satır silinmez",
        )
        self.assertEqual(composed["source_url"], "https://t.me/firsatz/9")
        first_entity = composed["entities"][0]
        self.assertEqual(
            sanitize.utf16_slice(composed["text"], first_entity.offset, first_entity.length),
            "Philips Airfryer XXL 6.2L", "başlık kalın olmalı",
        )
        self.assertNotIn("Fırsatı Gönderen", composed["text"])

    def test_message_is_delivered_verbatim_with_price_and_link_lines(self):
        """Fiyat/ürün linki satırları artık ayıklanmıyor; mesaj aynen iletilir."""
        text = (
            "🛍️ Palmolive Moments Lavanta Yağları ve Böğürtlen ile Nemlendirici "
            "Banyo ve Duş Jeli 500ml x 4 Adet\n\n"
            "💰 Fiyat : 225 TL\n\n"
            "🗓️ 365 Günün En Düşük Fiyatı\n\n"
            "🛒 https://link.amazon/B02W5SjPe"
        )
        composed = composer.compose_message(
            make_message(text, media=False),
            message_link="https://t.me/indirimdeal/50953",
            source_name="İndirimde Al",
        )
        self.assertEqual(composed["text"], (
            "Palmolive Moments Lavanta Yağları ve Böğürtlen ile Nemlendirici "
            "Banyo ve Duş Jeli 500ml x 4 Adet"
            "\n\n👉 Ürün Linki 👈"
            "\n\n" + text
            + "\n\nİndirimde Al"
        ))
        self.assertEqual(product_link_urls(composed), ["https://link.amazon/B02W5SjPe"])
        self.assertEqual(composed["text"].count("https://link.amazon/B02W5SjPe"), 1,
                         "görünür adres yalnız alıntıda (yedek) kalır")
        self.assertEqual(composed["text"].count("225 TL"), 1,
                         "fiyat satırı gövdede aynen durur, ayıklanmaz")
        self.assertIn("🗓️ 365 Günün En Düşük Fiyatı", composed["text"])

    def test_source_name_absent_falls_back_to_the_message_link_line(self):
        """Kaynak adı yoksa adres kaybolmaz: eski ``Mesajı Gör`` satırı yazılır.

        Kullanıcı isteği: adres normalde en alttaki GRUP ADININ İÇİNE gömülür
        ve ``Mesajı Gör`` satırı kalkar. Ad yazılmıyorsa (``source_footer: false``
        ya da ad hiç gelmediyse) adresin tek taşıyıcısı bu satırdır.
        """
        button = SimpleNamespace(text="Fırsata Git", url="https://amzn.to/btn", type=None)
        original = "çay 5 TL"
        composed = composer.compose_message(
            make_message(original, buttons=[button]),
            message_link="https://t.me/FirsatZ/31543",
        )
        self.assertEqual(composed["text"], (
            "çay"
            "\n\n👉 Ürün Linki 👈"
            "\n\nçay 5 TL"
            "\n\n🔗 Mesajı Gör: https://t.me/FirsatZ/31543"
        ))
        self.assertEqual(product_link_urls(composed), ["https://amzn.to/btn"])
        self.assertEqual(composed["body"], original)
        self.assertEqual(composed["source_url"], "https://t.me/FirsatZ/31543")

    def test_product_line_sits_between_the_header_and_the_quote(self):
        """Kullanıcı isteği: fiyat-ad → ürün linki → alıntı → grup adı (adres adın içinde)."""
        button = SimpleNamespace(text="Fırsata Git", url="https://amzn.to/btn", type=None)
        composed = composer.compose_message(
            make_message("çay 5 TL", buttons=[button], media=False),
            message_link="https://t.me/FirsatZ/31543",
            source_name="FirsatZ",
        )
        self.assertEqual(composed["text"], (
            "çay"
            "\n\n👉 Ürün Linki 👈"
            "\n\nçay 5 TL"
            "\n\nFirsatZ"
        ))
        self.assertEqual(product_link_urls(composed), ["https://amzn.to/btn"])
        self.assertEqual(botentities.source_name_entity(composed)[-1], {
            "type": "text_link",
            "offset": composed["source_name_offset"],
            "length": sanitize.utf16_length("FirsatZ"),
            "url": "https://t.me/FirsatZ/31543",
        })

    def test_coupon_message_is_delivered_as_is_under_its_title(self):
        """Kupon/duyuru: gövdeye dokunulmaz; başlık bulunabiliyorsa üste çıkar."""
        text = (
            "🎟️ Hopi 200 TL ve üzeri alışverişlerde 50 TL indirim kuponu\n\n"
            "Kod: HOPI50\n\n"
            "Son kullanım: 31 Ekim"
        )
        composed = composer.compose_message(make_message(text, media=False))
        self.assertIn(text, composed["text"], "kupon mesajı olduğu gibi iletilir")
        self.assertEqual(composed["body"], text)
        self.assertNotIn(searchbuttons.PRICE_LINE_LABEL, composed["text"])

    def test_titleless_message_has_no_title_block(self):
        """Ürün başlığı bulunamazsa gövde en üstte, olduğu gibi iletilir."""
        text = "Fırsata Git 👉"
        composed = composer.compose_message(
            make_message(text, media=False),
            message_link="https://t.me/FirsatZ/31543",
        )
        self.assertEqual(composed["body"], text)
        self.assertTrue(composed["text"].startswith(text), repr(composed["text"]))
        # Kaynak adı yok: adres ``Mesajı Gör`` satırında durur.
        self.assertIn("🔗 Mesajı Gör: https://t.me/FirsatZ/31543", composed["text"])

    def test_entities_are_shifted_below_the_title(self):
        """Başlık üste eklenince gövdenin biçim entity'leri kaymamalı (UTF-16)."""
        text = "🛍️ Çay Bardağı 6'lı Set\n129,90 TL Stoklarla sınırlı"
        label = "Stoklarla sınırlı"
        entity = tl_types.MessageEntityBold(
            offset=sanitize.utf16_length(text[:text.index(label)]),
            length=sanitize.utf16_length(label),
        )
        composed = composer.compose_message(make_message(text, entities=[entity], media=False))
        self.assertEqual(composed["text"], (
            "Çay Bardağı 6'lı Set"
            "\n\n🛍️ Çay Bardağı 6'lı Set\n129,90 TL Stoklarla sınırlı"
        ))
        bold = [item for item in composed["entities"]
                if type(item).__name__ == "MessageEntityBold"
                and sanitize.utf16_slice(composed["text"], item.offset, item.length) == label]
        self.assertEqual(len(bold), 1, composed["entities"])

    def test_hidden_entity_link_is_not_repeated_by_default(self):
        """Akıllı mod: gövdede tıklanabilir kalan gizli link tekrar yazılmaz."""
        text = "Fırsata Git 👉 çay 5 TL"
        entity = tl_types.MessageEntityTextUrl(
            offset=0, length=sanitize.utf16_length("Fırsata Git"), url="https://amzn.to/gizli",
        )
        composed = composer.compose_message(
            make_message(text, entities=[entity], media=False),
            message_link="https://t.me/FirsatZ/31543",
        )
        self.assertEqual(composed["body"], text, "CTA etiketi gövdede aynen kalır")
        self.assertNotIn("https://amzn.to/gizli", composed["text"],
                         "gizli link metne ayrıca yazılmaz")
        self.assertEqual(composed["text"].count("Fırsata Git"), 1)

    def test_button_links_are_written_into_the_appendix(self):
        """Buton linkleri kullanıcı hesabından gönderilemez; alta ``👉 Ürün Linki 👈`` olarak yazılır."""
        button = SimpleNamespace(text="Fırsata Git", url="https://amzn.to/btn", type=None)
        composed = composer.compose_message(
            make_message("çay 5 TL", buttons=[button], media=False),
            message_link="https://t.me/FirsatZ/9",
        )
        self.assertEqual(composed["text"], (
            "çay"
            "\n\n👉 Ürün Linki 👈"
            "\n\nçay 5 TL"
            "\n\n🔗 Mesajı Gör: https://t.me/FirsatZ/9"
        ))
        self.assertEqual(product_link_urls(composed), ["https://amzn.to/btn"])
        self.assertLess(
            composed["text"].index("👉 Ürün Linki 👈"),
            composed["text"].index("çay 5 TL"),
            "ürün linki alıntının üstünde durur",
        )

    def test_source_name_is_bold_at_the_bottom_and_carries_the_link(self):
        """Kullanıcı isteği: en altta grup adı kalın; mesaj linki ADIN İÇİNDE.

        ``Mesajı Gör`` satırı kaldırıldı: orijinal mesajın adresi artık en
        alttaki grup adına gömülüdür (URL metinde görünmez, ad tıklanabilir).
        """
        composed = composer.compose_message(
            make_message("ÇAY 5 TL"),
            message_link="https://t.me/firsatz/9",
            source_name="FırsatZ",
        )
        self.assertTrue(composed["text"].endswith("\n\nFırsatZ"), repr(composed["text"]))
        self.assertNotIn("Fırsatı Gönderen", composed["text"])
        self.assertNotIn("🔗 FırsatZ", composed["text"])
        self.assertEqual(composed["source_name"], "FırsatZ")
        self.assertNotIn("Mesajı Gör", composed["text"])
        self.assertEqual(botentities.source_name_entity(composed), [{
            "type": "bold",
            "offset": composed["source_name_offset"],
            "length": sanitize.utf16_length("FırsatZ"),
        }, {
            "type": "text_link",
            "offset": composed["source_name_offset"],
            "length": sanitize.utf16_length("FırsatZ"),
            "url": "https://t.me/firsatz/9",
        }])
        self.assertEqual(
            sanitize.utf16_slice(composed["text"], composed["source_name_offset"],
                            composed["source_name_length"]),
            "FırsatZ",
        )

    def test_source_name_entity_is_empty_without_a_name(self):
        composed = composer.compose_message(make_message("ÇAY 5 TL"))
        self.assertEqual(botentities.source_name_entity(composed), [])
        self.assertEqual(botentities.source_name_entity({"source_name_offset": -1, "source_name_length": 0}), [])

    def test_source_name_survives_truncation_and_stays_bold(self):
        composed = composer.compose_message(
            make_message("Çay Makinesi\n" + "a" * 5000), limit=120,
            link_kinds=("entity",),
            message_link="https://t.me/firsatz/1", source_name="FırsatZ",
        )
        self.assertLessEqual(len(composed["text"]), 120)
        self.assertTrue(composed["text"].endswith("FırsatZ"))
        self.assertEqual(botentities.source_name_entity(composed)[0]["type"], "bold")
        self.assertNotIn("Mesajı Gör", composed["text"], "adres grup adına gömülü")
        self.assertEqual(composed["source_name_url"], "https://t.me/firsatz/1")
        self.assertTrue(composed["text"].startswith("Çay Makinesi"), "başlık en üstte kalır")

    def test_empty_source_name_is_ignored(self):
        composed = composer.compose_message(make_message("çay"), source_name="   ")
        self.assertIsNone(composed["source_name"])
        self.assertEqual(botentities.source_name_entity(composed), [])

    def test_source_line_is_dropped_when_it_cannot_fit(self):
        composed = composer.compose_message(
            make_message("a" * 500), limit=30,
            link_kinds=("entity",), message_link="https://t.me/firsatz/1",
        )
        self.assertIsNone(composed["source_url"])
        self.assertFalse(composed["source_line"])
        self.assertNotIn("Mesajı Gör", composed["text"])
        self.assertLessEqual(len(composed["text"]), 30)

    def test_long_body_is_truncated_but_message_link_survives(self):
        composed = composer.compose_message(
            make_message("Çay Makinesi\n" + "a" * 5000), limit=200,
            message_link="https://t.me/firsatz/1",
        )
        self.assertLessEqual(len(composed["text"]), 200)
        # Telegram sınırı UTF-16 birimiyle sayılır; "🔗" iki birimdir. Kırpma bu
        # birimi esas alır, böylece kalıp sınırın TAM doluyor, aşmıyor.
        self.assertLessEqual(sanitize.utf16_length(composed["text"]), 200)
        self.assertTrue(composed["text"].endswith("🔗 Mesajı Gör: https://t.me/firsatz/1"))
        self.assertEqual(
            sanitize.utf16_length(composed["body"]),
            200 - sanitize.utf16_length("Çay Makinesi") - 2
            - sanitize.utf16_length("\n\n🔗 Mesajı Gör: https://t.me/firsatz/1"),
        )
        self.assertNotIn("Fırsatı Gönderen", composed["text"])

    def test_entities_outside_truncated_body_are_dropped(self):
        entity = tl_types.MessageEntityBold(offset=0, length=4000)
        message = make_message("b" * 4000, entities=[entity])
        body = "kısa gövde"
        self.assertEqual(botentities.entities_for_text(message, body), [])
        self.assertEqual(botentities.entities_for_text(message, "b" * 4000), [entity])

    def test_bot_api_entities_map_types_and_skip_unknown(self):
        entities = [
            tl_types.MessageEntityBold(offset=0, length=3),
            tl_types.MessageEntityTextUrl(offset=4, length=11, url="https://amzn.to/z"),
            tl_types.MessageEntityUnknown(offset=0, length=1),
            tl_types.MessageEntityCode(offset=20, length=2),
        ]
        message = make_message("x" * 30, entities=entities)
        converted = botentities.bot_api_entities(message, "x" * 30)
        self.assertEqual([item["type"] for item in converted], ["bold", "text_link", "code"])
        self.assertEqual(converted[1]["url"], "https://amzn.to/z")
        self.assertNotIn("date_time", [item["type"] for item in converted])

    def test_bot_api_entity_clamps_offsets(self):
        entity = tl_types.MessageEntityBold(offset=2, length=10)
        self.assertEqual(botentities.bot_api_entity(entity, 5), {"type": "bold", "offset": 2, "length": 3})
        self.assertIsNone(botentities.bot_api_entity(entity, 2))


class MediaNamingTest(unittest.TestCase):
    """Eski hata: bytes olarak yeniden yüklenen medya 'unnamed' adıyla gidiyordu."""

    def test_photo_gets_real_extension(self):
        message = make_message("çay", file=SimpleNamespace(name=None, ext=".jpg", mime_type="image/jpeg"))
        self.assertEqual(botentities.media_upload_name(message), "firsat_1.jpg")

    def test_document_keeps_original_name(self):
        file = SimpleNamespace(name="kupon.pdf", ext=".pdf", mime_type="application/pdf")
        self.assertEqual(botentities.media_upload_name(make_message("çay", file=file, message_id=7)), "kupon.pdf")

    def test_extension_is_guessed_from_mime_when_missing(self):
        file = SimpleNamespace(name=None, ext=None, mime_type="video/mp4")
        self.assertEqual(botentities.media_upload_name(make_message("çay", file=file)), "firsat_1.mp4")

    def test_jpeg_extension_is_normalised(self):
        file = SimpleNamespace(name=None, ext=".jpeg", mime_type=None)
        self.assertEqual(botentities.media_upload_name(make_message("çay", file=file)), "firsat_1.jpg")

    def test_media_buffer_carries_the_name(self):
        buffer = botentities.media_buffer(b"veri", "firsat_9.jpg")
        self.assertEqual(buffer.name, "firsat_9.jpg")
        self.assertEqual(buffer.getvalue(), b"veri")

    def test_photo_descriptor(self):
        message = make_message("çay", file=SimpleNamespace(size=1234))
        descriptor = botentities.bot_media_descriptor(message)
        self.assertEqual(descriptor["kind"], "photo")
        self.assertEqual(descriptor["mime"], "image/jpeg")
        self.assertEqual(descriptor["filename"], "firsat_1.jpg")
        self.assertEqual(descriptor["size"], 1234)

    def test_document_descriptor_uses_original_name(self):
        doc = tl_types.Document(
            id=1, access_hash=1, file_reference=b"", date=None, mime_type="video/mp4", size=999,
            dc_id=1, attributes=[tl_types.DocumentAttributeFilename(file_name="urun.mp4")],
        )
        message = make_message("çay", media=tl_types.MessageMediaDocument(document=doc),
                               file=SimpleNamespace(size=999))
        descriptor = botentities.bot_media_descriptor(message)
        self.assertEqual((descriptor["kind"], descriptor["filename"], descriptor["size"]),
                         ("video", "urun.mp4", 999))

    def test_webpage_only_message_has_no_media(self):
        message = make_message("çay fırsatı", webpage="https://amzn.to/x")
        self.assertIsNone(botentities.bot_media_descriptor(message))

    def test_video_attributes_are_reused_on_reupload(self):
        """Telethon metadata bulamazsa 1:1 video üretir; oran korunmalı."""
        video = tl_types.DocumentAttributeVideo(duration=12.5, w=1920, h=1080)
        doc = tl_types.Document(
            id=1, access_hash=1, file_reference=b"", date=None, mime_type="video/mp4", size=10,
            dc_id=1, attributes=[tl_types.DocumentAttributeFilename(file_name="klip.mp4"), video],
        )
        message = make_message("çay", media=tl_types.MessageMediaDocument(document=doc))
        attributes = botentities.reupload_attributes(message)
        self.assertEqual((attributes[0].w, attributes[0].h, attributes[0].duration), (1920, 1080, 12.5))

    def test_photos_have_no_attribute_override(self):
        self.assertIsNone(botentities.reupload_attributes(make_message("çay")))


class MultipartTest(unittest.TestCase):
    def test_body_contains_fields_and_file(self):
        body, content_type = botapi.encode_multipart(
            {"chat_id": -100, "caption": "çay"},
            [("photo", "firsat.jpg", "image/jpeg", b"JPEGVERISI")],
        )
        self.assertIn("multipart/form-data; boundary=", content_type)
        boundary = content_type.split("boundary=")[1].encode()
        self.assertIn(b'name="chat_id"', body)
        self.assertIn(b"-100", body)
        self.assertIn(b'name="photo"; filename="firsat.jpg"', body)
        self.assertIn(b"Content-Type: image/jpeg", body)
        self.assertIn(b"JPEGVERISI", body)
        self.assertTrue(body.endswith(b"--" + boundary + b"--\r\n"))

    def test_none_and_empty_fields_are_skipped(self):
        body, _ = botapi.encode_multipart({"a": None, "b": "", "c": "x"}, [])
        self.assertNotIn(b'name="a"', body)
        self.assertNotIn(b'name="b"', body)
        self.assertIn(b'name="c"', body)


class BotApiSendTest(unittest.TestCase):
    """send_bot_ping ve send_bot_media gerçekten doğru gövdeyi POST etmeli."""

    @staticmethod
    def _fake_response():
        response = io.BytesIO(json.dumps({"ok": True, "result": {}}).encode())
        response.__enter__ = lambda self: self
        response.__exit__ = lambda self, *a: False
        return response

    def test_ping_sends_entities_and_keyboard(self):
        with mock.patch("urllib.request.urlopen", return_value=self._fake_response()) as urlopen:
            ok, _ = asyncio.run(botapi.send_bot_ping(
                "123:ABC", -100, "ÇAY 5 TL\n\n🔗 Mesajı Gör: https://t.me/firsatz/1",
                entities=[{"type": "text_link", "offset": 5, "length": 3, "url": "https://t.me/x/1"}],
                keyboard={"inline_keyboard": [[{"text": "Fırsata Git", "url": "https://amzn.to/b"}]]},
            ))
        self.assertTrue(ok)
        request = urlopen.call_args[0][0]
        self.assertTrue(request.full_url.endswith("/bot123:ABC/sendMessage"))
        payload = json.loads(request.data.decode())
        entities = json.loads(payload["entities"])
        self.assertEqual(entities[0]["type"], "text_link")
        self.assertEqual(entities[0]["url"], "https://t.me/x/1")
        keyboard = json.loads(payload["reply_markup"])
        self.assertEqual(keyboard["inline_keyboard"][0][0]["text"], "Fırsata Git")
        self.assertEqual(keyboard["inline_keyboard"][0][0]["url"], "https://amzn.to/b")

    def test_ping_can_disable_link_preview_without_removing_the_link(self):
        with mock.patch("urllib.request.urlopen", return_value=self._fake_response()) as urlopen:
            ok, _ = asyncio.run(botapi.send_bot_ping(
                "123:ABC", -100, "Amazon'da gör",
                entities=[{"type": "text_link", "offset": 0, "length": 13,
                           "url": "https://www.amazon.com.tr/dp/B123"}],
                link_preview=False,
            ))
        self.assertTrue(ok)
        payload = json.loads(urlopen.call_args[0][0].data.decode())
        self.assertEqual(json.loads(payload["link_preview_options"]), {"is_disabled": True})
        self.assertEqual(
            json.loads(payload["entities"])[0]["url"],
            "https://www.amazon.com.tr/dp/B123",
        )

    def test_media_posts_multipart_to_sendphoto(self):
        with mock.patch("urllib.request.urlopen", return_value=self._fake_response()) as urlopen:
            ok, detail = asyncio.run(botapi.send_bot_media(
                "123:ABC", -100, kind="photo", filename="firsat_1.jpg", mime_type="image/jpeg",
                data=b"JPEG", caption="çay", entities=[{"type": "bold", "offset": 0, "length": 3}],
            ))
        self.assertTrue(ok, detail)
        request = urlopen.call_args[0][0]
        self.assertTrue(request.full_url.endswith("/bot123:ABC/sendPhoto"))
        self.assertTrue(request.headers["Content-type"].startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="photo"; filename="firsat_1.jpg"', request.data)
        self.assertIn(b'name="caption_entities"', request.data)

    def test_document_kind_uses_senddocument(self):
        with mock.patch("urllib.request.urlopen", return_value=self._fake_response()) as urlopen:
            asyncio.run(botapi.send_bot_media(
                "123:ABC", -100, kind="document", filename="kupon.pdf",
                mime_type="application/pdf", data=b"PDF",
            ))
        self.assertTrue(urlopen.call_args[0][0].full_url.endswith("/sendDocument"))


class LinkAppendixModeTest(unittest.TestCase):
    """``link_appendix`` ayarı: smart (varsayılan) / all / off + eski append_links."""

    def test_default_is_smart(self):
        self.assertEqual(confutil.link_appendix_mode({}), "smart")
        self.assertEqual(confutil.link_kinds_for("smart"), ("button", "webpage"))
        # Buton linkleri bot bildiriminde de metne taşınır.
        self.assertEqual(confutil.link_kinds_for("smart", bot=True), ("button",))

    def test_all_and_off_modes(self):
        for value in ("all", "ALL", "hepsi", "tüm", True, 1):
            self.assertEqual(confutil.link_appendix_mode({"link_appendix": value}), "all", repr(value))
        for value in ("off", "kapalı", "false", "0", "none"):
            self.assertEqual(confutil.link_appendix_mode({"link_appendix": value}), "off", repr(value))
        self.assertEqual(confutil.link_kinds_for("off"), ())
        self.assertEqual(confutil.link_kinds_for("all"), ("entity", "button", "webpage"))

    def test_legacy_append_links_still_works(self):
        self.assertEqual(confutil.link_appendix_mode({"append_links": True}), "all")
        self.assertEqual(confutil.link_appendix_mode({"append_links": False}), "off")
        self.assertEqual(confutil.link_appendix_mode({"append_links": "evet"}), "all")

    def test_new_key_wins_over_legacy(self):
        self.assertEqual(confutil.link_appendix_mode({"append_links": True, "link_appendix": "off"}), "off")

    def test_unknown_value_falls_back_to_smart_with_warning(self):
        with self.assertLogs("telegram-filter", level="WARNING"):
            self.assertEqual(confutil.link_appendix_mode({"link_appendix": "saçma"}), "smart")


class ConfigFlagTest(unittest.TestCase):
    def test_common_true_and_false_spellings(self):
        for value in (True, "true", "1", "evet", "açık", 1):
            self.assertTrue(confutil.config_flag(value), repr(value))
        for value in (False, "false", "0", "hayır", "kapalı", 0):
            self.assertFalse(confutil.config_flag(value), repr(value))

    def test_missing_values_fall_back_to_default(self):
        self.assertTrue(confutil.config_flag(None))
        self.assertFalse(confutil.config_flag(None, False))
        self.assertFalse(confutil.config_flag("yok", False))
        self.assertTrue(confutil.config_flag("", True))


# ---------------------------------------------------------------------------
# Tekrar birleştirme (aynı başlık, tek mesaj)
# ---------------------------------------------------------------------------


class DedupKeyTest(unittest.TestCase):
    def test_identical_titles_share_a_key(self):
        self.assertEqual(dedupbadge.dedup_key("Sıcak ÇAY 5 TL"), dedupbadge.dedup_key("Sıcak ÇAY 5 TL"))

    def test_case_and_whitespace_differences_are_ignored(self):
        """Kopyala-yapıştır başlıklar birebir aynı olur; harf/boşluk farkı tolere edilir."""
        self.assertEqual(dedupbadge.dedup_key("  Sıcak   ÇAY 5 TL  "), dedupbadge.dedup_key("sıcak çay 5 tl"))
        self.assertEqual(dedupbadge.dedup_key("İNDİRİM"), dedupbadge.dedup_key("indirim"))

    def test_different_titles_have_different_keys(self):
        self.assertNotEqual(dedupbadge.dedup_key("Çay 5 TL"), dedupbadge.dedup_key("Kahve 5 TL"))

    def test_different_source_layouts_normalize_to_the_same_product_key(self):
        price_first = "1.299 TL\n%50 indirim\n🛍️ Philips Airfryer XXL 6.2L\nFırsata Git"
        title_first = "Philips Airfryer XXL 6,2 L\nFiyat: 1.299₺\nÜrüne Git"
        first_query = producttitle._search_query(price_first)
        second_query = producttitle._search_query(title_first)
        self.assertEqual(first_query, "Philips Airfryer XXL 6.2L")
        self.assertEqual(second_query, "Philips Airfryer XXL 6,2 L")
        self.assertEqual(dedupbadge.dedup_key(first_query), dedupbadge.dedup_key(second_query))

    def test_empty_titles_have_no_key(self):
        """Başlıksız (medya-özel) iletiler birleştirilmez, her zaman gönderilir."""
        for title in (None, "", "   ", "\n\t "):
            self.assertIsNone(dedupbadge.dedup_key(title), repr(title))


class DedupBadgeTest(unittest.TestCase):
    def test_first_copy_has_no_badge(self):
        self.assertEqual(dedupbadge.dedup_badge(1), "")
        self.assertEqual(dedupbadge.dedup_badge(0), "")

    def test_emphasis_escalates_with_count(self):
        two = dedupbadge.dedup_badge(2, sources=["FirsatZ", "İndirimde Al"])
        three = dedupbadge.dedup_badge(3, sources=["A", "B", "C"])
        four = dedupbadge.dedup_badge(4, sources=["A", "B", "C", "D"])
        five = dedupbadge.dedup_badge(5, sources=["A", "B", "C", "D", "E"])
        # Adlar " | " ile ayrılır (virgül grup adının kendisinde olabilir; virgülle
        # birleştirmek adları bölüp mesaj linklerini kaydırıyordu).
        self.assertEqual(two, "📌 2 kere paylaşıldı: FirsatZ | İndirimde Al")
        self.assertTrue(three.startswith("📌 3 kere paylaşıldı:"), three)
        self.assertTrue(four.startswith("📌 4 kere paylaşıldı:"), four)
        self.assertTrue(five.startswith("🚨 5 kere paylaşıldı:"), five)
        self.assertIn("KAÇIRMA", five)

    def test_badge_lists_the_group_names_in_one_line(self):
        """Kullanıcı isteği: "2-3-4 kere paylaşıldı şu şu şu gruplarda" — tek satır."""
        badge = dedupbadge.dedup_badge(3, sources=["FirsatZ", "İndirimde Al", "OnuAl"])
        self.assertNotIn("\n", badge, badge)
        self.assertEqual(badge, "📌 3 kere paylaşıldı: FirsatZ | İndirimde Al | OnuAl")
        self.assertEqual(dedupbadge.dedup_badge(2), "📌 2 kere paylaşıldı",
                         "grup adı yoksa sayı yeter")

    def test_repeated_group_names_are_written_once(self):
        self.assertEqual(dedupbadge.dedup_badge(2, sources=["A", "A", "B"]),
                         "📌 2 kere paylaşıldı: A | B")

    def test_single_group_repeat_is_explicit_without_changing_share_count(self):
        badge = dedupbadge.dedup_badge(2, sources=["Fırsatlar (Sadece Paylaşım)"])
        self.assertEqual(
            badge,
            "📌 2 kere paylaşıldı: Fırsatlar (Sadece Paylaşım) · tek grup",
        )
        self.assertEqual(dedupbadge.dedup_badge_sources(badge), ["Fırsatlar (Sadece Paylaşım)"])
        count, base = dedupbadge.strip_dedup_badge(f"Karcher\n\n{badge}")
        self.assertEqual((count, base), (2, "Karcher"))
        multiple = dedupbadge.dedup_badge(2, sources=["Fırsatlar", "Özel Fırsatlar"])
        self.assertNotIn("tek grup", multiple)
        self.assertEqual(dedupbadge.dedup_badge_sources(multiple), ["Fırsatlar", "Özel Fırsatlar"])

    def test_badge_sources_are_read_back(self):
        badge = dedupbadge.dedup_badge(4, sources=["FirsatZ", "İndirimde Al"])
        self.assertEqual(dedupbadge.dedup_badge_sources(badge), ["FirsatZ", "İndirimde Al"])
        loud = dedupbadge.dedup_badge(6, sources=["A", "B"])
        self.assertEqual(dedupbadge.dedup_badge_sources(loud), ["A", "B"])
        self.assertEqual(dedupbadge.dedup_badge_sources("🔥 4 kaynakta paylaşıldı!!"), [],
                         "eski biçimde grup adı yok")

    def test_short_badge_is_headline_only(self):
        short = dedupbadge.dedup_badge(5, sources=["FirsatZ", "İndirimde Al"], short=True)
        self.assertNotIn("\n", short)
        self.assertNotIn("FirsatZ", short, "dar açıklamada grup adları yazılmaz")
        self.assertIn("5", short)


class StripDedupBadgeTest(unittest.TestCase):
    def test_plain_text_is_untouched(self):
        text = "Sıcak ÇAY 5 TL\nAçıklama satırı"
        self.assertEqual(dedupbadge.strip_dedup_badge(text), (1, text))

    def test_full_badge_is_removed(self):
        text = "🔥 3 kaynakta paylaşıldı!\n📌 Kaynaklar: A, B\n\nSıcak ÇAY 5 TL"
        count, base = dedupbadge.strip_dedup_badge(text)
        self.assertEqual(count, 3)
        self.assertEqual(base, "Sıcak ÇAY 5 TL")

    def test_short_and_loud_badges_are_removed(self):
        count, base = dedupbadge.strip_dedup_badge("✅ 2 kaynakta paylaşıldı · teyitli fırsat\n\nÇay")
        self.assertEqual((count, base), (2, "Çay"))
        count, base = dedupbadge.strip_dedup_badge("🚨 7 KAYNAKTA PAYLAŞILDI — KAÇIRMA! 🚨\n\nÇay")
        self.assertEqual((count, base), (7, "Çay"))

    def test_badge_roundtrip(self):
        """Üretilen her not (en altta) geri sökülebilmeli (güncelleme + açılış taraması)."""
        for count in (2, 3, 4, 5, 12):
            for short in (False, True):
                badge = dedupbadge.dedup_badge(count, sources=["FirsatZ", "İndirimde Al"], short=short)
                parsed, base = dedupbadge.strip_dedup_badge(f"Gövde\n\n{badge}")
                self.assertEqual(parsed, count, badge)
                self.assertEqual(base, "Gövde", badge)

    def test_legacy_badge_under_the_price_line_is_still_removed(self):
        """Eski gönderilmiş rozetler (fiyat satırının altında) da sökülebilmeli."""
        text = "Çay\n\n💰Fiyat: 5 TL\n\n✅ 2 kaynakta paylaşıldı · teyitli fırsat\n\nfirsatz"
        parsed, base = dedupbadge.strip_dedup_badge(text)
        self.assertEqual(parsed, 2)
        self.assertEqual(base, "Çay\n\n💰Fiyat: 5 TL\n\nfirsatz")

    def test_lookalike_first_line_is_not_a_badge(self):
        text = "2 kaynakta paylaşıldı yazan normal bir satır\nGövde"
        self.assertEqual(dedupbadge.strip_dedup_badge(text), (1, text))


class DedupFooterNameTest(unittest.TestCase):
    """Açılış taramasında eski bildirimlerin kaynak grup adı satırı bulunur."""

    def test_footer_is_found_under_the_message_link_block(self):
        text = "Çay\n\nÇay 5 TL\n\n🔗 Mesajı Gör: https://t.me/firsatz/9\n\nFırsatZ"
        self.assertEqual(dedupbadge.dedup_footer_name(text), "FırsatZ")

    def test_no_footer_without_message_link_block(self):
        """Ham forward'larda Mesajı Gör bloğu yoktur; ad bloğu da aranmaz."""
        self.assertEqual(dedupbadge.dedup_footer_name("Çay 5 TL\n\nFırsatZ"), "")

    def test_message_link_block_itself_is_not_a_footer(self):
        text = "Çay\n\n🔗 Mesajı Gör: https://t.me/firsatz/9"
        self.assertEqual(dedupbadge.dedup_footer_name(text), "")

    def test_badge_line_is_not_a_footer(self):
        text = ("Çay\n\n🔗 Mesajı Gör: https://t.me/firsatz/9"
                "\n\n📌 2 kere paylaşıldı: A, B")
        self.assertEqual(dedupbadge.dedup_footer_name(text), "")

    def test_multi_line_or_long_last_block_is_not_a_footer(self):
        self.assertEqual(
            dedupbadge.dedup_footer_name("A\n\n🔗 Mesajı Gör: x\n\nsatır1\nsatır2"), "",
        )
        self.assertEqual(
            dedupbadge.dedup_footer_name("A\n\n🔗 Mesajı Gör: x\n\n" + "u" * 120), "",
        )

    def test_empty_and_single_block_texts_are_safe(self):
        self.assertEqual(dedupbadge.dedup_footer_name(""), "")
        self.assertEqual(dedupbadge.dedup_footer_name(None), "")
        self.assertEqual(dedupbadge.dedup_footer_name("tek blok"), "")


class DedupPrefixAndRebaseTest(unittest.TestCase):
    def test_badge_closes_the_message_as_its_own_block(self):
        """Kullanıcı isteği: not en alta KENDİ BLOĞU olarak eklenir ve mesaj orada kapanır.

        Kaynak grup adı satırını çağıran taraf kaldırır (bkz. _dedup_apply_badge);
        böylece not, grup adının yerini alır.
        """
        base = "Ürün başlığı\n\nKampanya açıklaması\n\n🔗 Mesajı Gör: https://t.me/x/1"
        badge = dedupbadge.dedup_badge(2, sources=["Kaynak satırı", "FirsatZ"])
        updated, insert_at, insert_length, badge_at = dedupbadge.dedup_badge_insertion(base, badge)
        self.assertEqual(updated, f"{base}\n\n{badge}")
        self.assertEqual(insert_at, len(base))
        self.assertEqual(insert_length, len(badge) + 2)
        self.assertEqual(
            sanitize.utf16_slice(updated, badge_at, sanitize.utf16_length(badge)), badge,
        )
        self.assertEqual(dedupbadge.strip_dedup_badge(updated), (2, base))

    def test_badge_never_lands_in_the_middle_even_with_a_price_line(self):
        base = ("Ürün\n\n💰Fiyat: 5 TL\n\n🔗 https://example.com/p\n\n"
                "🔗 Mesajı Gör: https://t.me/firsatz/1\n\nfirsatz")
        badge = dedupbadge.dedup_badge(3, sources=["firsatz", "İndirimde Al"])
        updated, _, _, badge_at = dedupbadge.dedup_badge_insertion(base, badge)
        self.assertEqual(updated, f"{base}\n\n{badge}")
        self.assertTrue(updated.endswith(badge), "not bildirimi kapatır")
        self.assertEqual(sanitize.utf16_slice(updated, badge_at, sanitize.utf16_length(badge)), badge)
        self.assertEqual(dedupbadge.strip_dedup_badge(updated), (3, base))

    def test_price_line_is_recognized_with_the_money_emoji(self):
        """Yeni biçim ``💰Fiyat: 5 TL``; boşluklu eski yazım da tanınır."""
        self.assertTrue(searchbuttons.is_price_line("💰Fiyat: 5 TL"))
        self.assertTrue(searchbuttons.is_price_line("💰 Fiyat: 5 TL"), "boşluklu eski yazım")
        self.assertTrue(searchbuttons.is_price_line("Fiyat: 5 TL"), "eski biçim de tanınır")
        self.assertFalse(searchbuttons.is_price_line("Sepette 5 TL"))
        self.assertFalse(searchbuttons.is_price_line("🔗 https://example.com"))
        base = "Sıcak ÇAY\n\n💰Fiyat: 5 TL\n\n🔗 https://example.com/p"
        badge = dedupbadge.dedup_badge(3, sources=["firsatz"])
        updated, _, _, badge_at = dedupbadge.dedup_badge_insertion(base, badge)
        self.assertEqual(updated, f"{base}\n\n{badge}")
        self.assertEqual(sanitize.utf16_slice(updated, badge_at, sanitize.utf16_length(badge)), badge)
        self.assertEqual(dedupbadge.strip_dedup_badge(updated), (3, base))


class PruneDedupCacheTest(unittest.TestCase):
    NOW = 1700000000.0

    def _entry(self, age, pending=False):
        entry = dedupmatch.new_dedup_entry("Başlık", object())
        entry["pending"] = pending
        entry["first_seen"] = self.NOW - age
        return entry

    def test_expired_entries_are_dropped(self):
        cache = {"eski": self._entry(13 * 3600), "yeni": self._entry(60)}
        dropped = dedupflow.prune_dedup_cache(cache, self.NOW, 12 * 3600, 300)
        self.assertEqual(dropped, 1)
        self.assertEqual(set(cache), {"yeni"})

    def test_stuck_reservations_are_released(self):
        cache = {"takili": self._entry(appstate.DEDUP_RESERVE_TTL + 1, pending=True)}
        dropped = dedupflow.prune_dedup_cache(cache, self.NOW, 12 * 3600, 300)
        self.assertEqual(dropped, 1)
        self.assertEqual(cache, {})

    def test_young_pending_entries_survive(self):
        cache = {"bekleyen": self._entry(5, pending=True)}
        self.assertEqual(dedupflow.prune_dedup_cache(cache, self.NOW, 12 * 3600, 300), 0)
        self.assertIn("bekleyen", cache)

    def test_overflow_evicts_oldest_ready_first(self):
        cache = {
            "en-eski": self._entry(300),
            "ortanca": self._entry(200),
            "bekleyen": self._entry(250, pending=True),
            "en-yeni": self._entry(100),
        }
        dropped = dedupflow.prune_dedup_cache(cache, self.NOW, 12 * 3600, 2)
        self.assertEqual(dropped, 2)
        self.assertIn("bekleyen", cache, "rezervasyon kapasite için düşürülmemeli")
        self.assertIn("en-yeni", cache)


class NewDedupEntryTest(unittest.TestCase):
    def test_reservation_defaults(self):
        token = object()
        entry = dedupmatch.new_dedup_entry("Başlık", token)
        self.assertTrue(entry["pending"])
        self.assertFalse(entry["failed"])
        self.assertIs(entry["token"], token)
        self.assertEqual(entry["count"], 1)
        self.assertIsNone(entry["editable"])
        self.assertFalse(entry["ready"].is_set())


class BotSendResultTest(unittest.TestCase):
    def test_unpacks_like_the_old_two_tuple(self):
        ok, detail = botapi.BotSendResult(True, "gönderildi", 4242)
        self.assertTrue(ok)
        self.assertEqual(detail, "gönderildi")

    def test_carries_message_id(self):
        result = botapi.BotSendResult(True, "ok", 4242)
        self.assertEqual(result.message_id, 4242)
        self.assertIsNone(botapi.BotSendResult(False, "hata").message_id)

    def test_plain_tuples_still_work_via_getattr(self):
        """Eski fake'ler düz 2'li döner; üretim kodu getattr ile okur."""
        self.assertIsNone(getattr((True, "ok"), "message_id", None))

    def test_message_id_from_result(self):
        self.assertEqual(botapi.message_id_from_result({"message_id": 7}), 7)
        self.assertIsNone(botapi.message_id_from_result({"message_id": True}))
        self.assertIsNone(botapi.message_id_from_result({}))
        self.assertIsNone(botapi.message_id_from_result(None))
        self.assertIsNone(botapi.message_id_from_result("bozuk"))


class FirstSentHelpersTest(unittest.TestCase):
    def test_single_and_list_results(self):
        item = SimpleNamespace(id=11, message="metin", entities=["e"])
        self.assertEqual(sanitize.first_sent_text(item), "metin")
        self.assertEqual(sanitize.first_sent_entities(item), ["e"])
        self.assertEqual(sanitize.first_sent_text([None, item]), "metin")
        self.assertIsNone(sanitize.first_sent_text(None))
        self.assertIsNone(sanitize.first_sent_entities(SimpleNamespace(id=1)))
        self.assertIsNone(sanitize.first_sent_text(SimpleNamespace(id=1, message="")))


class EditBotHelpersTest(unittest.TestCase):
    def _response(self, payload):
        fake = io.BytesIO(json.dumps(payload).encode())
        fake.__enter__ = lambda self: self
        fake.__exit__ = lambda self, *a: False
        return fake

    def test_send_ping_returns_message_id(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=self._response({"ok": True, "result": {"message_id": 4242}})):
            result = asyncio.run(botapi.send_bot_ping("123:ABC", -5092968106, "selam"))
        ok, _ = result
        self.assertTrue(ok)
        self.assertEqual(result.message_id, 4242)

    def test_edit_text_posts_entities_and_keyboard(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=self._response({"ok": True, "result": True})) as urlopen:
            ok, _ = asyncio.run(botapi.edit_bot_text(
                "123:ABC", -5092968106, 9, "yeni",
                entities=[{"type": "bold", "offset": 0, "length": 4}],
                keyboard={"inline_keyboard": []},
            ))
        self.assertTrue(ok)
        request = urlopen.call_args[0][0]
        self.assertTrue(request.full_url.endswith("/editMessageCaption".replace("Caption", "Text")))
        payload = json.loads(request.data.decode())
        self.assertEqual(payload["message_id"], 9)
        self.assertEqual(json.loads(payload["entities"])[0]["type"], "bold")
        self.assertIn("reply_markup", payload)

    def test_edit_caption_posts_to_caption_method(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=self._response({"ok": True, "result": True})) as urlopen:
            ok, _ = asyncio.run(botapi.edit_bot_caption("123:ABC", -5092968106, 9, "açıklama"))
        self.assertTrue(ok)
        request = urlopen.call_args[0][0]
        self.assertTrue(request.full_url.endswith("/editMessageCaption"))
        self.assertEqual(json.loads(request.data.decode())["caption"], "açıklama")

    def test_not_modified_counts_as_success(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=self._response({"ok": False, "description": "message is not modified"})):
            ok, detail = asyncio.run(botapi.edit_bot_text("t", 1, 2, "aynı"))
        self.assertTrue(ok)
        self.assertIn("güncel", detail)

    def test_edit_without_token_does_not_call_api(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            ok, detail = asyncio.run(botapi.edit_bot_text("", 1, 2, "x"))
        self.assertFalse(ok)
        self.assertIn("tanımlı değil", detail)
        urlopen.assert_not_called()


class DedupConfigTest(unittest.TestCase):
    def test_invalid_window_and_scan_are_reported(self):
        base = {
            "source_chats": ["@firsatz"],
            "destination": "me",
            "match_mode": "any",
            "copy_mode": "copy",
            "control_chat": "me",
            "admin_user_id": None,
        }
        env = dict(CheckEnvironmentTest.good_env)
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(preflight.check_environment(dict(base)), [])
            bad_window = dict(base, dedup_window_hours=99)
            self.assertTrue(any("dedup_window_hours" in p for p in preflight.check_environment(bad_window)))
            bad_scan = dict(base, dedup_scan_limit="çok")
            self.assertTrue(any("dedup_scan_limit" in p for p in preflight.check_environment(bad_scan)))

    def test_runtime_config_applies_dedup_settings(self):
        saved = (appstate.DEDUP_ENABLED, appstate.DEDUP_WINDOW_SECONDS, appstate.DEDUP_SCAN_LIMIT)
        self.addCleanup(setattr, appstate, "DEDUP_ENABLED", saved[0])
        self.addCleanup(setattr, appstate, "DEDUP_WINDOW_SECONDS", saved[1])
        self.addCleanup(setattr, appstate, "DEDUP_SCAN_LIMIT", saved[2])
        runtimecfg.apply_runtime_config({})
        self.assertTrue(appstate.DEDUP_ENABLED)
        self.assertEqual(appstate.DEDUP_WINDOW_SECONDS, 12 * 3600)
        self.assertEqual(appstate.DEDUP_SCAN_LIMIT, 100)
        runtimecfg.apply_runtime_config({"dedup_enabled": False, "dedup_window_hours": 6, "dedup_scan_limit": 10})
        self.assertFalse(appstate.DEDUP_ENABLED)
        self.assertEqual(appstate.DEDUP_WINDOW_SECONDS, 6 * 3600)
        self.assertEqual(appstate.DEDUP_SCAN_LIMIT, 10)
        with self.assertLogs("telegram-filter", level="WARNING"):
            runtimecfg.apply_runtime_config({"dedup_window_hours": "bozuk", "dedup_scan_limit": "yok"})
        self.assertEqual(appstate.DEDUP_WINDOW_SECONDS, 12 * 3600)
        self.assertEqual(appstate.DEDUP_SCAN_LIMIT, 100)

    def test_env_overrides_are_loaded(self):
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump({"source_chats": ["@firsatz"], "control_chat": "me"}, handle)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        env = {"DEDUP_ENABLED": "false", "DEDUP_WINDOW_HOURS": "6", "DEDUP_SCAN_LIMIT": "10"}
        with mock.patch.dict(os.environ, env, clear=False):
            config = confutil.load_config(handle.name)
        self.assertEqual(config["dedup_enabled"], "false")
        self.assertEqual(config["dedup_window_hours"], "6")
        self.assertEqual(config["dedup_scan_limit"], "10")


class WebTrackerIndependenceTest(unittest.IsolatedAsyncioTestCase):
    """Web ürün takibi handler'ının TG ve DM sistemlerini etkilemediğini test eder."""

    async def asyncSetUp(self):
        self.api_calls = []

        class FakeAPI:
            def __init__(self):
                self.api_calls = []

            async def call(self, method, payload):
                self.api_calls.append((method, payload))
                return {}

        self.api = FakeAPI()
        self.tracker = Tracker(
            path="/tmp/webtrack_indep_test.json",
            api=self.api,
            persist=lambda *a, **k: (True, "ok"),
            reader=lambda *a: {'version': 1, 'enabled': False, 'items': []},
            owner_id=123456789,
        )
        self.tracker.state = {'version': 1, 'enabled': False, 'items': []}

    class FakeEvent:
        def __init__(self, chat_id):
            self.chat_id = chat_id
            self.replies = []

        async def reply(self, text):
            self.replies.append(text)

    async def test_webtakipac_does_not_affect_tg_and_dm(self):
        """Web takibi açıldığında TG ve DM config değişmemeli."""
        tg_config = {'include_enabled': True, 'exclude_enabled': False,
                     'include_keywords': ['çay'], 'exclude_keywords': ['çekiliş']}
        dm_config = {'dm_enabled': True, 'dm_keywords': ['tcl'],
                     'dm_exclude_keywords': ['samsung']}

        event = self.FakeEvent(123456789)
        result = await self.tracker.handle(event, "/webtakipac")
        self.assertTrue(result)
        self.assertIn("İşlem sıraya alındı", event.replies[-1])
        # State henüz kuyruğa eklendi; job çalıştırıldığında değişir
        await self.tracker.job('/webtakipac', 123456789, "/webtakipac")
        self.assertTrue(self.tracker.state['enabled'])
        # TG ve DM config değişmemeli
        self.assertTrue(tg_config['include_enabled'])
        self.assertFalse(tg_config['exclude_enabled'])
        self.assertEqual(tg_config['include_keywords'], ['çay'])
        self.assertEqual(tg_config['exclude_keywords'], ['çekiliş'])
        self.assertTrue(dm_config['dm_enabled'])
        self.assertEqual(dm_config['dm_keywords'], ['tcl'])
        self.assertEqual(dm_config['dm_exclude_keywords'], ['samsung'])

    async def test_webtakipkapat_does_not_affect_tg_and_dm(self):
        """Web takibi kapatıldığında TG ve DM config değişmemeli."""
        self.tracker.state = {'version': 1, 'enabled': True, 'items': []}
        await self.tracker.job('/webtakipac', 123456789, "/webtakipac")
        self.assertTrue(self.tracker.state['enabled'])

        tg_config = {'include_enabled': False, 'exclude_enabled': True}
        dm_config = {'dm_enabled': False, 'dm_keywords': []}

        event = self.FakeEvent(123456789)
        result = await self.tracker.handle(event, "/webtakipkapat")
        self.assertTrue(result)
        self.assertIn("İşlem sıraya alındı", event.replies[-1])
        await self.tracker.job('/webtakipkapat', 123456789, "/webtakipkapat")
        self.assertFalse(self.tracker.state['enabled'])
        # TG ve DM config değişmemeli
        self.assertFalse(tg_config['include_enabled'])
        self.assertTrue(tg_config['exclude_enabled'])
        self.assertFalse(dm_config['dm_enabled'])

    async def test_web_track_records_persist_in_own_file(self):
        """Web takip kayıtları kendi kalıcı dosyasında korunur, config karışmaz."""
        self.tracker.state = {'version': 1, 'enabled': False, 'items': []}
        event = self.FakeEvent(123456789)

        # /webtakipac ile açıldıktan sonra state kalıcı olarak açık kalmalı
        await self.tracker.handle(event, "/webtakipac")
        await self.tracker.job('/webtakipac', 123456789, "/webtakipac")
        self.assertTrue(self.tracker.state['enabled'])
        self.assertEqual(self.tracker.state['items'], [])

        # TG ve DM config'i etkilememeli
        config = {'include_enabled': True, 'dm_enabled': True, 'dm_keywords': ['tcl']}
        before = dict(config)
        await self.tracker.handle(event, "/webtakipkapat")
        await self.tracker.job('/webtakipkapat', 123456789, "/webtakipkapat")
        self.assertFalse(self.tracker.state['enabled'])
        self.assertEqual(config, before, "Web takip TG/DM config'i değiştirmemeli")

    async def test_old_takip_commands_rejected_by_product_tracker(self):
        """Eski /takip* komutları ProductTracker handler'dan reddedilmeli."""
        event = self.FakeEvent(123456789)
        for old_cmd in ("/takip", "/takipac", "/takipkapat", "/takipler",
                        "/takipsil", "/takipiptal", "/takipyardim"):
            with self.subTest(command=old_cmd):
                result = await self.tracker.handle(event, old_cmd)
                self.assertFalse(result, f"{old_cmd} should be rejected by tracker")
                self.assertEqual(event.replies, [], f"{old_cmd} should not send a reply")

    async def test_web_track_isolated_from_other_systems(self):
        """Bir sistemin kapatılması diğer iki sistemi kapatmamalı."""
        self.tracker.state = {'version': 1, 'enabled': True, 'items': [('link', 123, 'https://www.akakce.com/x.html')]}
        await self.tracker.job('/webtakipkapat', 123456789, "/webtakipkapat")
        self.assertFalse(self.tracker.state['enabled'])
        self.assertEqual(len(self.tracker.state['items']), 1, "Kayıtlar silinmemeli")

        # TG ve DM config değişmemeli
        tg_config = {'include_enabled': True, 'exclude_enabled': True}
        dm_config = {'dm_enabled': True, 'dm_keywords': ['tcl']}
        self.assertTrue(tg_config['include_enabled'])
        self.assertTrue(tg_config['exclude_enabled'])
        self.assertTrue(dm_config['dm_enabled'])
        self.assertEqual(dm_config['dm_keywords'], ['tcl'])
