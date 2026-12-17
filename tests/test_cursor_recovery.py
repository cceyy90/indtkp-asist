"""Cursor recovery — tek cursor/grup, RAM-only, manuel /restart persist, 1800s, dedup korunması."""

import asyncio
import datetime
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import bot  # noqa: E402
import pollcursor  # noqa: E402
import gitops  # noqa: E402
import appstate  # noqa: E402
import test_integration as ti  # noqa: E402
from telethon import utils  # noqa: E402
from telethon.tl import types  # noqa: E402


class CursorMechanismTest(unittest.TestCase):
    def setUp(self):
        ti.reset_state()
        appstate.CURSOR_RAM.clear()
        self.addCleanup(lambda: (appstate.CURSOR_RAM.clear(), ti.reset_state()))

    def test_single_cursor_per_group(self):
        pollcursor._cursor_ensure(-1001)["cursor"] = 100
        pollcursor._cursor_mark_pending(-1001, 101)
        pollcursor._cursor_mark_pending(-1002, 50)
        self.assertEqual(len(appstate.CURSOR_RAM), 2)
        self.assertEqual(appstate.CURSOR_RAM[-1001]["cursor"], 100)
        self.assertIn(101, appstate.CURSOR_RAM[-1001]["pending"])

    def test_cursor_advances_only_contiguously(self):
        cid = -1001
        pollcursor._cursor_ensure(cid)["cursor"] = 1520
        # 1521 success
        pollcursor._cursor_mark_pending(cid, 1521)
        pollcursor._cursor_mark_success(cid, 1521)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 1521)
        # 1522 fail
        pollcursor._cursor_mark_pending(cid, 1522)
        pollcursor._cursor_mark_failed(cid, 1522)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 1521)
        # 1523 success but gap at 1522 → cursor stays 1521
        pollcursor._cursor_mark_pending(cid, 1523)
        pollcursor._cursor_mark_success(cid, 1523)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 1521)
        self.assertIn(1523, appstate.CURSOR_RAM[cid]["completed"])
        # 1522 now success → both advance to 1523
        pollcursor._cursor_mark_pending(cid, 1522)
        pollcursor._cursor_mark_success(cid, 1522)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 1523)

    def test_pending_blocks_advance(self):
        cid = -1002
        pollcursor._cursor_ensure(cid)["cursor"] = 10
        pollcursor._cursor_mark_pending(cid, 11)
        pollcursor._cursor_mark_pending(cid, 12)
        # 12 completes before 11 → still blocked
        pollcursor._cursor_mark_success(cid, 12)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 10)
        pollcursor._cursor_mark_success(cid, 11)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 12)

    def test_load_and_collect(self):
        config = {"source_cursors": {"-1001": 1521, "-1002": 870}}
        pollcursor.cursor_load_from_config(config)
        self.assertEqual(appstate.CURSOR_RAM[-1001]["cursor"], 1521)
        collected = pollcursor.cursor_collect_for_persist()
        self.assertEqual(collected, {"-1001": 1521, "-1002": 870})

    def test_uninitialized_live_cursor_is_not_persisted(self):
        appstate.CURSOR_RAM[-1001] = {"cursor": 0, "pending": {17}, "completed": set(),
                                 "failed": set(), "failed_at": {}, "initialized": False}
        pollcursor._cursor_ensure(-1002)["cursor"] = 44
        self.assertEqual(pollcursor.cursor_collect_for_persist(), {"-1002": 44},
                         "ilk live ID tek başına restart cursor'ı olarak kaydedilmemeli")

    def test_fast_poll_backfill_age_is_fifteen_minutes(self):
        # Kopukluk sonrası geriye tarama penceresi 15 dk (eskiden 30 dk; yedek imleç eskiyse
        # saatlerce önceki mesajlar yığılıyordu).
        self.assertEqual(appstate.FAST_POLL_BACKFILL_MAX_AGE, 900.0)

    def test_loaded_cursor_is_marked_for_age_check(self):
        pollcursor.cursor_load_from_config({"source_cursors": {"-1001": 42}})
        entry = appstate.CURSOR_RAM[-1001]
        self.assertEqual(entry["cursor"], 42)
        self.assertTrue(entry["resume_check"], "önceki oturumdan kalan imleç ilk taramada yaş sınırından geçmeli")
        self.assertNotIn("resume_check", pollcursor._cursor_ensure(-2002))


