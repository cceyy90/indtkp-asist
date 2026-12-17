"""Bildirim retry güvenilirliği: pending_retry → gerçek, sınırlı, tekilleştirilmiş kuyruk.

Kapsanan davranışlar:
- Kesin 502/503/504 sonrası otomatik retry (worker + processor).
- Retry sırasında hesap kopyasının ASLA tekrar gönderilmemesi.
- Aynı mesaj için tek retry görevi (tekilleştirme).
- 429'un telegram_retry scheduler'ında kalması (entegrasyon).
- Belirsiz (ambiguous) Bot API sonucunda körlemesine retry olmaması.
- İptal / restart / update checkpoint drain ve kapanış flush davranışı.
- Retry kuyruğu sınırı, deneme sınırı ve bayat iş hataları.
- /durum'un gerçek kuyruk, başarısız ve belirsiz durumları ayırması.
- Hesap gönderiminde belirsiz transport hatasının fallback zincirinde
  çift gönderim üretmemesi (kesin olmayan hata kesin başarısız sayılmaz).
"""
from __future__ import annotations

import asyncio
import datetime
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import appstate
import botapi
import delivery
import lifecycle
import statusreport
import telegram_retry
from runtime import Runtime

_REAL_SLEEP = asyncio.sleep


def _reset_appstate() -> None:
    appstate.LIVE_SEEN.clear()
    appstate.POLL_DISPATCHED.clear()
    appstate.SOURCE_IN_FLIGHT.clear()
    appstate.SOURCE_PENDING_TASKS.clear()
    appstate.PENDING_TASK_TIMESTAMPS.clear()
    appstate.CURSOR_RAM.clear()
    appstate.DELIVERY_STATE.clear()
    appstate.NOTIFY_RETRY_QUEUE.clear()
    appstate.NOTIFY_RETRY_INFLIGHT.clear()
    appstate.DEDUP_CACHE.clear()
    appstate.SOURCE_TELEMETRY.clear()
    appstate.SOURCES.clear()
    appstate.SOURCE_IDS = set()
    appstate.SOURCE_FAILURES.clear()
    appstate.RESTARTING = False
    appstate.NOTIFY_BOT_TOKEN = "token-notify-retry-test"
    appstate.DESTINATION_ID = -5569562901
    appstate.DESTINATION_LABEL = "Test Grup [-5569562901]"
    appstate.FAST_NOTIFY = False
    appstate.SINGLE_MESSAGE = True
    appstate.DELIVERY_CHAIN = ["copy"]
    appstate.NOTIFY_MEDIA = True
    appstate.MAX_MEDIA_MB = 25
    appstate.LINK_APPENDIX_MODE = "smart"
    appstate.LINK_KINDS = ("button", "hidden", "visible")
    appstate.BOT_LINK_KINDS = ("button", "hidden", "visible")
    appstate.SOURCE_FOOTER = True
    appstate.PRODUCT_TITLE_HEADER = True
    appstate.SEARCH_BUTTONS_ENABLED = True
    appstate.POLL_QUEUE_CAPACITY = 128
    appstate.DELIVERY_ACTIVE_SLOTS = 4
    appstate.DELIVERY_TELEMETRY.update({
        "active_tasks": 0,
        "pending_tasks": 0,
        "deferred_by_capacity": 0,
        "slot_wait_count": 0,
        "slot_wait_total_seconds": 0.0,
        "slot_wait_max_seconds": 0.0,
    })
    appstate.STATS.update({
        "seen": 0,
        "blank_skipped": 0,
        "filtered_out": 0,
        "no_product_link": 0,
        "matched": 0,
        "forwarded": 0,
        "failed": 0,
        "notification_sent": 0,
        "notification_failed": 0,
        "notification_ambiguous": 0,
        "deduped": 0,
        "dedup_edits": 0,
        "cleaned": 0,
        "modes": {},
        "last_match": None,
        "last_match_source": None,
    })


def _make_runtime() -> Runtime:
    rt = Runtime()
    rt.client = SimpleNamespace()
    rt.store = object()
    rt.poll_delivery_tasks = set()
    return rt


def _fake_event(chat_id: int, msg_id: int, text: str = "Deneme çay 100 TL"):
    msg = SimpleNamespace(
        id=msg_id,
        chat_id=chat_id,
        text=text,
        message=text,
        raw_text=text,
        media=None,
        entities=[],
        reply_markup=None,
        date=datetime.datetime.now(datetime.timezone.utc),
    )
    return SimpleNamespace(
        chat_id=chat_id,
        id=msg_id,
        message=msg,
        raw_text=text,
        text=text,
        _fast_poll=False,
    )


class _VirtualClock:
    """Deterministik sanal monotonic saat (429/bütçe testleri için)."""

    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float, result=None):
        d = max(0.0, float(delay))
        self.sleeps.append(d)
        self.now += d
        await _REAL_SLEEP(0)
        return result


class _FakeHTTPResponse:
    def __init__(self, body: dict):
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _pending_state(**overrides) -> dict:
    state = {
        "account_status": "sent",
        "account_mode": "copy",
        "account_ids": [9001],
        "account_deleted": False,
        "account_text": "Deneme çay 100 TL",
        "account_entities": [],
        "bot_status": "pending_retry",
        "bot_info": None,
        "bot_error": "HTTP 503: Service Unavailable",
        "bot_attempts": 3,
    }
    state.update(overrides)
    return state


