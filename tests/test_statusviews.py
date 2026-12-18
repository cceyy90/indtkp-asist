"""Read-only status screens: authorization, pagination and truthful unknowns."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import appstate  # noqa: E402
import chatresolve  # noqa: E402
import commandmenu  # noqa: E402
import commandtext  # noqa: E402
import controlcmds  # noqa: E402
import product_tracker  # noqa: E402
import runtimecfg  # noqa: E402
import statusviews  # noqa: E402


class FakeQueue:
    def __init__(self, size=0):
        self.size = size

    def qsize(self):
        return self.size


class FakeRuntime:
    def __init__(self, config=None, *, tracker=None, private_offers=None):
        self.store = SimpleNamespace(config=config, path=Path("/tmp/config.json"))
        self.tracker = tracker
        self.private_offers = private_offers
        self.client = SimpleNamespace(is_connected=lambda: True)


class FakeCallback:
    def __init__(self, data, *, chat_id=-100, sender_id=10):
        self.data = data
        self.chat_id = chat_id
        self.sender_id = sender_id
        self.message_id = 901
        self.answers = []
        self.edits = []

    async def answer(self, text="", alert=False):
        self.answers.append((text, alert))

    async def edit(self, text, buttons=None):
        self.edits.append((text, buttons))


class StatusViewsTest(unittest.TestCase):
    APPSTATE_FIELDS = (
        "SOURCES", "SOURCE_IDS", "SOURCE_FAILURES", "SOURCE_RESOLUTION_READY",
        "DESTINATION_RESOLUTION_READY", "RUNTIME_CONFIG_READY", "DESTINATION",
        "DESTINATION_LABEL", "DESTINATION_ID", "FILTER_INCLUDE", "FILTER_EXCLUDE",
        "FILTER_MODE", "FILTER_INCLUDE_ENABLED", "FILTER_EXCLUDE_ENABLED",
        "DEDUP_ENABLED", "DEDUP_WINDOW_SECONDS", "SINGLE_MESSAGE", "FAST_NOTIFY",
        "DELIVERY_CHAIN", "SELF_ID", "ADMIN_IDS", "CONTROL_IDS",
    )

    def setUp(self):
        self.saved = {name: getattr(appstate, name) for name in self.APPSTATE_FIELDS}
        appstate.SOURCES = []
        appstate.SOURCE_IDS = set()
        appstate.SOURCE_FAILURES = []
        appstate.SOURCE_RESOLUTION_READY = True
        appstate.DESTINATION_RESOLUTION_READY = True
        appstate.RUNTIME_CONFIG_READY = True
        appstate.DESTINATION = -100900
        appstate.DESTINATION_LABEL = "Fırsat Grubu [-100900]"
        appstate.DESTINATION_ID = -100900
        appstate.FILTER_INCLUDE = ["soundbar"]
        appstate.FILTER_EXCLUDE = ["çekiliş"]
        appstate.FILTER_MODE = "any"
        appstate.FILTER_INCLUDE_ENABLED = True
        appstate.FILTER_EXCLUDE_ENABLED = True
        appstate.DEDUP_ENABLED = True
        appstate.DEDUP_WINDOW_SECONDS = 12 * 3600
        appstate.SINGLE_MESSAGE = True
        appstate.FAST_NOTIFY = False
        appstate.DELIVERY_CHAIN = ["account", "bot"]
        appstate.SELF_ID = 10
        appstate.ADMIN_IDS = {10}
        appstate.CONTROL_IDS = {-100}
        statusviews.clear_snapshots()

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(appstate, name, value)
        statusviews.clear_snapshots()

    def test_group_status_is_added_to_existing_tracking_menu_only(self):
        self.assertIn(commandtext.COMMAND_GROUP_STATUS, dict(commandtext.COMMAND_DESCRIPTIONS))
        self.assertIn(commandtext.COMMAND_GROUP_STATUS, commandmenu.PAGES["tracking-status"].commands)
        self.assertEqual(len(commandmenu.MAIN_CATEGORIES), 6)
        self.assertIn("/grupdurum", commandtext.HELP_TEXT)

    def test_entity_left_alone_is_not_independent_membership_evidence(self):
        unknown = {"membership_verified": False, "membership_joined": None}
        self.assertEqual(chatresolve._membership_evidence(SimpleNamespace(left=False)), unknown)
        self.assertEqual(chatresolve._membership_evidence(SimpleNamespace(left=True)), unknown)
        self.assertEqual(chatresolve._membership_evidence(SimpleNamespace()), unknown)
        self.assertEqual(
            chatresolve._membership_evidence(SimpleNamespace(left=False), independently_verified=True),
            {"membership_verified": True, "membership_joined": True},
        )

    @staticmethod
    def config(**overrides):
        result = {
            "source_chats": ["@resolved", "@unknown", "https://t.me/+secretInvite"],
            "include_keywords": ["soundbar", "televizyon"],
            "exclude_keywords": ["çekiliş"],
            "match_mode": "any",
            "dm_enabled": True,
            "dm_keywords": ["soundbar"],
            "dm_exclude_keywords": ["yenilenmiş"],
            "dm_price_max": ["100"],
            "dm_product_price_rules": ["telefon < 1000"],
        }
        result.update(overrides)
        return result

    def test_source_runtime_marks_membership_only_for_existing_invite_check_path(self):
        config = {
            "source_chats": ["@cached", "https://t.me/+Ab_C-12"],
            "source_chat_ids": {"@cached": -1001},
        }

        async def resolve(_client, value):
            peer_id = -1001 if value == -1001 else -1002
            return peer_id, f"Kaynak {peer_id}", SimpleNamespace(left=False, username=None)

        import asyncio
        with mock.patch.object(chatresolve, "resolve_chat", side_effect=resolve):
            asyncio.run(chatresolve.resolve_sources(object(), config, quiet=True))

        by_requested = {item["requested"]: item for item in appstate.SOURCES}
        self.assertFalse(by_requested["@cached"]["membership_verified"])
        self.assertIsNone(by_requested["@cached"]["membership_joined"])
        self.assertTrue(by_requested["https://t.me/+Ab_C-12"]["membership_verified"])
        self.assertTrue(by_requested["https://t.me/+Ab_C-12"]["membership_joined"])

    def test_group_snapshot_separates_resolution_from_membership_evidence(self):
        appstate.SOURCES = [
            {
                "id": -1001, "name": "Üye Kaynak", "requested": "@resolved",
                "membership_verified": True, "membership_joined": True,
                "joined": True,
            },
            {
                "id": -1002, "name": "Bilinmeyen Üyelik", "requested": "@unknown",
                "membership_verified": False, "membership_joined": None,
                "joined": True,
            },
        ]
        appstate.SOURCE_IDS = {-1001, -1002}
        appstate.SOURCE_FAILURES = [("https://t.me/+secretInvite", RuntimeError("private payload"))]
        rt = FakeRuntime(self.config())

        snapshot = statusviews.build_group_snapshot(rt, now=1000)
        overview, _ = statusviews.render_page(snapshot, "g", "overview", 0, now=1000)
        self.assertIn("Fırsat Grubu [-100900]", overview)
        self.assertIn("herhangi biri yeterli (any)", overview)
        self.assertIn("çözüldü", overview.casefold())
        self.assertNotIn("private payload", overview)

        page, pages = statusviews.render_page(snapshot, "g", "sources", 0, now=1000)
        self.assertEqual(pages, 1)
        self.assertIn("@resolved", page)
        self.assertIn("Çözümleme: ÇÖZÜLDÜ", page)
        self.assertIn("Üyelik: VAR", page)
        self.assertIn("Üyelik: DOĞRULANMADI", page)
        self.assertIn("Çözümleme: ÇÖZÜLEMEDİ", page)
        self.assertIn("RuntimeError", page)
        self.assertNotIn("secretInvite", page)
        self.assertNotIn("private payload", page)

    def test_runtime_config_readiness_flips_only_after_apply_finishes(self):
        state = SimpleNamespace()
        with mock.patch.object(runtimecfg, "appstate", state):
            runtimecfg.apply_runtime_config({"include_keywords": ["soundbar"]})
        self.assertTrue(state.RUNTIME_CONFIG_READY)

    def test_unready_runtime_values_are_unknown_not_default_zero_or_closed(self):
        appstate.SOURCE_RESOLUTION_READY = False
        appstate.DESTINATION_RESOLUTION_READY = False
        appstate.RUNTIME_CONFIG_READY = False
        rt = FakeRuntime(self.config(source_chats=["@one"]))

        snapshot = statusviews.build_group_snapshot(rt, now=1000)
        overview, _ = statusviews.render_page(snapshot, "g", "overview", 0, now=1000)
        sources, _ = statusviews.render_page(snapshot, "g", "sources", 0, now=1000)
        self.assertIn("Etkin hedef: BİLİNMİYOR", overview)
        self.assertIn("Kaynak çözümleme: BİLİNMİYOR", overview)
        self.assertNotIn("0 çözüldü", overview)
        self.assertIn("Dahili filtre: BİLİNMİYOR", overview)
        self.assertIn("Çözümleme: BİLİNMİYOR", sources)
        self.assertIn("Üyelik: DOĞRULANMADI", sources)

    def test_runtime_source_rows_survive_when_config_is_unavailable(self):
        appstate.SOURCE_RESOLUTION_READY = True
        appstate.SOURCES = [{
            "id": -1007, "name": "Runtime kaynak", "requested": "@runtime",
            "membership_verified": False, "membership_joined": None,
        }]
        snapshot = statusviews.build_group_snapshot(FakeRuntime(None), now=1000)
        page, pages = statusviews.render_page(snapshot, "g", "sources", 0, now=1000)
        self.assertEqual(pages, 1)
        self.assertIn("@runtime", page)
        self.assertIn("Üyelik: DOĞRULANMADI", page)

    def test_dm_summary_explains_or_and_dmharic_asymmetry_and_separates_metrics(self):
        tracker = SimpleNamespace(
            disabled_error=False,
            state={"enabled": True, "items": [{"url": "https://example.test/p", "title": "Ürün"}]},
            health={},
            started_at=900,
        )
        offers = SimpleNamespace(sent=2, failed=1, queue=FakeQueue(3), dropped=4)
        rt = FakeRuntime(self.config(), tracker=tracker, private_offers=offers)

        snapshot = statusviews.build_dm_snapshot(rt, now=1000)
        overview, _ = statusviews.render_page(snapshot, "d", "overview", 0, now=1000)
        metrics, _ = statusviews.render_page(snapshot, "d", "metrics", 0, now=1000)
        self.assertIn("OR birleşimi", overview)
        self.assertIn("dmharic yalnız dmdahil ve dmfiyat yollarını engeller", overview)
        self.assertIn("telefon < 1.000", overview)
        self.assertIn("dmfiyat", overview)
        self.assertIn("Ürün adı < fiyat", overview)
        self.assertIn("Tracker başlatıldı mı?: EVET", overview)
        self.assertIn("Takip dosyası", overview)
        self.assertIn("Takip açık mı?: AÇIK", overview)
        self.assertIn("Kayıtlı ürün: 1", overview)
        self.assertIn("Bu çalışmada henüz kontrol kaydı yok", overview)
        self.assertNotIn("gönderilen 2", overview)
        self.assertIn("Gönderilen: 2", metrics)
        self.assertIn("Başarısız: 1", metrics)
        self.assertIn("Kuyrukta: 3", metrics)
        self.assertIn("Taşma: 4", metrics)

    def test_akakce_unreadable_or_unavailable_values_are_not_reported_as_closed_or_zero(self):
        unreadable = SimpleNamespace(
            disabled_error=True,
            state={"enabled": False, "items": []},
            health={},
            started_at=900,
        )
        snapshot = statusviews.build_dm_snapshot(
            FakeRuntime(self.config(), tracker=unreadable), now=1000,
        )
        overview, _ = statusviews.render_page(snapshot, "d", "overview", 0, now=1000)
        self.assertIn("Takip dosyası: OKUNAMADI", overview)
        self.assertIn("Takip açık mı?: BİLİNMİYOR", overview)
        self.assertIn("Kayıtlı ürün: BİLİNMİYOR", overview)

        no_tracker = statusviews.build_dm_snapshot(FakeRuntime(self.config()), now=1000)
        unavailable, _ = statusviews.render_page(no_tracker, "d", "overview", 0, now=1000)
        self.assertIn("Tracker başlatıldı mı?: HAYIR", unavailable)
        self.assertIn("Takip dosyası: BİLİNMİYOR", unavailable)
        self.assertIn("Takip açık mı?: BİLİNMİYOR", unavailable)
        self.assertIn("Kayıtlı ürün: BİLİNMİYOR", unavailable)

    def test_empty_lists_are_known_zero_while_missing_config_is_unknown(self):
        empty = statusviews.build_dm_snapshot(FakeRuntime(self.config(dm_keywords=[])))
        empty_page, _ = statusviews.render_page(empty, "d", "include", 0)
        self.assertIn("0 kayıt", empty_page)
        self.assertIn("Liste boş", empty_page)

        unknown = statusviews.build_dm_snapshot(FakeRuntime(None))
        unknown_page, _ = statusviews.render_page(unknown, "d", "include", 0)
        self.assertIn("BİLİNMİYOR", unknown_page)
        self.assertNotIn("0 kayıt", unknown_page)

    def test_full_lists_are_paginated_without_silent_truncation(self):
        values = [f"filtre-{index:02d}" for index in range(19)]
        snapshot = statusviews.build_dm_snapshot(FakeRuntime(self.config(dm_keywords=values)))
        first, pages = statusviews.render_page(snapshot, "d", "include", 0)
        self.assertGreater(pages, 1)
        self.assertIn("19 kayıt", first)
        joined = "\n".join(
            statusviews.render_page(snapshot, "d", "include", page)[0]
            for page in range(pages)
        )
        for value in values:
            self.assertIn(value, joined)
        self.assertLessEqual(statusviews.utf16_length(first), statusviews.MAX_PAGE_UTF16)

    def test_long_list_record_is_split_across_pages_not_cut_off(self):
        long_value = "başlangıç-" + ("🟦" * 2400) + "-son"
        snapshot = statusviews.build_dm_snapshot(FakeRuntime(self.config(dm_keywords=[long_value])))
        _, pages = statusviews.render_page(snapshot, "d", "include", 0)
        rendered = "\n".join(
            statusviews.render_page(snapshot, "d", "include", page)[0]
            for page in range(pages)
        )
        self.assertIn("başlangıç-", rendered)
        self.assertIn("-son", rendered)
        for page in range(pages):
            text, _ = statusviews.render_page(snapshot, "d", "include", page)
            self.assertLessEqual(statusviews.utf16_length(text), statusviews.MAX_PAGE_UTF16)

    def test_price_threshold_records_are_paginated_without_changing_first_rule_semantics(self):
        values = [str(100 + index) for index in range(19)]
        snapshot = statusviews.build_dm_snapshot(FakeRuntime(self.config(dm_price_max=values)))
        self.assertIn("price", statusviews.LIST_SECTIONS)
        first, pages = statusviews.render_page(snapshot, "d", "price", 0)
        self.assertGreater(pages, 1)
        self.assertIn("19 kayıt", first)
        joined = "\n".join(
            statusviews.render_page(snapshot, "d", "price", page)[0]
            for page in range(pages)
        )
        for value in values:
            self.assertIn(value, joined)
        overview, _ = statusviews.render_page(snapshot, "d", "overview", 0)
        self.assertIn("100 TL", overview)  # decision engine still uses its first configured value

    def test_overviews_remain_within_utf16_limits_for_unusually_long_records(self):
        long_value = "🧩" * 2400
        dm_snapshot = statusviews.build_dm_snapshot(FakeRuntime(self.config(
            dm_keywords=[long_value] * 8,
            dm_exclude_keywords=[long_value] * 8,
            dm_product_price_rules=[f"{long_value} < 100"] * 8,
        )))
        dm_overview, _ = statusviews.render_page(dm_snapshot, "d", "overview", 0)
        self.assertLessEqual(statusviews.utf16_length(dm_overview), statusviews.MAX_PAGE_UTF16)

        appstate.SOURCES = [{
            "id": -1001, "name": long_value, "requested": long_value,
            "membership_verified": False, "membership_joined": None,
        }]
        group_snapshot = statusviews.build_group_snapshot(FakeRuntime(self.config(
            source_chats=[long_value],
            include_keywords=[long_value],
            exclude_keywords=[long_value],
        )))
        group_overview, _ = statusviews.render_page(group_snapshot, "g", "overview", 0)
        self.assertLessEqual(statusviews.utf16_length(group_overview), statusviews.MAX_PAGE_UTF16)

    def test_callback_data_is_bounded_and_navigation_has_home_and_pages(self):
        data = statusviews.make_status_callback("Ab12cd34", "g", "sources", 3)
        self.assertLessEqual(len(data.encode("utf-8")), 64)
        parsed = statusviews.parse_status_callback(data.encode("utf-8"))
        self.assertEqual((parsed.snapshot_id, parsed.domain, parsed.section, parsed.page),
                         ("Ab12cd34", "g", "sources", 3))
        with self.assertRaises(ValueError):
            statusviews.make_status_callback("x" * 80, "g", "sources", 0)
        self.assertIsNone(statusviews.parse_status_callback("cmdmenu:status:bad:g:secret"))

        buttons = statusviews.status_keyboard("Ab12cd34", "g", "sources", 1, 3)
        flat = [button for row in buttons for button in row]
        self.assertTrue(any(button.text == "◀ Geri" for button in flat))
        self.assertTrue(any(button.text == "İleri ▶" for button in flat))
        self.assertTrue(any(button.data == "cmdmenu:page:home" for button in flat))
        self.assertTrue(all(len(button.data.encode("utf-8")) <= 64 for button in flat))

    def test_snapshot_is_bound_to_sender_chat_and_uses_one_frozen_copy(self):
        rt = FakeRuntime(self.config(dm_keywords=["ilk değer"]))
        snapshot_id = statusviews.create_snapshot(rt, "d", chat_id=10, sender_id=10, now=100)
        rt.store.config["dm_keywords"][:] = ["sonraki değer"]

        snapshot = statusviews.get_snapshot(snapshot_id, "d", chat_id=10, sender_id=10, now=101)
        text, _ = statusviews.render_page(snapshot, "d", "include", 0, now=101)
        self.assertIn("ilk değer", text)
        self.assertNotIn("sonraki değer", text)
        self.assertIsNone(statusviews.get_snapshot(snapshot_id, "d", chat_id=-100, sender_id=10, now=101))
        self.assertIsNone(statusviews.get_snapshot(snapshot_id, "d", chat_id=10, sender_id=11, now=101))
        self.assertIsNone(statusviews.get_snapshot(
            snapshot_id, "d", chat_id=10, sender_id=10,
            now=101 + statusviews.SNAPSHOT_TTL_SECONDS + 1,
        ))

    def test_group_status_command_routes_to_a_button_backed_read_only_reply(self):
        rt = FakeRuntime(self.config())
        event = SimpleNamespace(raw_text="/grupdurum", chat_id=-100, sender_id=10, id=777)
        reply = mock.AsyncMock()

        import asyncio
        with mock.patch.object(controlcmds, "is_control_event", return_value=True), \
                mock.patch.object(controlcmds, "is_admin_event", return_value=True), \
                mock.patch.object(controlcmds, "control_reply", reply):
            asyncio.run(controlcmds.on_control_message(rt, event))

        reply.assert_awaited_once()
        args, kwargs = reply.await_args
        self.assertIs(args[0], rt)
        self.assertIs(args[1], event)
        self.assertIn("GRUP AKIŞI", args[2])
        self.assertIsNotNone(kwargs.get("buttons"))

    def test_group_status_callback_reuses_authorization_and_edits_in_place(self):
        appstate.ADMIN_IDS = {10}
        appstate.CONTROL_IDS = {-100}
        rt = FakeRuntime(self.config())
        snapshot_id = statusviews.create_snapshot(rt, "g", chat_id=-100, sender_id=10)
        event = FakeCallback(
            statusviews.make_status_callback(snapshot_id, "g", "overview"),
            chat_id=-100, sender_id=10,
        )

        async def run():
            await controlcmds.handle_command_menu_callback(rt, event)

        import asyncio
        asyncio.run(run())
        self.assertEqual(len(event.edits), 1)
        self.assertIn("GRUP AKIŞI", event.edits[0][0])
        self.assertEqual(len(event.answers), 1)

    def test_dm_status_callback_is_not_available_to_group_admins(self):
        appstate.ADMIN_IDS = {10, 20}
        appstate.SELF_ID = 10
        appstate.CONTROL_IDS = {-100}
        rt = FakeRuntime(self.config())
        snapshot_id = statusviews.create_snapshot(rt, "d", chat_id=10, sender_id=10, now=100)
        event = FakeCallback(
            statusviews.make_status_callback(snapshot_id, "d", "overview"),
            chat_id=-100, sender_id=20,
        )

        async def run():
            await controlcmds.handle_command_menu_callback(rt, event)

        import asyncio
        asyncio.run(run())
        self.assertFalse(event.edits)
        self.assertTrue(event.answers)
        self.assertTrue(event.answers[-1][1])

    def test_private_status_callback_edits_existing_message_and_checks_owner(self):
        class FakeAPI:
            def __init__(self):
                self.calls = []

            async def call(self, method, payload):
                self.calls.append((method, payload))
                return {"message_id": 902}

        appstate.SELF_ID = 10
        appstate.ADMIN_IDS = {10, 20}
        rt = FakeRuntime(self.config())
        api = FakeAPI()
        rt.private_api = api
        snapshot_id = statusviews.create_snapshot(rt, "d", chat_id=10, sender_id=10)
        data = statusviews.make_status_callback(snapshot_id, "d", "overview")
        callback = {
            "data": data,
            "from": {"id": 10},
            "message": {"chat": {"id": 10, "type": "private"}, "message_id": 901},
        }

        import asyncio
        asyncio.run(controlcmds.handle_private_command_menu_callback(rt, callback))
        self.assertEqual([method for method, _ in api.calls], ["editMessageText"])
        self.assertIn("KİŞİSEL DM FİLTRELERİ", api.calls[0][1]["text"])

        api.calls.clear()
        callback["from"] = {"id": 20}
        callback["message"]["chat"]["id"] = 20
        asyncio.run(controlcmds.handle_private_command_menu_callback(rt, callback))
        self.assertFalse(api.calls)

    def test_product_tracker_exposes_exact_load_outcome_for_status_only(self):
        def persist(*_args):
            return True, "ok"

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "product_watches.json"
            missing = product_tracker.ProductTracker(path, object(), persist)
            self.assertEqual(missing.state_load_status, "missing")
            self.assertFalse(missing.disabled_error)
            self.assertFalse(missing.state["enabled"])
            self.assertEqual(missing.state["items"], [])
            missing_view = statusviews.build_dm_snapshot(
                FakeRuntime(self.config(), tracker=missing), now=1000,
            )
            missing_overview, _ = statusviews.render_page(missing_view, "d", "overview", 0)
            self.assertIn("Takip dosyası: YOK", missing_overview)
            self.assertIn("Takip açık mı?: BİLİNMİYOR", missing_overview)
            self.assertIn("Kayıtlı ürün: BİLİNMİYOR", missing_overview)
            self.assertNotIn("0 ürün", missing_overview)

            path.write_text(json.dumps({"version": 1, "enabled": True, "items": []}), encoding="utf-8")
            loaded = product_tracker.ProductTracker(path, object(), persist)
            self.assertEqual(loaded.state_load_status, "loaded")
            self.assertTrue(loaded.state["enabled"])
            self.assertFalse(loaded.disabled_error)
            loaded_view = statusviews.build_dm_snapshot(
                FakeRuntime(self.config(), tracker=loaded), now=1000,
            )
            loaded_overview, _ = statusviews.render_page(loaded_view, "d", "overview", 0)
            self.assertIn("Takip açık mı?: AÇIK", loaded_overview)
            self.assertIn("Kayıtlı ürün: 0", loaded_overview)

            path.write_text("{not json", encoding="utf-8")
            unreadable = product_tracker.ProductTracker(path, object(), persist)
            self.assertEqual(unreadable.state_load_status, "unreadable")
            self.assertTrue(unreadable.disabled_error)


if __name__ == "__main__":
    unittest.main()