class CursorIntegrationTest(ti.MainHarness, unittest.TestCase):
    def setUp(self):
        ti.reset_state()
        appstate.CURSOR_RAM.clear()
        self.addCleanup(lambda: (appstate.CURSOR_RAM.clear(), ti.reset_state()))

    def test_bootstrap_no_replay(self):
        """İlk kurulumda yalnızca sınırlı/yaş filtreli geçmiş okunur; eski ileti gönderilmez."""
        async def get_input_entity(client_self, chat_id):
            return types.InputPeerChannel(channel_id=abs(chat_id) % 10**10, access_hash=1)
        async def call(client_self, request):
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            peer = utils.get_peer(chat_id)
            return SimpleNamespace(dialogs=[SimpleNamespace(peer=peer, top_message=10)])
        fetches = []
        async def get_messages(client_self, peer, min_id=0, limit=None, max_id=0, reverse=False):
            fetches.append((min_id, limit, max_id, reverse))
            return []
        async def run_until_disconnected(client_self):
            await asyncio.sleep(1.2)
        config = self._write_config(fast_poll=True, fast_poll_seconds=1)
        self.addCleanup(os.unlink, config)
        with mock.patch.object(ti.FakeClient, "get_input_entity", get_input_entity, create=True), \
             mock.patch.object(ti.FakeClient, "__call__", call, create=True), \
             mock.patch.object(ti.FakeClient, "get_messages", get_messages, create=True), \
             mock.patch.object(ti.FakeClient, "_mb_entity_cache", SimpleNamespace(get=lambda *a, **k: None), create=True), \
             mock.patch.object(ti.FakeClient, "run_until_disconnected", run_until_disconnected):
            client = self._run_main(config)
        self.assertEqual(len(client.delivered), 0)
        self.assertEqual(fetches, [(0, appstate.FAST_POLL_BACKFILL_LIMIT, 11, False)])

    def test_cursor_based_recovery_delivers_after_bootstrap(self):
        """Cursor sonrası yeni mesajlar cursor’dan alınır, sayfalı."""
        polls = [0]
        async def get_input_entity(client_self, chat_id):
            return types.InputPeerChannel(channel_id=abs(chat_id) % 10**10, access_hash=1)
        async def call(client_self, request):
            polls[0] += 1
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            peer = utils.get_peer(chat_id)
            top = 10 if polls[0] == 1 else 13
            return SimpleNamespace(dialogs=[SimpleNamespace(peer=peer, top_message=top)])
        async def get_messages(client_self, peer, min_id=0, limit=None, max_id=0, reverse=False):
            # After bootstrap cur=10, second poll should fetch min_id=10 → 11,12,13
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            channel_id = utils.get_peer(chat_id).channel_id
            now = datetime.datetime.now(datetime.timezone.utc)
            if min_id == 10:
                return [types.Message(id=i, peer_id=types.PeerChannel(channel_id), post=True, date=now, message=f"çay ürün {i} 5 TL") for i in range(13,10,-1)]
            return []
        async def run_until_disconnected(client_self):
            await asyncio.sleep(3.5)
        config = self._write_config(fast_poll=True, fast_poll_seconds=1, dedup_enabled=False)
        self.addCleanup(os.unlink, config)
        with mock.patch.object(ti.FakeClient, "get_input_entity", get_input_entity, create=True), \
             mock.patch.object(ti.FakeClient, "__call__", call, create=True), \
             mock.patch.object(ti.FakeClient, "get_messages", get_messages, create=True), \
             mock.patch.object(ti.FakeClient, "_mb_entity_cache", SimpleNamespace(get=lambda *a, **k: None), create=True), \
             mock.patch.object(ti.FakeClient, "run_until_disconnected", run_until_disconnected):
            client = self._run_main(config)
        # Second poll delivers 3 (11,12,13) after bootstrap
        self.assertEqual(len(client.delivered), 3)


class CursorGapAndBloatTest(unittest.TestCase):
    def setUp(self):
        ti.reset_state()
        appstate.CURSOR_RAM.clear()
        self.addCleanup(lambda: (appstate.CURSOR_RAM.clear(), ti.reset_state()))

    def test_telegram_id_gap_skipped(self):
        """Silinmiş ID (1522 yok) — live tek başına atlamaz, cursor 1521’de kalır."""
        cid = -1001
        pollcursor._cursor_ensure(cid)["cursor"] = 1521
        pollcursor._cursor_mark_pending(cid, 1523)
        pollcursor._cursor_mark_success(cid, 1523)
        # poll onayı olmadan gap atlanmaz — güvenli davranış
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 1521)
        self.assertNotIn(1522, appstate.CURSOR_RAM[cid]["completed"])

    def test_failed_blocks_then_gap_timeout(self):
        cid = -1002
        pollcursor._cursor_ensure(cid)["cursor"] = 10
        pollcursor._cursor_mark_pending(cid, 11)
        pollcursor._cursor_mark_failed(cid, 11)
        pollcursor._cursor_mark_pending(cid, 12)
        pollcursor._cursor_mark_success(cid, 12)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 10)  # fail blokluyor
        # failed timeout yok — hatayı gizlemeden bloklar
        # poll retry ile failed tekrar denenir (fast_poll_loop)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 10)
        self.assertIn(11, appstate.CURSOR_RAM[cid]["failed"])
        self.assertIn(12, appstate.CURSOR_RAM[cid]["completed"])

    def test_completed_pruned_at_200(self):
        cid = -1003
        pollcursor._cursor_ensure(cid)["cursor"] = 1
        # 2 fail, 3..250 success → completed 248 birikir
        pollcursor._cursor_mark_pending(cid, 2)
        pollcursor._cursor_mark_failed(cid, 2)
        for i in range(3, 251):
            pollcursor._cursor_mark_pending(cid, i)
            pollcursor._cursor_mark_success(cid, i)
        # fail 2 blokluyor, completed 3..250 birikti → 248
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 1)
        self.assertGreater(len(appstate.CURSOR_RAM[cid]["completed"]), 200)
        # poll 2’nin silindiğini gösterince (failed’dan çıkar) cursor 250’ye ilerler
        appstate.CURSOR_RAM[cid]["failed"].discard(2)
        appstate.CURSOR_RAM[cid]["completed"].add(2)
        pollcursor._cursor_advance(cid)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 250)

    def test_completed_not_lost_behind_failed_on_prune(self):
        """101 fail, 102-400 done: budama 102-250'yi silmemeli; 101 düzelince 400'e ilerlemeli."""
        cid = -1004
        pollcursor._cursor_ensure(cid)["cursor"] = 100
        pollcursor._cursor_mark_pending(cid, 101)
        pollcursor._cursor_mark_failed(cid, 101)
        for i in range(102, 401):
            pollcursor._cursor_mark_pending(cid, i)
            pollcursor._cursor_mark_success(cid, i)
        # Cursor 100'de takılı, completed 102-400 birikti (299)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 100)
        self.assertIn(102, appstate.CURSOR_RAM[cid]["completed"])
        self.assertIn(250, appstate.CURSOR_RAM[cid]["completed"])
        self.assertIn(400, appstate.CURSOR_RAM[cid]["completed"])
        self.assertEqual(len(appstate.CURSOR_RAM[cid]["completed"]), 299)
        # Prune tetiklenmemeli — failed varken completed korunmalı
        # Manuel _cursor_advance çağrısı prune etmemeli
        pollcursor._cursor_advance(cid)
        self.assertIn(102, appstate.CURSOR_RAM[cid]["completed"], "failed varken completed silinmemeli")
        self.assertIn(250, appstate.CURSOR_RAM[cid]["completed"])
        # 101 düzelince cursor zinciri 400'e kadar ilerlemeli
        pollcursor._cursor_mark_pending(cid, 101)
        pollcursor._cursor_mark_success(cid, 101)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 400)
        self.assertEqual(len(appstate.CURSOR_RAM[cid]["completed"]), 0)

    def test_poll_gap_advances_completed_chain(self):
        """Poll 101'in silindiğini doğrulayınca 102,103 completed zinciri ilerlemeli."""
        cid = -1005
        pollcursor._cursor_ensure(cid)["cursor"] = 100
        # 102 ve 103 işlendi, completed içinde; 101 exact-ID sorgusu boş dönüyor
        pollcursor._cursor_mark_pending(cid, 102)
        pollcursor._cursor_mark_success(cid, 102)
        pollcursor._cursor_mark_pending(cid, 103)
        pollcursor._cursor_mark_success(cid, 103)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 100)
        self.assertIn(102, appstate.CURSOR_RAM[cid]["completed"])
        self.assertIn(103, appstate.CURSOR_RAM[cid]["completed"])
        # An empty point lookup is not terminal. Only the third successful empty
        # result records unavailable and permits the completed chain to advance.
        for attempt in range(1, pollcursor.GAP_EMPTY_RETRY_LIMIT + 1):
            self.assertEqual(pollcursor._cursor_note_gap_empty(cid, 101), attempt)
            if attempt < pollcursor.GAP_EMPTY_RETRY_LIMIT:
                self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 100)
                self.assertIn(102, appstate.CURSOR_RAM[cid]["completed"])
            else:
                pollcursor._cursor_mark_unavailable(cid, 101)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 103)
        self.assertEqual(len(appstate.CURSOR_RAM[cid]["completed"]), 0)

    def test_gap_that_appears_on_retry_is_processed_instead_of_marked_unavailable(self):
        cid = -1006
        pollcursor._cursor_ensure(cid)["cursor"] = 100
        for mid in (102, 103):
            pollcursor._cursor_mark_pending(cid, mid)
            pollcursor._cursor_mark_success(cid, mid)
        self.assertEqual(pollcursor._cursor_note_gap_empty(cid, 101), 1)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 100)
        # The next exact-ID query finds 101; clear its empty probe and process it.
        pollcursor._cursor_clear_gap_probe(cid, 101)
        pollcursor._cursor_mark_pending(cid, 101)
        pollcursor._cursor_mark_success(cid, 101)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 103)
        self.assertNotIn(101, appstate.CURSOR_RAM[cid]["unavailable"])


    def test_unverified_gap_with_mass_completed_not_pruned(self):
        """Cursor 100 stays until three empty exact-ID checks; then the completed 102-700 chain proceeds."""
        cid = -1007
        pollcursor._cursor_ensure(cid)["cursor"] = 100
        # 102-700 başarılı → 599 kayıt, eski koşulda budanırdı
        for i in range(102, 701):
            pollcursor._cursor_mark_pending(cid, i)
            pollcursor._cursor_mark_success(cid, i)
        self.assertEqual(len(appstate.CURSOR_RAM[cid]["completed"]), 599)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 100)
        # Budama olmamalı — kayıtlar korunmalı
        self.assertIn(102, appstate.CURSOR_RAM[cid]["completed"])
        self.assertIn(350, appstate.CURSOR_RAM[cid]["completed"])
        self.assertIn(700, appstate.CURSOR_RAM[cid]["completed"])
        # Three successful empty exact-ID checks are required before terminal
        # handling; the completed chain is retained until then.
        for attempt in range(1, pollcursor.GAP_EMPTY_RETRY_LIMIT + 1):
            self.assertEqual(pollcursor._cursor_note_gap_empty(cid, 101), attempt)
            if attempt < pollcursor.GAP_EMPTY_RETRY_LIMIT:
                pollcursor._cursor_advance(cid)
                self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 100)
                self.assertEqual(len(appstate.CURSOR_RAM[cid]["completed"]), 599)
            else:
                pollcursor._cursor_mark_unavailable(cid, 101)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 700,
                         "after three empty checks the completed chain may continue")
        self.assertEqual(len(appstate.CURSOR_RAM[cid]["completed"]), 0)