class GatewayClassificationTests(unittest.TestCase):
    """Yalnızca kesin 502/503/504 retry adayıdır; belirsiz sonuç asla değil."""

    def setUp(self):
        _reset_appstate()

    def tearDown(self):
        _reset_appstate()

    def test_only_definite_gateway_errors_are_pending_retry(self):
        for status in (502, 503, 504):
            self.assertEqual(
                delivery.classify_bot_failure(f"HTTP {status}: gateway error"),
                (False, "pending_retry"),
                f"HTTP {status} retry adayı olmalı",
            )
        self.assertEqual(delivery.classify_bot_failure("HTTP 500: Internal"), (False, "failed"))
        self.assertEqual(delivery.classify_bot_failure("HTTP 403: Forbidden"), (False, "failed"))
        self.assertEqual(delivery.classify_bot_failure("HTTP 429: Too Many Requests"), (False, "failed"))
        for name in ("TimeoutError", "ConnectionResetError", "RemoteDisconnected", "SSLError"):
            self.assertEqual(
                delivery.classify_bot_failure(name), (True, "ambiguous"),
                f"{name} belirsiz sayılmalı; körlemesine retry olmamalı",
            )

    def test_ambiguous_transport_error_detection_for_account_sends(self):
        self.assertTrue(delivery._is_ambiguous_transport_error(TimeoutError("t")))
        self.assertTrue(delivery._is_ambiguous_transport_error(ConnectionResetError("r")))
        self.assertTrue(delivery._is_ambiguous_transport_error(ConnectionAbortedError("a")))
        self.assertTrue(delivery._is_ambiguous_transport_error(OSError("o")))
        self.assertFalse(delivery._is_ambiguous_transport_error(RuntimeError("boom")))
        self.assertFalse(delivery._is_ambiguous_transport_error(ValueError("bad")))


class QueueOverflowTests(unittest.IsolatedAsyncioTestCase):
    """Kuyruk kapasitesi aşıldığında pending_retry KALMAZ; terminal durum kaydedilir."""

    def setUp(self):
        _reset_appstate()

    def tearDown(self):
        _reset_appstate()

    async def test_enqueue_overflow_marks_dropped_state_failed(self):
        """İlk enqueue taşması: düşen işin DELIVERY_STATE kaydı failed'a çekilir."""
        rt = _make_runtime()
        for i in range(appstate.NOTIFY_RETRY_MAX + 1):  # 201. iş taşıracak
            key = (-1001, 10_000 + i)
            appstate.DELIVERY_STATE[key] = {
                "account_status": "sent", "bot_status": "pending_retry",
                "bot_attempts": 1, "bot_error": "",
            }
            delivery._notify_retry_enqueue(
                key, rt, _fake_event(-1001, 10_000 + i), "TestKaynak",
            )
        dropped_key = (-1001, 10_000)  # en eski iş düştü
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), appstate.NOTIFY_RETRY_MAX)
        self.assertNotIn(dropped_key, appstate.NOTIFY_RETRY_QUEUE)
        state = appstate.DELIVERY_STATE[dropped_key]
        self.assertEqual(state["bot_status"], "failed")
        self.assertIn("retry_queue_overflow", state["bot_error"])
        # Kalan işler pending kuyrukta; sayaçlar (/durum) doğru gösterir.
        text = statusreport.build_status_text({"source_chats": []}, connected=True)
        self.assertIn("gerçek kuyruk 200", text)
        self.assertIn("başarısız durum 1", text)
        # Kuyrukta kalan 200 iş hâlâ pending (yanlışlıkla failed olmamalı).
        pending_in_queue = sum(
            1 for k in appstate.NOTIFY_RETRY_QUEUE
            if appstate.DELIVERY_STATE[k]["bot_status"] == "pending_retry"
        )
        self.assertEqual(pending_in_queue, 200)

    async def test_requeue_overflow_marks_oldest_pending_state_failed(self):
        """Worker'ın requeue sırasında taşması: en eski iş failed'a çekilir."""
        rt = _make_runtime()
        keys = []
        for i in range(appstate.NOTIFY_RETRY_MAX):  # kuyruk tam dolu (200)
            key = (-1001, 20_000 + i)
            keys.append(key)
            appstate.DELIVERY_STATE[key] = {
                "account_status": "sent", "bot_status": "pending_retry",
                "bot_attempts": 1, "bot_error": "",
            }
            delivery._notify_retry_enqueue(
                key, rt, _fake_event(-1001, 20_000 + i), "TestKaynak",
            )
        # Worker bir işi kuyruktan aldı (uçuşta) → kuyrukta 1 boşluk.
        victim = keys[5]
        job = appstate.NOTIFY_RETRY_QUEUE.pop(victim)
        appstate.NOTIFY_RETRY_INFLIGHT.add(victim)
        # Bu sırada yeni bir mesaj kuyruğa girer → kapasite yeniden dolu (200).
        new_key = (-1001, 29_999)
        appstate.DELIVERY_STATE[new_key] = {
            "account_status": "sent", "bot_status": "pending_retry",
            "bot_attempts": 1, "bot_error": "",
        }
        delivery._notify_retry_enqueue(
            new_key, rt, _fake_event(-1001, 29_999), "TestKaynak",
        )
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), appstate.NOTIFY_RETRY_MAX)
        # Worker işi tekrar kuyruğa koyar → taşma → en eski iş (keys[0]) düşer.
        appstate.NOTIFY_RETRY_INFLIGHT.discard(victim)
        delivery._notify_retry_requeue(victim, job)
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), appstate.NOTIFY_RETRY_MAX)
        self.assertNotIn(keys[0], appstate.NOTIFY_RETRY_QUEUE)
        dropped_state = appstate.DELIVERY_STATE[keys[0]]
        self.assertEqual(dropped_state["bot_status"], "failed")
        self.assertIn("retry_queue_overflow", dropped_state["bot_error"])
        # Geri konan iş ve yeni iş kuyrukta kaldı; yalnızca en eski düştü.
        self.assertIn(victim, appstate.NOTIFY_RETRY_QUEUE)
        self.assertIn(new_key, appstate.NOTIFY_RETRY_QUEUE)
        self.assertEqual(appstate.DELIVERY_STATE[victim]["bot_status"], "pending_retry")
        text = statusreport.build_status_text({"source_chats": []}, connected=True)
        self.assertIn("gerçek kuyruk 200", text)
        self.assertIn("başarısız durum 1", text)


class AutomaticRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_appstate()

    def tearDown(self):
        _reset_appstate()

    async def test_503_triggers_real_automatic_worker_retry_without_account_resend(self):
        """502/503/504 → gerçek worker kuyruğu → bot bildirimi tek başına tamamlanır."""
        rt = _make_runtime()
        ev = _fake_event(-1001, 701, "Deneme çay 99 TL")
        account_calls = 0
        ping_calls = 0
        deleted: list[list[int]] = []

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            return SimpleNamespace(id=9001, raw_text="Deneme çay 99 TL", entities=[])

        async def fake_ping(*_a, **_k):
            nonlocal ping_calls
            ping_calls += 1
            if ping_calls <= 3:  # deliver içi ilk deneme + iki retry
                return botapi.BotSendResult(False, "HTTP 503: Service Unavailable", ambiguous=False)
            return botapi.BotSendResult(True, "ok", message_id=7101, ambiguous=False)

        async def fake_delete(_rt, ids, _src):
            deleted.append(list(ids))
            return True

        with mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery.botapi, "send_bot_ping", fake_ping), \
             mock.patch.object(delivery, "delete_account_copy", fake_delete), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None), \
             mock.patch.object(delivery, "_NOTIFY_INLINE_RETRY_DELAYS", (0.0, 0.0)), \
             mock.patch.object(delivery, "_NOTIFY_RETRY_POLL_SECONDS", 0.02):
            ok1, _, info1 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok1)
            self.assertEqual(info1["bot_status"], "pending_retry")
            self.assertEqual(account_calls, 1)
            self.assertEqual(ping_calls, 3)
            key = (-1001, 701)
            self.assertIn(key, appstate.NOTIFY_RETRY_QUEUE)
            # İlk deliver() denemesi (1 mantıksal deneme) bütçeye dâhil:
            # kuyruk işi attempts=1 ile devralır.
            self.assertEqual(appstate.NOTIFY_RETRY_QUEUE[key]["attempts"], 1)

            # Üretimde deliver() çağrısını yapan mekanizma: retry worker'ı.
            worker = asyncio.create_task(delivery.notify_retry_worker(rt))
            try:
                for _ in range(300):
                    state = appstate.DELIVERY_STATE.get(key)
                    if state and state.get("bot_status") == "sent":
                        break
                    await asyncio.sleep(0.02)
                else:
                    self.fail("retry worker bildirimi zamanında göndermedi")
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

        state = appstate.DELIVERY_STATE[key]
        self.assertEqual(state["bot_status"], "sent")
        self.assertEqual(state["bot_info"]["message_id"], 7101)
        self.assertEqual(ping_calls, 4)  # 3 başarısız + 1 otomatik retry
        self.assertEqual(account_calls, 1)  # hesap kopyası ASLA tekrar gönderilmedi
        self.assertEqual(deleted, [[9001]])  # tek mesaj modunda kopya silindi
        self.assertEqual(appstate.STATS["notification_sent"], 1)
        self.assertEqual(appstate.STATS["notification_failed"], 1)
        self.assertEqual(appstate.STATS["forwarded"], 1)
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)
        self.assertEqual(len(appstate.NOTIFY_RETRY_INFLIGHT), 0)

    async def test_processor_retry_runs_bot_notification_only(self):
        """Kuyruk işi yalnızca bot bildirimini çalıştırır; hesap kopyasına dokunmaz."""
        rt = _make_runtime()
        ev = _fake_event(-1001, 702, "Kulaklık 400 TL")
        account_calls = 0
        notify_results = [
            (False, {}, "HTTP 502: bad gateway"),
            (True, {"message_id": 7202, "kind": "text", "text": "x",
                    "entities": [], "keyboard": None}, ""),
        ]

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            return SimpleNamespace(id=9002, raw_text="Kulaklık 400 TL", entities=[])

        async def fake_notify(_rt, _ev, _src):
            return notify_results.pop(0) if len(notify_results) > 1 else notify_results[0]

        with mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "notify_offer_with_retry", fake_notify), \
             mock.patch.object(delivery, "delete_account_copy", mock.AsyncMock(return_value=True)), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            ok1, _, info1 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok1)
            self.assertEqual(info1["bot_status"], "pending_retry")
            self.assertEqual(account_calls, 1)
            self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 1)

            processed = await delivery.process_notify_retries(rt)
            self.assertEqual(processed, 1)

        state = appstate.DELIVERY_STATE[(-1001, 702)]
        self.assertEqual(state["bot_status"], "sent")
        self.assertEqual(account_calls, 1)  # retry hesap kopyasını tekrar göndermedi
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)
        self.assertEqual(appstate.STATS["notification_sent"], 1)

    async def test_same_message_gets_single_retry_job(self):
        """Aynı mesaj için ikinci bir retry görevi oluşmaz; işi yalnızca worker yönetir."""
        rt = _make_runtime()
        ev = _fake_event(-1001, 703, "SSD 1500 TL")
        key = (-1001, 703)
        account_calls = 0
        notify_calls = 0

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            return SimpleNamespace(id=9003, raw_text="SSD 1500 TL", entities=[])

        async def fake_notify(_rt, _ev, _src):
            nonlocal notify_calls
            notify_calls += 1
            if notify_calls == 1:  # yalnızca ilk deliver() denemesi başarısız
                return False, {}, "HTTP 504: gateway timeout"
            return True, {"message_id": 7303, "kind": "text", "text": "x",
                          "entities": [], "keyboard": None}, ""

        with mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "notify_offer_with_retry", fake_notify), \
             mock.patch.object(delivery, "delete_account_copy", mock.AsyncMock(return_value=True)), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            ok1, _, info1 = await delivery.deliver(rt, ev, "TestKaynak")  # → pending, kuyrukta 1
            self.assertTrue(ok1)
            self.assertEqual(info1["bot_status"], "pending_retry")
            self.assertEqual(notify_calls, 1)
            self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 1)
            first_job = appstate.NOTIFY_RETRY_QUEUE[key]

            # İkinci deliver(): iş kuyrukta → paralel bildirim YOK, mevcut durum döner.
            ok2, _, info2 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok2)
            self.assertEqual(info2["bot_status"], "pending_retry")
            self.assertEqual(notify_calls, 1)  # notify_offer_with_retry çağrılmadı
            self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 1)
            self.assertIs(appstate.NOTIFY_RETRY_QUEUE[key], first_job)

            # Doğrudan ikinci enqueue da görevi çoğaltmaz.
            delivery._notify_retry_enqueue(key, rt, ev, "TestKaynak")
            self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 1)
            self.assertEqual(notify_calls, 1)

            # Retry çağrısını yalnızca worker yapar.
            processed = await delivery.process_notify_retries(rt)
            self.assertEqual(processed, 1)
            self.assertEqual(notify_calls, 2)

        self.assertEqual(account_calls, 1)  # tüm adımlarda tek hesap kopyası
        self.assertEqual(appstate.DELIVERY_STATE[key]["bot_status"], "sent")
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)

    async def test_total_logical_limit_four_attempts_ends_failed_after_12_http(self):
        """Toplam 4 mantıksal deneme (ilk deliver dâhil) → gerçek HTTP üst sınırı 12.

        Gerçek sabitler kullanılır: her mantıksal deneme kesin 503'te
        1 + 2 kısa retry = 3 HTTP çağrısı yapar; worker bekleme ``ignore_due``
        ile atlanır. Sürekli 503 senaryosunda çağrılar 3 → 6 → 9 → 12'de biter,
        durum kesin ``failed`` olur ve kuyruk boşalır.
        """
        rt = _make_runtime()
        ev = _fake_event(-1001, 8101, "SSD 1500 TL")
        key = (-1001, 8101)
        account_calls = 0
        ping_calls = 0

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            return SimpleNamespace(id=9801, raw_text="SSD 1500 TL", entities=[])

        async def fake_ping(*_a, **_k):
            nonlocal ping_calls
            ping_calls += 1
            return botapi.BotSendResult(False, "HTTP 503: Service Unavailable", ambiguous=False)

        with mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery.botapi, "send_bot_ping", fake_ping), \
             mock.patch.object(delivery.asyncio, "sleep", mock.AsyncMock()), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            # 1. mantıksal deneme = deliver(): gerçek inline kısa retry'lar dâhil 3 HTTP.
            await delivery.deliver(rt, ev, "TestKaynak")
            self.assertEqual(ping_calls, 3)
            self.assertEqual(account_calls, 1)
            job = appstate.NOTIFY_RETRY_QUEUE[key]
            self.assertEqual(job["attempts"], 1)  # ilk deneme bütçeye dâhil

            # 2.-4. mantıksal deneme = worker; bekleme ignore_due ile atlanır.
            for expected_total in (6, 9, 12):
                processed = await delivery.process_notify_retries(rt, ignore_due=True)
                self.assertEqual(processed, 1)
                self.assertEqual(ping_calls, expected_total)

            state = appstate.DELIVERY_STATE[key]
            self.assertEqual(state["bot_status"], "failed")
            self.assertIn("yeniden deneme sınırı (4/4 mantıksal deneme)", state["bot_error"])
            self.assertEqual(state["bot_attempts"], 4)
            self.assertEqual(appstate.STATS["notification_failed"], 4)
            self.assertEqual(appstate.STATS["notification_sent"], 0)
            self.assertEqual(account_calls, 1)
            self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)
            self.assertEqual(len(appstate.NOTIFY_RETRY_INFLIGHT), 0)

            # Sınır sonrası kuyrukta iş kalmaz: yeni worker çağrısı bir şey yapmaz.
            self.assertEqual(await delivery.process_notify_retries(rt, ignore_due=True), 0)
            self.assertEqual(ping_calls, 12)

    async def test_rearriving_message_cannot_notify_while_worker_in_flight(self):
        """Worker denemesi uçarken aynı mesaj tekrar gelirse paralel bildirim gönderilmez."""
        rt = _make_runtime()
        ev = _fake_event(-1001, 8111, "SSD 1500 TL")
        key = (-1001, 8111)
        account_calls = 0
        notify_calls = 0
        in_flight = 0
        max_concurrent = 0
        release = asyncio.Event()

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            return SimpleNamespace(id=9811, raw_text="SSD 1500 TL", entities=[])

        async def fake_notify(_rt, _ev, _src):
            nonlocal notify_calls, in_flight, max_concurrent
            notify_calls += 1
            in_flight += 1
            max_concurrent = max(max_concurrent, in_flight)
            try:
                if notify_calls == 1:
                    return False, {}, "HTTP 503: Service Unavailable"
                # Worker'ın uçuşta kalan denemesi: test sırayı serbest bırakana kadar bekler.
                await release.wait()
                return True, {"message_id": 9811, "kind": "text", "text": "x",
                              "entities": [], "keyboard": None}, ""
            finally:
                in_flight -= 1

        with mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "notify_offer_with_retry", fake_notify), \
             mock.patch.object(delivery, "delete_account_copy", mock.AsyncMock(return_value=True)), \
             mock.patch.object(delivery, "_NOTIFY_INLINE_RETRY_DELAYS", ()), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            # 1. deneme başarısız → iş kuyrukta.
            await delivery.deliver(rt, ev, "TestKaynak")
            self.assertEqual(notify_calls, 1)
            self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 1)

            # Worker'ı başlat; fake_notify release.wait() içinde UÇUŞTA kalsın.
            worker = asyncio.create_task(delivery.process_notify_retries(rt))
            for _ in range(50):
                if notify_calls >= 2 and in_flight >= 1:
                    break
                await asyncio.sleep(0)
            self.assertEqual(notify_calls, 2)
            self.assertIn(key, appstate.NOTIFY_RETRY_INFLIGHT)

            # Aynı mesaj bu sırada tekrar gelir: deliver() notify ÇAĞIRMAZ.
            ok, _, info = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok)
            self.assertEqual(info["bot_status"], "pending_retry")
            self.assertEqual(notify_calls, 2)  # paralel bildirim yok
            self.assertEqual(account_calls, 1)  # hesap kopyası da yeniden atılmadı

            release.set()
            processed = await worker
            self.assertEqual(processed, 1)
            self.assertEqual(notify_calls, 2)  # yalnızca worker denemesi
            self.assertEqual(max_concurrent, 1)  # asla çakışan iki gönderim yok
            self.assertEqual(appstate.DELIVERY_STATE[key]["bot_status"], "sent")
            self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)
            self.assertEqual(len(appstate.NOTIFY_RETRY_INFLIGHT), 0)

    async def test_durum_shows_inflight_retry_count_separately(self):
        """/durum: gerçek kuyruk ile uçuşta (worker denemesi) olan iş ayrı görünür."""
        rt = _make_runtime()
        for chat_id in (1, 2):
            appstate.DELIVERY_STATE[(-1001, chat_id)] = {
                "account_status": "sent", "bot_status": "pending_retry",
                "bot_attempts": 1, "bot_error": "",
            }
            delivery._notify_retry_enqueue(
                (-1001, chat_id), rt, _fake_event(-1001, chat_id), "TestKaynak",
            )
        # İkinci işi worker uçuşuna al.
        job = appstate.NOTIFY_RETRY_QUEUE.pop((-1001, 2))
        appstate.NOTIFY_RETRY_INFLIGHT.add((-1001, 2))
        text = statusreport.build_status_text({"source_chats": []}, connected=True)
        self.assertIn("gerçek kuyruk 1", text)   # yalnızca kuyrukta bekleyen
        self.assertIn("uçuşta 1", text)          # worker denemesi ayrı sayaç
        self.assertIn("tekrar bekleyen 2", text)  # RAM toplamı (pending) eski formülle
        appstate.NOTIFY_RETRY_INFLIGHT.discard((-1001, 2))
        delivery._notify_retry_requeue((-1001, 2), job)
        text = statusreport.build_status_text({"source_chats": []}, connected=True)
        self.assertIn("gerçek kuyruk 2", text)
        self.assertIn("uçuşta 0", text)

    async def test_durum_reports_real_queue_failed_and_ambiguous_separately(self):
        """RAM durumları tek başına retry kuyruğu gibi sunulmaz; üçlü ayrım görünür."""
        appstate.DELIVERY_STATE[(-1001, 1)] = {"account_status": "sent", "bot_status": "failed"}
        appstate.DELIVERY_STATE[(-1001, 2)] = {"account_status": "sent", "bot_status": "ambiguous"}
        appstate.DELIVERY_STATE[(-1001, 3)] = _pending_state()
        delivery._notify_retry_enqueue(
            (-1001, 3), _make_runtime(), _fake_event(-1001, 3), "TestKaynak",
        )
        text = statusreport.build_status_text({"source_chats": []}, connected=True)
        # Tekrar bekleyen = yalnızca bot pending_retry (failed sayaç dışı);
        # belirsiz durum, gerçek kuyruk ve başarısız durum birbirinden bağımsız.
        self.assertIn("tekrar bekleyen 1", text)
        self.assertIn("belirsiz durum 1", text)         # bot ambiguous
        self.assertIn("gerçek kuyruk 1", text)          # gerçekten denenecek iş
        self.assertIn("başarısız durum 1", text)        # kesinleşmiş başarısız (failed)
        # Boş kuyruk ayrıca ölçülebilir:
        appstate.NOTIFY_RETRY_QUEUE.clear()
        text2 = statusreport.build_status_text({"source_chats": []}, connected=True)
        self.assertIn("gerçek kuyruk 0", text2)
        self.assertIn("tekrar bekleyen 1", text2)       # state sayımı kuyruktan bağımsız


    async def test_durum_retry_waiting_counts_only_pending_bot_states(self):
        """retry_waiting yalnızca bot pending_retry sayar; diğer sayaçlar bağımsız."""
        # failed kayıt: tekrar bekleyen sayısını ARTIRMAZ (başarısız durumda).
        appstate.DELIVERY_STATE[(-1001, 1)] = {
            "account_status": "sent", "bot_status": "failed",
        }
        # Hesap belirsiz + bot pending: SAYILMALI (hesap durumu fark etmez).
        appstate.DELIVERY_STATE[(-1001, 2)] = {
            "account_status": "ambiguous", "bot_status": "pending_retry",
        }
        # Hesap sent + bot ambiguous: tekrar bekleyene girmez (belirsiz durum).
        appstate.DELIVERY_STATE[(-1001, 3)] = {
            "account_status": "sent", "bot_status": "ambiguous",
        }
        # Hesap none + bot pending (hızlı bildirim yolu): SAYILMALI.
        appstate.DELIVERY_STATE[(-1001, 4)] = {
            "account_status": "none", "bot_status": "pending_retry",
        }
        # Kuyruk/inflight sayaçları state'ten değil kuyruktan ölçülür:
        rt = _make_runtime()
        delivery._notify_retry_enqueue(
            (-1001, 5), rt, _fake_event(-1001, 5), "TestKaynak",
        )
        appstate.NOTIFY_RETRY_INFLIGHT.add((-1001, 6))
        text = statusreport.build_status_text({"source_chats": []}, connected=True)
        self.assertIn("tekrar bekleyen 2", text)    # yalnızca bot pending (2 ve 4)
        self.assertIn("belirsiz durum 1", text)     # yalnızca bot ambiguous (3)
        self.assertIn("gerçek kuyruk 1", text)      # yalnızca kuyuktaki iş (5)
        self.assertIn("uçuşta 1", text)             # yalnızca worker denemesi (6)
        self.assertIn("başarısız durum 1", text)    # yalnızca failed (1)
        # Bağımsızlık: failed'ı pending'e çevirince tekrar bekleyen artar,
        # kuyruk/uçuşta değişmez.
        appstate.DELIVERY_STATE[(-1001, 1)]["bot_status"] = "pending_retry"
        text2 = statusreport.build_status_text({"source_chats": []}, connected=True)
        self.assertIn("tekrar bekleyen 3", text2)
        self.assertIn("başarısız durum 0", text2)
        self.assertIn("gerçek kuyruk 1", text2)
        self.assertIn("uçuşta 1", text2)


class SchedulerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_appstate()

    def tearDown(self):
        _reset_appstate()

    async def test_retry_attempt_honors_429_via_central_scheduler(self):
        """Kuyruk denemesi 429'u telegram_retry scheduler'ında bekler; kendi beklemez."""
        rt = _make_runtime()
        ev = _fake_event(-1001, 704, "Kahve 250 TL")
        key = (-1001, 704)
        appstate.DELIVERY_STATE[key] = _pending_state(bot_error="HTTP 503: warmup")
        delivery._notify_retry_enqueue(key, rt, ev, "TestKaynak")
        clock = _VirtualClock()
        urlopen_calls = {"n": 0}

        def fake_urlopen(*_a, **_k):
            urlopen_calls["n"] += 1
            if urlopen_calls["n"] == 1:
                body = json.dumps({
                    "ok": False, "error_code": 429,
                    "description": "Too Many Requests: retry after 1",
                    "parameters": {"retry_after": 1},
                }).encode()
                raise urllib.error.HTTPError(
                    "https://api.telegram.org", 429, "Too Many Requests", {}, io.BytesIO(body),
                )
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": 7404}})

        with mock.patch.object(telegram_retry.time, "monotonic", clock.monotonic), \
             mock.patch.object(telegram_retry.asyncio, "sleep", clock.sleep), \
             mock.patch.object(botapi.urllib.request, "urlopen", fake_urlopen), \
             mock.patch.object(delivery, "delete_account_copy", mock.AsyncMock(return_value=True)):
            started = clock.now
            processed = await delivery.process_notify_retries(rt, ignore_due=True)
            self.assertEqual(processed, 1)
            #429 retry_after=1 → scheduler tam bekleme (1 + 0.25 sn) uyguladı.
            self.assertGreaterEqual(clock.now - started, 1.25)

        self.assertEqual(appstate.DELIVERY_STATE[key]["bot_status"], "sent")
        stats = telegram_retry.gate_stats(appstate.NOTIFY_BOT_TOKEN)
        self.assertEqual(stats["rate_limit_count"], 1)
        self.assertGreaterEqual(stats["by_class_sent"].get("notification", 0), 1)
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)


class AmbiguitySafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_appstate()

    def tearDown(self):
        _reset_appstate()

    async def test_ambiguous_bot_result_never_queued_or_blindly_retried(self):
        rt = _make_runtime()
        ev = _fake_event(-1001, 705, "Monitör 3000 TL")
        key = (-1001, 705)
        ping_calls = 0
        account_calls = 0

        async def fake_ping(*_a, **_k):
            nonlocal ping_calls
            ping_calls += 1
            return botapi.BotSendResult(False, "TimeoutError", ambiguous=True)

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            return SimpleNamespace(id=9005, raw_text="Monitör 3000 TL", entities=[])

        with mock.patch.object(delivery.botapi, "send_bot_ping", fake_ping), \
             mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            ok1, _, info1 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok1)
            self.assertEqual(info1["bot_status"], "ambiguous")
            self.assertEqual(appstate.DELIVERY_STATE[key]["bot_status"], "ambiguous")
            self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)  # kuyruğa girmez
            self.assertEqual(appstate.STATS["notification_ambiguous"], 1)

            processed = await delivery.process_notify_retries(rt)
            self.assertEqual(processed, 0)
            self.assertEqual(ping_calls, 1)  # körlemesine tekrar yok

            ok2, _, info2 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok2)
            self.assertEqual(info2["bot_status"], "ambiguous")
            self.assertEqual(ping_calls, 1)
            self.assertEqual(account_calls, 1)

    async def test_cancel_during_retry_marks_ambiguous_and_drops_job(self):
        rt = _make_runtime()
        ev = _fake_event(-1001, 706, "Hoparlör 700 TL")
        key = (-1001, 706)
        appstate.DELIVERY_STATE[key] = _pending_state()
        delivery._notify_retry_enqueue(key, rt, ev, "TestKaynak")

        async def cancelled_notify(*_a, **_k):
            raise asyncio.CancelledError()

        with mock.patch.object(delivery, "notify_offer_with_retry", cancelled_notify):
            with self.assertRaises(asyncio.CancelledError):
                await delivery.process_notify_retries(rt)

        state = appstate.DELIVERY_STATE[key]
        self.assertEqual(state["bot_status"], "ambiguous")  # sonuç belirsiz → tekrar yok
        self.assertEqual(state["bot_error"], "interrupted")
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)
        self.assertEqual(len(appstate.NOTIFY_RETRY_INFLIGHT), 0)
        # İkinci çağrıda kuyruk boş: tekrar deneme oluşmaz.
        with mock.patch.object(delivery, "notify_offer_with_retry",
                               mock.AsyncMock(side_effect=AssertionError("tekrar denenmemeli"))):
            self.assertEqual(await delivery.process_notify_retries(rt), 0)


class LifecycleIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_appstate()

    def tearDown(self):
        _reset_appstate()

    async def test_checkpoint_rejects_while_retry_attempt_in_flight(self):
        """Update checkpoint, uçuşta olan retry denemesini yarıda bırakmaz."""
        rt = _make_runtime()
        appstate.NOTIFY_RETRY_INFLIGHT.add((-1001, 707))
        with mock.patch.object(
            lifecycle.pollcursor, "cursor_persist_for_restart",
            mock.AsyncMock(return_value=(True, "ok")),
        ) as persist:
            ok = await lifecycle.prepare_scheduled_restart(rt, drain_timeout=0.3, require_drained=True)
            self.assertFalse(ok)
            self.assertIn("drain_timeout", rt.shutdown_note)
            self.assertIn("notify retries", rt.shutdown_note)
            persist.assert_not_awaited()
            self.assertFalse(appstate.RESTARTING)  # iptal edilen checkpoint → eski süreç resume

            # Deneme bitince checkpoint geçer.
            appstate.NOTIFY_RETRY_INFLIGHT.discard((-1001, 707))
            ok2 = await lifecycle.prepare_scheduled_restart(rt, drain_timeout=0.3, require_drained=True)
            self.assertTrue(ok2)
            persist.assert_awaited_once()

    async def test_retry_processor_pauses_during_restart_and_resumes_after_cancel(self):
        """RESTARTING sırasında yeni deneme başlamaz; checkpoint iptaliyle kuyruk yaşar."""
        rt = _make_runtime()
        ev = _fake_event(-1001, 708, "Çay 50 TL")
        key = (-1001, 708)
        notify_calls = 0

        async def fake_notify(_rt, _ev, _src):
            nonlocal notify_calls
            notify_calls += 1
            return True, {"message_id": 7508, "kind": "text", "text": "x",
                          "entities": [], "keyboard": None}, ""

        with mock.patch.object(delivery, "notify_offer_with_retry", fake_notify), \
             mock.patch.object(delivery, "delete_account_copy", mock.AsyncMock(return_value=True)):
            appstate.DELIVERY_STATE[key] = _pending_state()
            delivery._notify_retry_enqueue(key, rt, ev, "TestKaynak")

            appstate.RESTARTING = True  # checkpoint hazırlandı / restart drain
            self.assertEqual(await delivery.process_notify_retries(rt), 0)
            self.assertEqual(notify_calls, 0)  # drain'de yeni deneme yok
            self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 1)  # iş kaybolmadı

            # Kapanış flush'ı kuralı yalnızca bilinçli olarak aşar (force).
            processed = await delivery.process_notify_retries(rt, force=True, ignore_due=True)
            self.assertEqual(processed, 1)
            self.assertEqual(notify_calls, 1)
            self.assertEqual(appstate.DELIVERY_STATE[key]["bot_status"], "sent")

            # Checkpoint iptal edildi: eski süreç dinlemeye devam eder, kuyruk yaşar.
            appstate.RESTARTING = False
            ev2 = _fake_event(-1001, 709, "Çay 60 TL")
            appstate.DELIVERY_STATE[(-1001, 709)] = _pending_state()
            delivery._notify_retry_enqueue((-1001, 709), rt, ev2, "TestKaynak")
            self.assertEqual(await delivery.process_notify_retries(rt), 1)
            self.assertEqual(appstate.DELIVERY_STATE[(-1001, 709)]["bot_status"], "sent")

    async def test_shutdown_flush_attempts_queued_retry_before_cursor_persist(self):
        """restart/SIGTERM öncesi kuyruk tek kez denenir; persist flush'tan SONRA yazılır."""
        rt = _make_runtime()
        ev = _fake_event(-1001, 710, "Mouse 450 TL")
        key = (-1001, 710)
        order: list[str] = []

        async def fake_notify(_rt, _ev, _src):
            order.append("retry")
            return True, {"message_id": 7610, "kind": "text", "text": "x",
                          "entities": [], "keyboard": None}, ""

        async def fake_persist(_store):
            order.append("persist")
            return True, "ok"

        with mock.patch.object(delivery, "notify_offer_with_retry", fake_notify), \
             mock.patch.object(delivery, "delete_account_copy", mock.AsyncMock(return_value=True)), \
             mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart", fake_persist):
            appstate.DELIVERY_STATE[key] = _pending_state()
            delivery._notify_retry_enqueue(key, rt, ev, "TestKaynak")

            ok = await lifecycle.prepare_scheduled_restart(
                rt, drain_timeout=1.0, notify_flush_budget=2.0,
            )
            self.assertTrue(ok)

        self.assertEqual(order, ["retry", "persist"])
        self.assertEqual(appstate.DELIVERY_STATE[key]["bot_status"], "sent")
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)
        self.assertTrue(rt.shutdown_prepared)

    async def test_shutdown_flush_budget_cancels_hanging_attempt_as_ambiguous(self):
        """Bütçe dolan flush denemesi iptal edilir ve belirsiz kaydedilir (körlemesine tekrar yok)."""
        rt = _make_runtime()
        ev = _fake_event(-1001, 711, "Priz 90 TL")
        key = (-1001, 711)
        started = asyncio.Event()

        async def hanging_notify(*_a, **_k):
            started.set()
            await asyncio.sleep(60)

        with mock.patch.object(delivery, "notify_offer_with_retry", hanging_notify), \
             mock.patch.object(
                 lifecycle.pollcursor, "cursor_persist_for_restart",
                 mock.AsyncMock(return_value=(True, "ok")),
             ):
            appstate.DELIVERY_STATE[key] = _pending_state()
            delivery._notify_retry_enqueue(key, rt, ev, "TestKaynak")
            ok = await lifecycle.prepare_scheduled_restart(
                rt, drain_timeout=0.5, notify_flush_budget=0.1,
            )
            self.assertTrue(ok)  # flush hatası restart'i engellemez

        self.assertTrue(started.is_set())
        self.assertEqual(appstate.DELIVERY_STATE[key]["bot_status"], "ambiguous")
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)
        self.assertEqual(len(appstate.NOTIFY_RETRY_INFLIGHT), 0)


class QueueLimitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_appstate()

    def tearDown(self):
        _reset_appstate()

    def test_queue_bound_drops_oldest_and_deduplicates(self):
        rt = _make_runtime()
        cap = appstate.NOTIFY_RETRY_MAX
        for i in range(cap + 5):
            delivery._notify_retry_enqueue((-1001, 1000 + i), rt, _fake_event(-1001, 1000 + i), "Kaynak")
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), cap)
        self.assertNotIn((-1001, 1000), appstate.NOTIFY_RETRY_QUEUE)          # en eski 5 düştü
        self.assertNotIn((-1001, 1004), appstate.NOTIFY_RETRY_QUEUE)
        self.assertIn((-1001, 1005), appstate.NOTIFY_RETRY_QUEUE)
        self.assertIn((-1001, 1004 + cap), appstate.NOTIFY_RETRY_QUEUE)
        # Aynı mesaj tekrar enqueue edilmez.
        delivery._notify_retry_enqueue((-1001, 1004 + cap), rt, _fake_event(-1001, 1), "Kaynak")
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), cap)

    async def test_attempts_exhaustion_marks_failed_and_clears_queue(self):
        rt = _make_runtime()
        ev = _fake_event(-1001, 712, "Lamba 30 TL")
        key = (-1001, 712)
        appstate.DELIVERY_STATE[key] = _pending_state()
        delivery._notify_retry_enqueue(key, rt, ev, "TestKaynak")
        appstate.NOTIFY_RETRY_QUEUE[key]["attempts"] = delivery._NOTIFY_RETRY_MAX_ATTEMPTS - 1

        async def always_502(*_a, **_k):
            return False, {}, "HTTP 502: bad gateway"

        with mock.patch.object(delivery, "notify_offer_with_retry", always_502):
            processed = await delivery.process_notify_retries(rt)
        self.assertEqual(processed, 1)

        state = appstate.DELIVERY_STATE[key]
        self.assertEqual(state["bot_status"], "failed")  # sınırsız tekrar yok
        self.assertIn("yeniden deneme sınırı", state["bot_error"])
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)
        self.assertEqual(appstate.STATS["notification_failed"], 1)

        # Kuyrukta olmayan başarısız durum /durum'da "başarısız durum" olarak görünür.
        text = statusreport.build_status_text({"source_chats": []}, connected=True)
        self.assertIn("gerçek kuyruk 0", text)
        self.assertIn("başarısız durum 1", text)

    async def test_stale_job_is_dropped_without_sending(self):
        rt = _make_runtime()
        ev = _fake_event(-1001, 713, "Su 5 TL")
        key = (-1001, 713)
        appstate.DELIVERY_STATE[key] = _pending_state()
        delivery._notify_retry_enqueue(key, rt, ev, "TestKaynak")
        appstate.DELIVERY_STATE.pop(key, None)  # durum başka yoldan değişti

        async def must_not_run(*_a, **_k):
            raise AssertionError("bayat iş gönderilmemeli")

        with mock.patch.object(delivery, "notify_offer_with_retry", must_not_run):
            await delivery.process_notify_retries(rt)
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)

    async def test_terminal_states_dequeue_via_save(self):
        """pending_retry dışına çıkan durum kaydı kuyruğu otomatik temizler."""
        rt = _make_runtime()
        key = (-1001, 714)
        appstate.DELIVERY_STATE[key] = _pending_state()
        delivery._notify_retry_enqueue(key, rt, _fake_event(-1001, 714), "Kaynak")
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 1)
        delivery._save_delivery_state(key, _pending_state(bot_status="sent"))
        self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)


class AccountChainAmbiguityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_appstate()
        appstate.DELIVERY_CHAIN = ["copy", "text"]

    def tearDown(self):
        _reset_appstate()

    async def test_ambiguous_account_transport_error_stops_chain_without_duplicate(self):
        """Belirsiz hesap gönderimi zinciri durdurur; sonraki yoldan ikinci kopya gitmez."""
        rt = _make_runtime()
        ev = _fake_event(-1001, 715, "Çanta 200 TL")
        key = (-1001, 715)
        attempted: list[str] = []
        notify_calls = 0

        async def fake_send_account(_rt, mode, _ev):
            attempted.append(mode)
            if mode == "copy":
                raise TimeoutError("read timed out")  # belirsiz: istek ulaşmış olabilir
            return SimpleNamespace(id=9100, raw_text="Çanta 200 TL", entities=[])

        async def fake_notify(_rt, _ev, _src):
            nonlocal notify_calls
            notify_calls += 1
            return True, {"message_id": 7715, "kind": "text", "text": "x",
                          "entities": [], "keyboard": None}, ""

        with mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "notify_offer_with_retry", fake_notify), \
             mock.patch.object(delivery, "delete_account_copy", mock.AsyncMock(return_value=True)), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            ok1, mode1, info1 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok1)
            self.assertEqual(mode1, "copy")
            self.assertEqual(attempted, ["copy"])  # 'text' yedekine DÜŞÜLMEDİ → çift kopya yok
            self.assertEqual(info1["account_status"], "ambiguous")
            self.assertEqual(info1["bot_status"], "sent")
            self.assertEqual(appstate.STATS["forwarded"], 0)  # kesin gönderim sayılmadı

            state = appstate.DELIVERY_STATE[key]
            self.assertEqual(state["account_status"], "ambiguous")
            self.assertEqual(state["bot_status"], "sent")
            self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)

            # İkinci deliver(): hesap kopyası (belirsiz de olsa) TEKRAR GÖNDERİLMEZ.
            ok2, _, info2 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok2)
            self.assertEqual(attempted, ["copy"])
            self.assertEqual(notify_calls, 1)  # bot bildirimi de tekrarlanmadı
            self.assertEqual(info2["account_status"], "ambiguous")

    async def test_definite_account_error_still_falls_back_to_next_mode(self):
        """Kesin hatalarda mevcut fallback zinciri aynen sürer (davranış değişmedi)."""
        rt = _make_runtime()
        ev = _fake_event(-1001, 716, "Gömlek 120 TL")
        attempted: list[str] = []

        async def fake_send_account(_rt, mode, _ev):
            attempted.append(mode)
            if mode == "copy":
                raise RuntimeError("telethon down")
            return SimpleNamespace(id=9200, raw_text="Gömlek 120 TL", entities=[])

        async def fake_notify(*_a, **_k):
            return True, {"message_id": 7816, "kind": "text", "text": "x",
                          "entities": [], "keyboard": None}, ""

        with mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "notify_offer_with_retry", fake_notify), \
             mock.patch.object(delivery, "delete_account_copy", mock.AsyncMock(return_value=True)), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            ok, mode, info = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok)
            self.assertEqual(attempted, ["copy", "text"])  # kesin hata → yedek yol denenir
            self.assertEqual(mode, "text")
            self.assertEqual(info["account_status"], "sent")


if __name__ == "__main__":
    unittest.main()