class PollGapChainBehaviorTest(ti.MainHarness, unittest.TestCase):
    """Poll gap sonrası completed zincirinin gerçek poll akışıyla ilerlediğini doğrular."""

    def setUp(self):
        ti.reset_state()
        appstate.CURSOR_RAM.clear()
        self.addCleanup(lambda: (appstate.CURSOR_RAM.clear(), ti.reset_state()))

    def test_unverified_gap_with_mass_completed_via_real_poll(self):
        """Cursor 100, 101 has repeated empty exact-ID checks, 102-700 done; terminal warning then advances the chain."""
        polls = [0]
        gap_lookups = []

        async def get_input_entity(client_self, chat_id):
            return types.InputPeerChannel(channel_id=abs(chat_id) % 10**10, access_hash=1)

        async def call(client_self, request):
            polls[0] += 1
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            peer = utils.get_peer(chat_id)
            top = 100 if polls[0] == 1 else 700
            return SimpleNamespace(dialogs=[SimpleNamespace(peer=peer, top_message=top)])

        async def get_messages(client_self, peer, min_id=0, limit=None, max_id=0, reverse=False, ids=None):
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            channel_id = utils.get_peer(chat_id).channel_id
            now = datetime.datetime.now(datetime.timezone.utc)
            if ids is not None:
                gap_lookups.extend(ids)
                return []  # Telegram point lookup has no accessible message for 101.
            if min_id == 100:
                # Respect the actual requested page size while verifying the leading gap.
                return [types.Message(id=i, peer_id=types.PeerChannel(channel_id), post=True,
                                      date=now, message=f"çay ürün {i} 5 TL")
                        for i in range(min_id + 2, min(701, min_id + int(limit or 30) + 2))]
            return []

        async def run_until_disconnected(client_self):
            await asyncio.sleep(1.2)
            cid = sorted(appstate.SOURCE_IDS)[0]
            # Bootstrap sonrası cursor=100, 102-700 completed biriktir (599 kayıt, budama tetiklenirdi)
            for mid in range(102, 701):
                pollcursor._cursor_mark_pending(cid, mid)
                pollcursor._cursor_mark_success(cid, mid)
            self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 100)
            self.assertEqual(len(appstate.CURSOR_RAM[cid]["completed"]), 599)
            for _ in range(160):
                if len(gap_lookups) >= pollcursor.GAP_EMPTY_RETRY_LIMIT:
                    break
                await asyncio.sleep(0.05)
            self.assertGreaterEqual(len(gap_lookups), pollcursor.GAP_EMPTY_RETRY_LIMIT)

        config = self._write_config(fast_poll=True, fast_poll_seconds=1, dedup_enabled=False)
        self.addCleanup(os.unlink, config)
        with mock.patch.object(ti.FakeClient, "get_input_entity", get_input_entity, create=True), \
             mock.patch.object(ti.FakeClient, "__call__", call, create=True), \
             mock.patch.object(ti.FakeClient, "get_messages", get_messages, create=True), \
             mock.patch.object(ti.FakeClient, "_mb_entity_cache", SimpleNamespace(get=lambda *a, **k: None), create=True), \
             mock.patch.object(ti.FakeClient, "run_until_disconnected", run_until_disconnected):
            self._run_main(config)
        cid = sorted(appstate.SOURCE_IDS)[0]
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 700, "three empty checks should advance the completed chain")
        self.assertEqual(len(appstate.CURSOR_RAM[cid]["completed"]), 0)

    def test_history_gap_lookup_failure_does_not_advance_cursor(self):
        """A transient point-lookup error is not proof of deletion; the safe cursor stays put."""
        polls = [0]

        async def get_input_entity(client_self, chat_id):
            return types.InputPeerChannel(channel_id=abs(chat_id) % 10**10, access_hash=1)

        async def call(client_self, request):
            polls[0] += 1
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            return SimpleNamespace(dialogs=[SimpleNamespace(
                peer=utils.get_peer(chat_id), top_message=100 if polls[0] == 1 else 103,
            )])

        async def get_messages(client_self, peer, min_id=0, limit=30, max_id=0, reverse=False, ids=None):
            channel_id = peer.channel_id
            now = datetime.datetime.now(datetime.timezone.utc)
            if ids is not None:
                raise OSError("temporary exact-ID verification failure")
            if max_id:
                return []
            if min_id == 100:
                return [
                    types.Message(id=102, peer_id=types.PeerChannel(channel_id), post=True,
                                  date=now, message="çay ürün 102 5 TL"),
                    types.Message(id=103, peer_id=types.PeerChannel(channel_id), post=True,
                                  date=now, message="çay ürün 103 5 TL"),
                ][:limit]
            return []

        async def run_until_disconnected(client_self):
            await asyncio.sleep(3.2)

        config = self._write_config(fast_poll=True, fast_poll_seconds=1, dedup_enabled=False)
        self.addCleanup(os.unlink, config)
        with mock.patch.object(ti.FakeClient, "get_input_entity", get_input_entity, create=True), \
             mock.patch.object(ti.FakeClient, "__call__", call, create=True), \
             mock.patch.object(ti.FakeClient, "get_messages", get_messages, create=True), \
             mock.patch.object(ti.FakeClient, "_mb_entity_cache",
                               SimpleNamespace(get=lambda *a, **k: None), create=True), \
             mock.patch.object(ti.FakeClient, "run_until_disconnected", run_until_disconnected), \
             self.assertLogs("telegram-filter", level="INFO") as logs:
            self._run_main(config)

        cid = sorted(appstate.SOURCE_IDS)[0]
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 100, logs.output)
        telemetry = appstate.SOURCE_TELEMETRY[cid]
        self.assertEqual(telemetry["top_message"], 103)
        self.assertEqual(telemetry["fetched_id"], 103)
        self.assertEqual(telemetry["dispatched_id"], 103)
        self.assertEqual(telemetry["poll_error"], "OSError")
        self.assertTrue(any("ID boşluğu doğrulanamadı" in line for line in logs.output))
        self.assertTrue(any("yeni mesajı yakaladı" in line and "102" in line for line in logs.output),
                        "available page messages are still dispatched while the cursor stays behind the gap")

    def test_should_log_source_retry_logs_first_warning_below_300s_then_throttles(self):
        """First warning logs even when monotonic uptime < 300s; repeats wait 300s."""
        import listener
        import time as real_time

        real_sleep = asyncio.sleep
        cid = -2001111111111
        appstate.SOURCE_IDS = {cid}
        appstate.SOURCE_NAMES = {cid: "firsatz"}
        appstate.SOURCE_TELEMETRY = {}
        appstate.CURSOR_RAM = {
            cid: {
                "cursor": 100,
                "initialized": True,
                "pending": set(),
                "failed": set(),
                "failed_at": {},
                "completed": set(),
                "unavailable": set(),
                "gap_probe_misses": {},
            }
        }
        appstate.FAST_POLL = True
        appstate.FAST_POLL_SECONDS = 1
        appstate.RESTARTING = False

        # Poll timestamps: first failure at 0.0s (< 300s), repeat at 299.9s (+299.9s),
        # third failure at 300.0s (+300.0s), fourth failure at 599.9s (+299.9s after 300.0s).
        schedule = [0.0, 299.9, 300.0, 599.9]
        fake_now = [0.0]
        sleep_calls = [0]
        gap_calls = [0]
        logged_at = []

        async def fake_sleep(_delay):
            if sleep_calls[0] >= len(schedule):
                raise asyncio.CancelledError()
            fake_now[0] = schedule[sleep_calls[0]]
            sleep_calls[0] += 1
            await real_sleep(0)

        class _FakeClient:
            async def get_input_entity(self, chat_id):
                return types.InputPeerChannel(channel_id=abs(chat_id) % 10**10, access_hash=1)

            async def __call__(self, request):
                return SimpleNamespace(dialogs=[SimpleNamespace(
                    peer=utils.get_peer(cid), top_message=103,
                )])

            async def get_messages(self, peer, min_id=0, limit=30, max_id=0, reverse=False, ids=None):
                if ids is not None:
                    gap_calls[0] += 1
                    raise OSError("temporary exact-ID verification failure")
                now = datetime.datetime.now(datetime.timezone.utc)
                return [
                    types.Message(id=102, peer_id=types.PeerChannel(peer.channel_id), post=True,
                                  date=now, message="çay ürün 102 5 TL"),
                    types.Message(id=103, peer_id=types.PeerChannel(peer.channel_id), post=True,
                                  date=now, message="çay ürün 103 5 TL"),
                ][:limit]

        class _AsyncioProxy:
            sleep = staticmethod(fake_sleep)

            def __getattr__(self, name):
                return getattr(asyncio, name)

        orig_warning = listener.log.warning

        def record_warning(msg, *args, **kwargs):
            if "ID boşluğu doğrulanamadı" in str(msg):
                logged_at.append(fake_now[0])
            return orig_warning(msg, *args, **kwargs)

        time_proxy = SimpleNamespace(time=real_time.time, monotonic=lambda: fake_now[0])
        rt = SimpleNamespace(client=_FakeClient(), store=SimpleNamespace(config={}), poll_delivery_tasks=set())

        async def noop_process(_rt, _event):
            return None

        with mock.patch.object(listener, "time", time_proxy), \
             mock.patch.object(listener, "asyncio", _AsyncioProxy()), \
             mock.patch.object(listener, "process_source_event", noop_process), \
             mock.patch.object(listener.log, "warning", side_effect=record_warning), \
             self.assertLogs("telegram-filter", level="INFO") as logs:
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(listener.fast_poll_loop(rt))

        gap_warnings = [line for line in logs.output if "ID boşluğu doğrulanamadı" in line]
        self.assertEqual(gap_calls[0], 4)
        self.assertEqual(logged_at, [0.0, 300.0])
        self.assertEqual(len(gap_warnings), 2, logs.output)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 100)

    def test_poll_gap_with_completed_chain_via_real_poll(self):
        """Cursor 100 stays for repeated empty checks, then 102+103 completed chain advances."""
        # Önce cursor durumunu hazırla: 100, 102-103 completed
        # Sonra gerçek poll akışını simüle et (min_id=100, dönen mesajlar 102,103)
        polls = [0]
        gap_lookups = []
        async def get_input_entity(client_self, chat_id):
            return types.InputPeerChannel(channel_id=abs(chat_id) % 10**10, access_hash=1)

        async def call(client_self, request):
            polls[0] += 1
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            peer = utils.get_peer(chat_id)
            # İlk poll: bootstrap top=100
            # İkinci poll: top=103 (yeni mesajlar var)
            top = 100 if polls[0] == 1 else 103
            return SimpleNamespace(dialogs=[SimpleNamespace(peer=peer, top_message=top)])

        async def get_messages(client_self, peer, min_id=0, limit=None, max_id=0, reverse=False, ids=None):
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            channel_id = utils.get_peer(chat_id).channel_id
            now = datetime.datetime.now(datetime.timezone.utc)
            if ids is not None:
                gap_lookups.extend(ids)
                return []  # Repeatedly confirm ID 101 is not retrievable.
            if min_id == 100:
                # 101 is absent; only 102 and 103 are available in history.
                return [
                    types.Message(id=103, peer_id=types.PeerChannel(channel_id), post=True, date=now, message="çay ürün 103 5 TL"),
                    types.Message(id=102, peer_id=types.PeerChannel(channel_id), post=True, date=now, message="çay ürün 102 5 TL"),
                ]
            return []

        async def run_until_disconnected(client_self):
            # Bootstrap establishes cursor 100; preserve an already-completed
            # later chain while exact-ID empty results are retried.
            await asyncio.sleep(1.2)
            cid = sorted(appstate.SOURCE_IDS)[0]
            for mid in (102, 103):
                pollcursor._cursor_mark_pending(cid, mid)
                pollcursor._cursor_mark_success(cid, mid)
            for _ in range(160):
                if gap_lookups:
                    break
                await asyncio.sleep(0.05)
            self.assertTrue(gap_lookups)
            self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 100)
            self.assertIn(102, appstate.CURSOR_RAM[cid]["completed"])
            for _ in range(160):
                if len(gap_lookups) >= pollcursor.GAP_EMPTY_RETRY_LIMIT:
                    break
                await asyncio.sleep(0.05)
            self.assertGreaterEqual(len(gap_lookups), pollcursor.GAP_EMPTY_RETRY_LIMIT)

        config = self._write_config(fast_poll=True, fast_poll_seconds=1, dedup_enabled=False)
        self.addCleanup(os.unlink, config)
        with mock.patch.object(ti.FakeClient, "get_input_entity", get_input_entity, create=True), \
             mock.patch.object(ti.FakeClient, "__call__", call, create=True), \
             mock.patch.object(ti.FakeClient, "get_messages", get_messages, create=True), \
             mock.patch.object(ti.FakeClient, "_mb_entity_cache", SimpleNamespace(get=lambda *a, **k: None), create=True), \
             mock.patch.object(ti.FakeClient, "run_until_disconnected", run_until_disconnected), \
             self.assertLogs("telegram-filter", level="WARNING") as logs:
            self._run_main(config)
        cid = sorted(appstate.SOURCE_IDS)[0]
        # After three explicitly warned empty results, completed 102-103 can advance.
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 103)
        self.assertEqual(len(gap_lookups), pollcursor.GAP_EMPTY_RETRY_LIMIT)
        self.assertEqual(appstate.SOURCE_TELEMETRY[cid]["terminal_unavailable_ids"], [101])
        self.assertTrue(any("boş sonuç 1/3" in line for line in logs.output))
        self.assertTrue(any("boş sonuç 3/3" in line for line in logs.output))


class FirstPollLiveRaceTest(ti.MainHarness, unittest.TestCase):
    def setUp(self):
        ti.reset_state()
        appstate.CURSOR_RAM.clear()
        self.addCleanup(lambda: (appstate.CURSOR_RAM.clear(), ti.reset_state()))

    def test_live_before_first_poll_uses_limited_poll_bootstrap(self):
        """A live ID stays uninitialized until the bounded first-poll bootstrap."""
        async def get_input_entity(client_self, chat_id):
            return types.InputPeerChannel(channel_id=abs(chat_id) % 10**10, access_hash=1)

        async def call(client_self, request):
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            peer = utils.get_peer(chat_id)
            return SimpleNamespace(dialogs=[SimpleNamespace(peer=peer, top_message=10)])

        fetches = []

        async def get_messages(client_self, peer, min_id=0, limit=None, max_id=0, reverse=False):
            fetches.append((min_id, limit, max_id, reverse))
            return []

        async def run_until_disconnected(client_self):
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            await asyncio.sleep(0.5)  # The first poll waits one second.
            self.assertEqual(fetches, [], "the live event must arrive before history polling")
            handler = None
            for _, candidate in client_self.handlers:
                if "on_new_message" in getattr(candidate, "__qualname__", ""):
                    handler = candidate
                    break
            if handler is None:
                for _, candidate in client_self.handlers:
                    code = getattr(candidate, "__code__", None)
                    if code and "RESTARTING" in code.co_names:
                        handler = candidate
                        break
            self.assertIsNotNone(handler, "on_new_message handler bulunmalı")
            seen_before = appstate.STATS["seen"]
            event = ti.FakeEvent(chat_id, 1143378073, "çay fırsat", message_id=11)
            event.message.date = datetime.datetime.now(datetime.timezone.utc)
            await handler(event)

            cursor = appstate.CURSOR_RAM[chat_id]
            self.assertFalse(cursor["initialized"], "a live ID alone must not initialize the cursor")
            self.assertEqual(cursor["cursor"], 0)
            self.assertGreater(appstate.STATS["seen"], seen_before, "on_new_message should process the live event")

            for _ in range(40):
                if appstate.CURSOR_RAM[chat_id]["initialized"]:
                    break
                await asyncio.sleep(0.05)
            self.assertTrue(appstate.CURSOR_RAM[chat_id]["initialized"],
                            "the first history poll should complete cursor initialization")

        config = self._write_config(fast_poll=True, fast_poll_seconds=1)
        self.addCleanup(os.unlink, config)
        with mock.patch.object(ti.FakeClient, "get_input_entity", get_input_entity, create=True), \
             mock.patch.object(ti.FakeClient, "__call__", call, create=True), \
             mock.patch.object(ti.FakeClient, "get_messages", get_messages, create=True), \
             mock.patch.object(ti.FakeClient, "_mb_entity_cache", SimpleNamespace(get=lambda *a, **k: None), create=True), \
             mock.patch.object(ti.FakeClient, "run_until_disconnected", run_until_disconnected):
            self._run_main(config)

        chat_id = sorted(appstate.SOURCE_IDS)[0]
        self.assertTrue(fetches, "first-poll bootstrap must request limited history")
        self.assertEqual(
            fetches[0], (0, appstate.FAST_POLL_BACKFILL_LIMIT, 11, False),
        )
        cursor = appstate.CURSOR_RAM[chat_id]
        self.assertEqual(cursor["cursor"], 11, "the completed live ID follows the safe bootstrap baseline")
        self.assertNotIn(11, cursor["completed"])

    def test_pagination_over_30min_gap(self):
        """30 dakikadan uzun kesintide gerçek 30'luk sayfalar 200 mesajı kurtarır."""
        polls = [0]
        async def get_input_entity(client_self, chat_id):
            return types.InputPeerChannel(channel_id=abs(chat_id) % 10**10, access_hash=1)
        async def call(client_self, request):
            polls[0] += 1
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            peer = utils.get_peer(chat_id)
            top = 10 if polls[0] == 1 else 210
            return SimpleNamespace(dialogs=[SimpleNamespace(peer=peer, top_message=top)])
        async def get_messages(client_self, peer, min_id=0, limit=None, max_id=0, reverse=False, ids=None):
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            channel_id = utils.get_peer(chat_id).channel_id
            now = datetime.datetime.now(datetime.timezone.utc)
            if ids is not None:
                return []
            if min_id >= 10:
                # Match Telegram's requested limit: subsequent polls must fetch
                # the remaining pages instead of receiving a fake 200-item page.
                return [types.Message(id=i, peer_id=types.PeerChannel(channel_id), post=True,
                                      date=now, message=f"çay ürün {i} 5 TL")
                        for i in range(min_id + 1, min(211, min_id + int(limit or 30) + 1))]
            return []
        async def run_until_disconnected(client_self):
            for _ in range(400):
                if appstate.STATS["forwarded"] >= 200:
                    return
                await asyncio.sleep(0.05)
        config = self._write_config(fast_poll=True, fast_poll_seconds=1, dedup_enabled=False)
        self.addCleanup(os.unlink, config)
        with mock.patch.object(ti.FakeClient, "get_input_entity", get_input_entity, create=True), \
             mock.patch.object(ti.FakeClient, "__call__", call, create=True), \
             mock.patch.object(ti.FakeClient, "get_messages", get_messages, create=True), \
             mock.patch.object(ti.FakeClient, "_mb_entity_cache", SimpleNamespace(get=lambda *a, **k: None), create=True), \
             mock.patch.object(ti.FakeClient, "run_until_disconnected", run_until_disconnected):
            client = self._run_main(config)
        self.assertEqual(len(client.delivered), 200)


class RestartBehaviorTest(ti.MainHarness, unittest.TestCase):
    """Restart davranış testleri — gerçek handler/coroutine akışları."""

    def setUp(self):
        ti.reset_state()
        appstate.CURSOR_RAM.clear()
        appstate.RESTARTING = False
        self.addCleanup(lambda: (appstate.CURSOR_RAM.clear(), ti.reset_state(), setattr(appstate, "RESTARTING", False)))

    def test_restart_blocks_new_messages_but_allows_drain(self):
        """RESTARTING açıkken gerçek on_new_message işlenmez ve gerçek drain akışı çalışır."""
        async def get_input_entity(client_self, chat_id):
            return types.InputPeerChannel(channel_id=abs(chat_id) % 10**10, access_hash=1)
        async def call(client_self, request):
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            peer = utils.get_peer(chat_id)
            return SimpleNamespace(dialogs=[SimpleNamespace(peer=peer, top_message=20)])
        async def get_messages(client_self, peer, min_id=0, limit=None, max_id=0, reverse=False):
            return []
        async def run_until_disconnected(client_self):
            # handlers: 0=on_control, 1=on_new_message
            self.assertGreaterEqual(len(client_self.handlers), 2, "iki handler kayıtlı olmalı")
            on_control = client_self.handlers[0][1]
            on_new = client_self.handlers[1][1]
            chat_id = sorted(appstate.SOURCE_IDS)[0]
            # RESTARTING kapalıyken on_new işler
            seen_before = appstate.STATS["seen"]
            ev = ti.FakeEvent(chat_id, 1143378073, "çay fırsat", message_id=11)
            ev.message.date = datetime.datetime.now(datetime.timezone.utc)
            await on_new(ev)
            self.assertGreater(appstate.STATS["seen"], seen_before, "RESTARTING kapalıyken on_new_message işlemeli")
            # poll_delivery_tasks closure'dan
            poll_tasks = None
            if hasattr(on_control, "__closure__") and on_control.__closure__:
                for cell in on_control.__closure__:
                    try:
                        v = cell.cell_contents
                    except ValueError:
                        continue
                    if isinstance(v, set):
                        # ilk set poll_delivery_tasks (boş)
                        # ikinci set benzer olabilir ama elemanları Task olan set'i bul
                        poll_tasks = v
                        break
            if poll_tasks is None:
                try:
                    import inspect as _inspect
                    cl = _inspect.getclosurevars(on_control)
                    for v in cl.nonlocals.values():
                        if isinstance(v, set):
                            poll_tasks = v
                            break
                except Exception:
                    pass
            # Gerçek drain: SOURCE_IN_FLIGHT ve poll_delivery_tasks
            appstate.SOURCE_IN_FLIGHT.add((chat_id, 999))
            fake_poll_task = asyncio.create_task(asyncio.sleep(10))
            if poll_tasks is not None:
                poll_tasks.add(fake_poll_task)
                fake_poll_task.add_done_callback(poll_tasks.discard)
            appstate.RESTARTING = True
            seen_before_restart = appstate.STATS["seen"]
            ev2 = ti.FakeEvent(chat_id, 1143378073, "çay 5 TL", message_id=12)
            ev2.message.date = datetime.datetime.now(datetime.timezone.utc)
            await on_new(ev2)
            self.assertEqual(appstate.STATS["seen"], seen_before_restart, "RESTARTING açıkken on_new_message seen artırmamalı")
            self.assertTrue(appstate.RESTARTING)
            self.assertIn((chat_id, 999), appstate.SOURCE_IN_FLIGHT)
            if poll_tasks is not None:
                self.assertIn(fake_poll_task, poll_tasks)
                fake_poll_task.cancel()
                try:
                    await fake_poll_task
                except asyncio.CancelledError:
                    pass
                self.assertNotIn(fake_poll_task, poll_tasks)
            appstate.SOURCE_IN_FLIGHT.discard((chat_id, 999))
            appstate.RESTARTING = False
            await asyncio.sleep(0.1)
        config = self._write_config(fast_poll=True, fast_poll_seconds=1)
        self.addCleanup(os.unlink, config)
        with mock.patch.object(ti.FakeClient, "get_input_entity", get_input_entity, create=True), \
             mock.patch.object(ti.FakeClient, "__call__", call, create=True), \
             mock.patch.object(ti.FakeClient, "get_messages", get_messages, create=True), \
             mock.patch.object(ti.FakeClient, "_mb_entity_cache", SimpleNamespace(get=lambda *a, **k: None), create=True), \
             mock.patch.object(ti.FakeClient, "run_until_disconnected", run_until_disconnected):
            self._run_main(config)

    def test_persist_failure_blocks_dispatch(self):
        """Gerçek /restart handler persist başarısızsa dispatch etmez ve RESTARTING resetlenir."""
        async def get_input_entity(client_self, chat_id):
            return types.InputPeerChannel(channel_id=abs(chat_id) % 10**10, access_hash=1)
        persist_calls = []
        dispatch_calls = []
        async def fake_persist(store):
            persist_calls.append(1)
            return False, "yazma hatası"
        async def fake_dispatch(pat):
            dispatch_calls.append(pat)
            return True, "ok"
        async def run_until_disconnected(client_self):
            handler = client_self.handlers[0][1]
            control_id = next(iter(appstate.CONTROL_IDS)) if appstate.CONTROL_IDS else -5092968106
            admin_id = next(iter(appstate.ADMIN_IDS)) if hasattr(bot, "ADMIN_IDS") and appstate.ADMIN_IDS else 1143378073
            ev = ti.FakeEvent(control_id, admin_id, "/restart", message_id=99)
            with mock.patch.object(pollcursor, "cursor_persist_for_restart", fake_persist), \
                 mock.patch.object(gitops, "dispatch_next_run", fake_dispatch):
                await handler(ev)
                self.assertEqual(len(persist_calls), 1, "gerçek handler persist çağırmalı")
                self.assertEqual(len(dispatch_calls), 0, "persist başarısızsa gerçek handler dispatch çağırmamalı")
                self.assertFalse(appstate.RESTARTING, "persist fail sonrası RESTARTING false olmalı")
                self.assertTrue(any("Restart iptal" in r for r in ev.replies), "handler Restart iptal yanıtı vermeli")
            await asyncio.sleep(0.1)
        config = self._write_config(fast_poll=True)
        self.addCleanup(os.unlink, config)
        with mock.patch.object(ti.FakeClient, "get_input_entity", get_input_entity, create=True), \
             mock.patch.object(ti.FakeClient, "run_until_disconnected", run_until_disconnected):
            self._run_main(config)

    def test_manual_restart_dispatch_only_after_persist_success(self):
        """Gerçek /restart handler persist başarılıysa dispatch eder ve yanıt verir."""
        async def get_input_entity(client_self, chat_id):
            return types.InputPeerChannel(channel_id=abs(chat_id) % 10**10, access_hash=1)
        persist_calls = []
        dispatch_calls = []
        async def fake_persist(store):
            persist_calls.append(1)
            return True, "yedek ok"
        async def fake_dispatch(pat):
            dispatch_calls.append(pat)
            return True, "başlatıldı"
        async def run_until_disconnected(client_self):
            handler = client_self.handlers[0][1]
            control_id = next(iter(appstate.CONTROL_IDS)) if appstate.CONTROL_IDS else -5092968106
            admin_id = next(iter(appstate.ADMIN_IDS)) if hasattr(bot, "ADMIN_IDS") and appstate.ADMIN_IDS else 1143378073
            ev = ti.FakeEvent(control_id, admin_id, "/restart", message_id=99)
            with mock.patch.object(pollcursor, "cursor_persist_for_restart", fake_persist), \
                 mock.patch.object(gitops, "dispatch_next_run", fake_dispatch):
                await handler(ev)
                self.assertEqual(len(persist_calls), 1)
                self.assertEqual(len(dispatch_calls), 1, "persist başarılıysa gerçek handler dispatch etmeli")
                self.assertTrue(any("yedek ok" in r for r in ev.replies), "handler yedek ok yanıtı vermeli")
            await asyncio.sleep(0.1)
        config = self._write_config(fast_poll=True)
        self.addCleanup(os.unlink, config)
        with mock.patch.object(ti.FakeClient, "get_input_entity", get_input_entity, create=True), \
             mock.patch.object(ti.FakeClient, "run_until_disconnected", run_until_disconnected):
            self._run_main(config)

    def test_drain_timeout_no_data_loss_next_run_reprocesses(self):
        """6s sonunda drain dolmamışsa bile persist edilen cursor ardışık son noktadır; pending mesaj kaybolmaz, sonraki run min_id ile yeniden alınır."""
        cid = -1008
        pollcursor._cursor_ensure(cid)["cursor"] = 100
        pollcursor._cursor_mark_pending(cid, 101)
        appstate.SOURCE_IN_FLIGHT.add((cid, 101))
        for mid in range(102, 201):
            pollcursor._cursor_mark_pending(cid, mid)
            pollcursor._cursor_mark_success(cid, mid)
        # Drain timeout senaryosu: hâlâ SOURCE_IN_FLIGHT dolu, poll task dolu olsa bile
        # mevcut ardışık cursor 100 olarak persist edilir
        collected = pollcursor.cursor_collect_for_persist()
        self.assertEqual(collected[str(cid)], 100, "pending 101 varken cursor 100 kalmalı")
        # Sonraki run cursor 100'den sayfalı kurtarma yapar — 101 yeniden gelir (kayıp yok)
        # Bu, poll'un get_messages(min_id=100) ile 101'i tekrar döndürmesiyle kanıtlanır
        # ve dedup/pending ile tekrar işlenir
        self.assertIn(101, appstate.CURSOR_RAM[cid]["pending"])
        self.assertIn((cid, 101), appstate.SOURCE_IN_FLIGHT)
        # Temizlik: pending işlenince cursor 200'e kadar ilerler
        appstate.SOURCE_IN_FLIGHT.discard((cid, 101))
        pollcursor._cursor_mark_success(cid, 101)
        self.assertEqual(appstate.CURSOR_RAM[cid]["cursor"], 200)

    def test_restart_drain_waits_for_inflight_and_poll_tasks(self):
        """Gerçek drain: SOURCE_IN_FLIGHT ve poll_delivery_tasks boşalana kadar bekler."""
        async def get_input_entity(client_self, chat_id):
            return types.InputPeerChannel(channel_id=abs(chat_id) % 10**10, access_hash=1)
        async def run_until_disconnected(client_self):
            handler = client_self.handlers[0][1]
            poll_tasks = None
            if hasattr(handler, "__closure__") and handler.__closure__:
                for cell in handler.__closure__:
                    try:
                        v = cell.cell_contents
                    except ValueError:
                        continue
                    if isinstance(v, set):
                        poll_tasks = v
                        break
            if poll_tasks is None:
                try:
                    import inspect as _inspect
                    cl = _inspect.getclosurevars(handler)
                    for v in cl.nonlocals.values():
                        if isinstance(v, set):
                            poll_tasks = v
                            break
                except Exception:
                    pass
            cid = next(iter(appstate.SOURCE_IDS)) if appstate.SOURCE_IDS else -1001
            appstate.SOURCE_IN_FLIGHT.add((cid, 500))
            t = asyncio.create_task(asyncio.sleep(10))
            if poll_tasks is not None:
                poll_tasks.add(t)
                t.add_done_callback(poll_tasks.discard)
            ev = ti.FakeEvent(next(iter(appstate.CONTROL_IDS)) if appstate.CONTROL_IDS else -5092968106, next(iter(appstate.ADMIN_IDS)) if hasattr(bot, "ADMIN_IDS") and appstate.ADMIN_IDS else 1143378073, "/restart", message_id=99)
            async def clear_after():
                await asyncio.sleep(0.4)
                appstate.SOURCE_IN_FLIGHT.discard((cid, 500))
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
            clearer = asyncio.create_task(clear_after())
            start = asyncio.get_event_loop().time()
            with mock.patch.object(pollcursor, "cursor_persist_for_restart", mock.AsyncMock(return_value=(True, "yedek ok"))), \
                 mock.patch.object(gitops, "dispatch_next_run", mock.AsyncMock(return_value=(True, "başlatıldı"))):
                await handler(ev)
            elapsed = asyncio.get_event_loop().time() - start
            self.assertGreaterEqual(elapsed, 0.3, "drain SOURCE_IN_FLIGHT ve poll_delivery_tasks için beklemeli")
            self.assertEqual(len(appstate.SOURCE_IN_FLIGHT), 0)
            if poll_tasks is not None:
                self.assertEqual(len(poll_tasks), 0)
            await clearer
            appstate.RESTARTING = False
            await asyncio.sleep(0.1)
        config = self._write_config(fast_poll=True)
        self.addCleanup(os.unlink, config)
        with mock.patch.object(ti.FakeClient, "get_input_entity", get_input_entity, create=True), \
             mock.patch.object(ti.FakeClient, "run_until_disconnected", run_until_disconnected):
            self._run_main(config)

