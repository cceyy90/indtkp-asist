"""Telegram bağlantı dayanıklılığı testleri.

Kapsam: ilk bağlantının geçici ağ hatalarında kapanmadan artan beklemeyle
yeniden denenmesi, çalışma sırasında kopan bağlantının mevcut dinleyici ve
arka plan görevleri mükerrer başlamadan yeniden kurulması, bağlantı bekleme
döngüsünde /restart ve SIGTERM'in kaybolmaması, oturum hatalarının sonsuz
deneme yerine açık raporlanması ve bağlantı dışı hataların süzülmemesi.

Çalıştırma:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import os
import signal
import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import appstate  # noqa: E402
import bot  # noqa: E402
import gitops  # noqa: E402
import lifecycle  # noqa: E402
import pollcursor  # noqa: E402
import startup  # noqa: E402
import systemd_notify  # noqa: E402
import test_integration as ti  # noqa: E402
import updateflow  # noqa: E402
from commandtext import ConfigStore  # noqa: E402
from telethon import errors as tg_errors  # noqa: E402


class FlakyClient(ti.FakeClient):
    """``connect``/``run_until_disconnected`` davranışı programlanabilir sahte istemci.

    ``connect_failures``: connect sırasında sırayla fırlatılacak istisnalar.
    ``run_actions``: her ``run_until_disconnected`` çağrısı için istisna örneği
    (fırlatılır) ya da ``async action(client)`` (çalıştırılır); liste bitince
    temiz dönüş = kontrollü kapanış.
    """

    def __init__(self, *args, connect_failures=(), run_actions=(), authorized=True,
                 connect_hooks=(), on_disconnect=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.connect_failures = list(connect_failures)
        self.run_actions = list(run_actions)
        self.authorized = authorized
        self.connect_calls = 0
        self.run_calls = 0
        self.disconnect_calls = 0
        self.connect_hooks = list(connect_hooks)  # connect başında çağrılan async işlevler (client)
        self.on_disconnect = on_disconnect  # disconnect sırasında çağrılan kayıt işlevi

    async def connect(self):
        self.connect_calls += 1
        for hook in list(self.connect_hooks):
            await hook(self)
        if self.connect_failures:
            raise self.connect_failures.pop(0)
        return True

    async def is_user_authorized(self):
        return self.authorized

    async def disconnect(self):
        self.disconnect_calls += 1
        if self.on_disconnect is not None:
            self.on_disconnect()

    async def run_until_disconnected(self):
        self.run_calls += 1
        if self.run_actions:
            action = self.run_actions.pop(0)
            if isinstance(action, BaseException):
                raise action
            await action(self)


class ConnectionResilienceTest(ti.MainHarness, unittest.TestCase):
    """main() seviyesinde bağlantı kopma/yeniden bağlanma senaryoları."""

    def setUp(self):
        ti.reset_state()
        self.created = []
        self.config_path = self._write_config()
        self.addCleanup(os.unlink, self.config_path)
        self.addCleanup(ti.reset_state)

    def _factory(self, **client_kwargs):
        def factory(*args, **kwargs):
            client = FlakyClient(*args, **{**client_kwargs, **kwargs})
            self.created.append(client)
            return client
        return factory

    def _run(self, factory):
        with mock.patch.dict(os.environ, ti.BASE_ENV, clear=False), \
             mock.patch.object(bot, "TelegramClient", factory), \
             mock.patch.object(bot, "StringSession", lambda *a, **k: object()):
            return asyncio.run(bot.main(["--config", self.config_path]))

    def _fast_backoff(self, delay=0.001):
        """Beklemeleri kısaltırken deneme sırasını kaydeden aralık işlevi."""
        attempts = []

        def backoff(attempt):
            attempts.append(attempt)
            return delay

        return attempts, backoff

    # --- 1. ilk bağlantı: birkaç timeout, ardından başarı ---------------------

    def test_initial_connect_timeouts_then_success_without_process_exit(self):
        """Geçici ağ hataları süreci kapatmaz; artan beklemeyle yeniden denenir."""
        attempts, backoff = self._fast_backoff()
        counts = {"tracker": 0, "caches": 0}
        real_tracker, real_caches = startup.start_product_tracker, startup.prepare_caches

        def counted_tracker(rt):
            counts["tracker"] += 1
            return real_tracker(rt)

        async def counted_caches(rt):
            counts["caches"] += 1
            return await real_caches(rt)

        factory = self._factory(connect_failures=[TimeoutError("zaman aşımı"),
                                                  ConnectionError("ağ kesildi"),
                                                  OSError("ağ yok")])
        with mock.patch.object(bot, "connect_backoff_seconds", side_effect=backoff), \
             mock.patch.object(startup, "start_product_tracker", counted_tracker), \
             mock.patch.object(startup, "prepare_caches", counted_caches):
            code = self._run(factory)
        self.assertEqual(code, 0)
        client = self.created[0]
        self.assertEqual(client.connect_calls, 4, "3 hata + 1 başarılı bağlantı")
        self.assertEqual(attempts, [0, 1, 2], "denemeler artan bekleme sırasını izlemeli")
        self.assertEqual(counts, {"tracker": 1, "caches": 1})
        self.assertEqual(len(client.handlers), 3)

        # Bağlantı kurulunca kaynak akışı sağlıklı: mesaj iletilir.
        source_id = next(iter(appstate.SOURCE_IDS))
        asyncio.run(client.handlers[1][1](ti.FakeEvent(source_id, 5, "çay")))
        self.assertEqual(len(client.delivered), 1)

    # --- 2. çalışma sırasında kopma ve yeniden bağlanma -----------------------

    def test_connection_drop_reconnects_without_restarting_setup(self):
        """Kopan bağlantı yeniden kurulur; dinleyici ve görevler mükerrer başlamaz."""
        counts = {"tracker": 0, "caches": 0, "tasks": 0}
        real_tracker, real_caches = startup.start_product_tracker, startup.prepare_caches
        real_tasks = lifecycle.start_background_tasks

        def counted_tracker(rt):
            counts["tracker"] += 1
            return real_tracker(rt)

        async def counted_caches(rt):
            counts["caches"] += 1
            return await real_caches(rt)

        def counted_tasks(*args, **kwargs):
            counts["tasks"] += 1
            return real_tasks(*args, **kwargs)

        async def deliver_after_reconnect(client):
            source_id = next(iter(appstate.SOURCE_IDS))
            await client.handlers[1][1](ti.FakeEvent(source_id, 5, "çay"))

        factory = self._factory(run_actions=[ConnectionError("bağlantı koptu"),
                                            deliver_after_reconnect])
        with mock.patch.object(bot, "connect_backoff_seconds", lambda attempt: 0.001), \
             mock.patch.object(startup, "start_product_tracker", counted_tracker), \
             mock.patch.object(startup, "prepare_caches", counted_caches), \
             mock.patch.object(lifecycle, "start_background_tasks", counted_tasks):
            code = self._run(factory)
        self.assertEqual(code, 0)
        client = self.created[0]
        self.assertEqual(client.connect_calls, 2, "kopma sonrası tek yeniden bağlanma")
        self.assertEqual(client.run_calls, 2)
        self.assertEqual(len(client.handlers), 3, "dinleyiciler yeniden kurulmamalı")
        self.assertEqual(counts, {"tracker": 1, "caches": 1, "tasks": 1},
                         "açılış adımları ve arka plan görevleri tek sefer kurulmalı")
        self.assertEqual(len(client.delivered), 1, "yeniden bağlandıktan sonra akış sağlıklı")

    # --- 3. yeniden bağlantı sırasında /restart -------------------------------

    def test_restart_request_during_reconnect_wait_is_not_lost(self):
        """/restart isteği yeniden bağlanma bekleme döngüsünde kaybolmaz."""
        fired = []

        async def drop_and_schedule_restart(client):
            async def fire():
                await asyncio.sleep(0.05)
                event = ti.FakeEvent(ti.GROUP_ID, ti.ADMIN_ID, "/restart")
                await client.handlers[0][1](event)
                fired.append(True)

            asyncio.get_running_loop().create_task(fire())
            raise ConnectionError("bağlantı koptu")

        persist_calls = []

        async def fake_persist(_store):
            persist_calls.append(1)
            return True, "yedek alındı"

        factory = self._factory(run_actions=[drop_and_schedule_restart])
        with mock.patch.object(bot, "connect_backoff_seconds", lambda attempt: 30.0), \
             mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart", fake_persist), \
             mock.patch.object(gitops, "is_server_deployment", return_value=True), \
             mock.patch.object(updateflow, "try_acquire_maintenance_lock", return_value=(123, None)), \
             mock.patch.object(updateflow, "release_maintenance_lock"):
            code = self._run(factory)
        self.assertEqual(code, 0)
        self.assertEqual(fired, [True])
        self.assertEqual(persist_calls, [1], "cursor /restart ile bir kez kaydedilmeli")
        client = self.created[0]
        self.assertEqual(client.disconnect_calls, 1, "kontrollü çıkış disconnect'i yapmalı")
        self.assertEqual(client.connect_calls, 1, "bekleme istekle kesildiği için ek bağlantı yok")
        self.assertEqual(client.run_calls, 1)

    # --- 4. SIGTERM: güvenli kapanış ve cursor kaydı --------------------------

    def _fire_sigterm_once(self):
        """SIGTERM'i gerçek sinyal yoluyla bir kez gönderir (handler korumalı)."""
        state = {"fired": False}

        async def hook(_client):
            if state["fired"]:
                return
            state["fired"] = True
            handler = signal.getsignal(signal.SIGTERM)
            if handler in (signal.SIG_DFL, signal.SIG_IGN):
                raise AssertionError("SIGTERM handler kayıtlı değil")
            os.kill(os.getpid(), signal.SIGTERM)

        return hook

    def test_sigterm_during_connection_wait_saves_cursor_and_exits(self):
        """Bağlantı beklerken gelen SIGTERM güvenli kapanış + cursor kaydı yapar."""
        trace = []

        async def fake_persist(_store):
            trace.append("persist")
            return True, "yedek alındı"

        factory = self._factory(connect_failures=[TimeoutError("ağ yok"), TimeoutError("ağ yok")],
                                connect_hooks=[self._fire_sigterm_once()],
                                on_disconnect=lambda: trace.append("disconnect"))
        with mock.patch.object(bot, "connect_backoff_seconds", lambda attempt: 0.5), \
             mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart", fake_persist):
            code = self._run(factory)
        self.assertEqual(code, 0)
        # Sıra, bağlantı kurulumu artık kendi görevinde koştuğu için kapanış
        # zinciriyle yarışabilir; garantili olan içeriktir: başarısız denemenin
        # temizlik disconnect'i + SIGTERM'in cursor kaydı + güvenli kapanış
        # disconnect'i, birer kez.
        self.assertEqual(sorted(trace), ["disconnect", "disconnect", "persist"],
                         "deneme temizliği → SIGTERM cursor kaydı → güvenli kapanış disconnect'i")
        self.assertEqual(trace.count("persist"), 1, "cursor SIGTERM kapanışında bir kez kaydedilmeli")

    def test_sigterm_while_listening_saves_cursor_and_exits(self):
        """Dinleme sırasında gelen SIGTERM aynı hazırlık-öncesi-kesme protokolünü kullanır."""
        persist_calls = []

        async def fake_persist(_store):
            persist_calls.append(1)
            return True, "yedek alındı"

        hook = self._fire_sigterm_once()

        async def listen_then_sigterm(client):
            await hook(client)
            await asyncio.sleep(0.3)  # graceful kapanış görevi çalışabilsin

        factory = self._factory(run_actions=[listen_then_sigterm])
        with mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart", fake_persist):
            code = self._run(factory)
        self.assertEqual(code, 0)
        self.assertEqual(persist_calls, [1])
        self.assertEqual(self.created[0].disconnect_calls, 1)

    # --- 5. yetkisiz/bozuk oturum: sonsuz deneme yok, açık rapor ---------------

    def test_unauthorized_session_exits_clearly_without_retry(self):
        """is_user_authorized False ise süreç bir denemede açık mesajla durur."""
        factory = self._factory(authorized=False)
        with self.assertRaises(SystemExit) as ctx:
            self._run(factory)
        self.assertIn("SESSION_STRING", str(ctx.exception))
        self.assertEqual(self.created[0].connect_calls, 1, "yetkisiz oturumda yeniden deneme olmamalı")

    def test_session_rpc_error_exits_clearly_without_retry(self):
        """Bağlantı sırasında oturum hatası (401 ailesi) yeniden denenmez."""
        factory = self._factory(connect_failures=[tg_errors.AuthKeyUnregisteredError(request=None)])
        with self.assertRaises(SystemExit) as ctx:
            self._run(factory)
        self.assertIn("oturum", str(ctx.exception).lower())
        self.assertEqual(self.created[0].connect_calls, 1)

    def test_session_error_during_runtime_reported_without_reconnect_loop(self):
        """Çalışma sırasında oturum geçersizleşirse yeniden bağlanma döngüsüne girilmez."""
        factory = self._factory(run_actions=[tg_errors.SessionRevokedError(request=None)])
        with self.assertRaises(SystemExit) as ctx:
            self._run(factory)
        self.assertIn("SESSION_STRING", str(ctx.exception))
        client = self.created[0]
        self.assertEqual(client.connect_calls, 1)
        self.assertEqual(client.run_calls, 1)

    def test_malformed_session_string_is_reported_before_any_connection(self):
        """Bozuk SESSION_STRING bağlantı kurulmadan açıkça raporlanır."""
        for exc in (ValueError("Not a valid string"), struct.error("unpack requires a buffer")):
            with self.subTest(exc=type(exc).__name__):
                created = []

                def bad_session(value, _exc=exc):
                    raise _exc

                def factory(*args, **kwargs):
                    created.append(FlakyClient(*args, **kwargs))
                    return created[-1]

                with mock.patch.dict(os.environ, ti.BASE_ENV, clear=False), \
                     mock.patch.object(bot, "TelegramClient", factory), \
                     mock.patch.object(bot, "StringSession", bad_session):
                    with self.assertRaises(SystemExit) as ctx:
                        asyncio.run(bot.main(["--config", self.config_path]))
                self.assertIn("SESSION_STRING", str(ctx.exception))
                self.assertEqual(created, [], "istekli istemci hiç kurulmamalı")

    # --- 6. hata ayrıştırması: uygulama hataları süzülmez ---------------------

    def test_non_connection_error_propagates_without_retry(self):
        """Bağlantı dışı uygulama hataları yeniden deneme sebebi değildir."""
        factory = self._factory(connect_failures=[RuntimeError("beklenmeyen uygulama hatası")])
        with self.assertRaises(RuntimeError):
            self._run(factory)
        self.assertEqual(self.created[0].connect_calls, 1)

    # --- 7. temizlik doğrulanamazsa yeniden deneme yok, kontrollü çıkış -------

    def test_unverifiable_cleanup_exits_instead_of_retrying(self):
        """disconnect() hata verirse aynı istemciyle yeniden deneme yapılmaz."""

        class UncleanDisconnectClient(FlakyClient):
            async def disconnect(self):
                self.disconnect_calls += 1
                raise RuntimeError("socket kapatılamadı")

        created = []

        def factory(*args, **kwargs):
            created.append(UncleanDisconnectClient(
                *args, connect_failures=[TimeoutError("ağ yok")], **kwargs))
            return created[-1]

        no_retry = mock.Mock(side_effect=AssertionError("yeniden deneme bekleme planı yapılmamalı"))
        with mock.patch.object(bot, "connect_backoff_seconds", no_retry):
            with self.assertRaises(SystemExit) as ctx:
                self._run(factory)
        self.assertIn("temizlik doğrulanamadı", str(ctx.exception))
        client = created[0]
        self.assertEqual(client.disconnect_calls, 1, "temizlik bir kez denenmeli")
        self.assertEqual(client.connect_calls, 1,
                         "temizlik doğrulanamadan yeniden deneme yapılmamalı")
        no_retry.assert_not_called()

    def test_session_error_with_unverifiable_cleanup_also_exits(self):
        """Oturum hatası yolunda temizlik de başarısız olursa açık hatayla çıkılır."""

        class SessionErrorUncleanClient(FlakyClient):
            async def is_user_authorized(self):
                raise tg_errors.AuthKeyUnregisteredError(request=None)

            async def disconnect(self):
                self.disconnect_calls += 1
                raise RuntimeError("socket kapatılamadı")

        created = []

        def factory(*args, **kwargs):
            created.append(SessionErrorUncleanClient(*args, **kwargs))
            return created[-1]

        with self.assertRaises(SystemExit) as ctx:
            self._run(factory)
        self.assertIn("temizlik doğrulanamadı", str(ctx.exception))
        client = created[0]
        self.assertEqual(client.connect_calls, 1)
        self.assertEqual(client.disconnect_calls, 1,
                         "oturum hatası yolunda da temizlik denenmeli")

    # --- 8. SIGTERM, connect() sürerken: kurulum iptali + başlatma yok -------

    def test_sigterm_during_in_flight_connect_cancels_setup_without_startup(self):
        """SIGTERM connect() sürerken gelirse kurulum iptal edilip tamamlanır; başlatma devam etmez.

        Gerçek TelegramClient + gerçek MTProtoSender (sahte transport) ile iki
        bekleme noktası denenir: taşıma kurulumunda asılı kalma ve el sıkışma
        sonrası ilk RPC'de (InvokeWithLayer) asılı kalma. İkisinde de bağlantı
        kurulum coroutine'i açık kalmadan sonlanmalı, bağlantı kurulumu ve bot
        başlatma akışı devam etmemeli.
        """
        for hang_at in ("transport", "rpc"):
            with self.subTest(hang_at=hang_at):
                ti.reset_state()
                client = make_real_client()
                made = []

                if hang_at == "transport":
                    class HangingTransport(FakeTransport):
                        """connect() süresiz asılı kalan transport; iptali gözlemler."""

                        def __init__(self, *args, **kwargs):
                            super().__init__(*args, **kwargs)
                            made.append(self)
                            self.cancelled_during_connect = False

                        async def connect(self, timeout=None, ssl=None):
                            try:
                                await asyncio.Event().wait()  # ağ kurulumu sürüyor...
                            except asyncio.CancelledError:
                                self.cancelled_during_connect = True
                                raise

                    client._connection = HangingTransport
                else:
                    class ObservedTransport(FakeTransport):
                        def __init__(self, *args, **kwargs):
                            super().__init__(*args, **kwargs)
                            made.append(self)

                    client._connection = ObservedTransport

                get_me_calls = []

                async def spy_get_me(*_args, **_kwargs):
                    get_me_calls.append(1)
                    return SimpleNamespace(id=7)

                client.get_me = spy_get_me  # bağlantı kurulumu devam ederse kaydeder

                persist_calls = []

                async def fake_persist(_store):
                    persist_calls.append(1)
                    return True, "yedek alındı"

                resolve_spy = mock.AsyncMock()

                results = {}

                async def runner():
                    loop = asyncio.get_running_loop()
                    # SIGTERM, connect() sürerken gelsin.
                    loop.call_later(0.05, lambda: os.kill(os.getpid(), signal.SIGTERM))
                    with mock.patch.object(bot, "TelegramClient", lambda *a, **k: client), \
                         mock.patch.object(bot, "StringSession", lambda *a, **k: object()), \
                         mock.patch.object(startup, "resolve_chats", resolve_spy), \
                         mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                                           fake_persist):
                        code = await asyncio.wait_for(bot.main(["--config", self.config_path]), 5)
                    await asyncio.sleep(0)
                    results["code"] = code
                    results["leftovers"] = [
                        t for t in asyncio.all_tasks()
                        if t is not asyncio.current_task() and not t.done()]

                with mock.patch.dict(os.environ, ti.BASE_ENV, clear=False):
                    asyncio.run(runner())

                self.assertEqual(results["code"], 0, "SIGTERM kontrollü çıkış yapmalı")
                self.assertEqual(persist_calls, [1], "kapanış görevi cursor kaydını yapmalı")
                self.assertEqual(get_me_calls, [],
                                 "bağlantı kurulumu kapanıştan sonra devam etmemeli")
                resolve_spy.assert_not_called()
                self.assertEqual(results["leftovers"], [],
                                 "bağlantı kurulum görevi iptal edilip tamamlanmalı; açık görev kalmamalı")
                self.assertFalse(client.is_connected())
                self.assertFalse(client._sender._transport_connected(),
                                 "transport kapanmalı (açık socket kalmamalı)")
                if hang_at == "transport":
                    self.assertTrue(made[0].cancelled_during_connect,
                                    "taşıma kurulum coroutine'i iptal edilerek sonlandırılmalı")
                else:
                    self.assertEqual(client._sender._pending_state, {},
                                     "bekleyen RPC geleceğinin iptali temizlenmiş olmalı")


class BackoffUnitTest(unittest.IsolatedAsyncioTestCase):
    """Bekleme aralığı ve yardımcıların birim testleri."""

    def test_schedule_is_5_10_20_30_60_then_steady_60(self):
        delays = [bot.connect_backoff_seconds(attempt) for attempt in range(8)]
        self.assertEqual(delays, [5, 10, 20, 30, 60, 60, 60, 60])

    class StubClient:
        def __init__(self, failures):
            self.failures = list(failures)
            self.calls = 0

        async def connect(self):
            self.calls += 1
            if self.failures:
                raise self.failures.pop(0)

        async def disconnect(self):
            return None  # sözleşme gereği her TelegramClient'ta vardır

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return SimpleNamespace(id=42)

    async def test_backoff_grows_and_startup_timeout_is_extended(self):
        sleeps, notices = [], []

        async def fake_sleep(seconds):
            sleeps.append(seconds)

        client = self.StubClient([TimeoutError("1"), ConnectionError("2"), OSError("3")])
        with mock.patch.object(systemd_notify, "notify_systemd",
                               side_effect=lambda msg: notices.append(msg) or True):
            me = await bot.connect_with_retry(client, asyncio.Event(), sleep=fake_sleep)
        self.assertEqual(me.id, 42)
        self.assertEqual(client.calls, 4, "3 başarısız deneme + 1 bağlantı")
        self.assertEqual(sleeps, [5.0, 10.0, 20.0], "bekleme aralıkları artmalı")
        self.assertEqual(notices, ["EXTEND_TIMEOUT_USEC=300000000"] * 3,
                         "her beklemede systemd başlangıç zaman aşımı uzatılmalı")

    async def test_restart_request_stops_retry_wait_immediately(self):
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            event.set()  # bekleme sırasında /restart isteği geldi

        event = asyncio.Event()
        client = self.StubClient([TimeoutError("1")])
        me = await bot.connect_with_retry(client, event, sleep=fake_sleep)
        self.assertIsNone(me, "istek bekleme döngüsünde kaybolmamalı")
        self.assertEqual(client.calls, 1)

    async def test_wait_or_restart_returns_early_and_cancels_sleep(self):
        event = asyncio.Event()
        started, cancelled = asyncio.Event(), []

        async def forever(seconds):
            started.set()
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled.append(seconds)
                raise

        waiter = asyncio.create_task(bot.wait_or_restart(event, 3600, sleep=forever))
        await asyncio.wait_for(started.wait(), 1)
        event.set()
        self.assertTrue(await asyncio.wait_for(waiter, 1))
        self.assertEqual(cancelled, [3600], "bekleme görevi temiz iptal edilmeli")


class CursorSnapshotGuardTest(unittest.IsolatedAsyncioTestCase):
    """Erken kapanış snapshot'ı diskteki imleç kayıtlarını silmemeli."""

    def setUp(self):
        appstate.CURSOR_RAM.clear()
        self.addCleanup(appstate.CURSOR_RAM.clear)

    async def test_early_snapshot_never_erases_disk_cursors(self):
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            store = ConfigStore(Path(folder) / "config.json", {"source_cursors": {"-1001": 42}})
            with mock.patch.object(gitops, "save_config", mock.AsyncMock()) as save:
                ok, note = await pollcursor.cursor_persist_for_restart(store)
        self.assertTrue(ok)
        self.assertIn("korundu", note)
        self.assertEqual(store.config["source_cursors"], {"-1001": 42},
                         "RAM yüklenmeden boş snapshot yazılmamalı")
        save.assert_not_awaited()

    async def test_snapshot_still_writes_ram_cursors_after_load(self):
        import tempfile

        pollcursor.cursor_load_from_config({"source_cursors": {"-1001": 42}})
        with tempfile.TemporaryDirectory() as folder:
            store = ConfigStore(Path(folder) / "config.json", {"source_cursors": {"-1001": 42}})
            save = mock.AsyncMock(return_value=(True, "yedek alındı"))
            with mock.patch.object(gitops, "save_config", save):
                ok, _ = await pollcursor.cursor_persist_for_restart(store)
        self.assertTrue(ok)
        save.assert_awaited_once()
        self.assertEqual(store.config["source_cursors"], {"-1001": 42})


class FakeTransport:
    """Gerçek MTProtoSender'ı besleyen, ağ gerektirmeyen sahte transport.

    Telethon'un gerçek bağlantı katmanı sözleşmesini karşılar: ``connect`` /
    ``disconnect`` / ``send`` (coroutine döndüren) / ``recv`` ve ``_connected``.
    """

    def __init__(self, *args, **kwargs):
        self._connected = False
        self.sent = []
        self.disconnect_calls = 0

    async def connect(self, timeout=None, ssl=None):
        self._connected = True

    async def disconnect(self):
        self.disconnect_calls += 1
        self._connected = False

    def send(self, data):
        self.sent.append(data)
        return asyncio.sleep(0)

    async def recv(self):
        await asyncio.Event().wait()  # sonsuz bekleme; disconnect'te iptal edilir


def make_real_client():
    """Gerçek TelegramClient + gerçek MTProtoSender; yalnızca transport sahte."""
    from telethon import TelegramClient
    from telethon.crypto import AuthKey
    from telethon.sessions import StringSession

    session = StringSession()
    session.auth_key = AuthKey(os.urandom(256))  # auth key üretimi atlanır
    client = TelegramClient(session, 12345, "a" * 32)
    client._connection = FakeTransport
    return client


def script_requests(client, behavior):
    """``behavior`` sözlüğüne göre InvokeWithLayer/get_me çağrılarını yönlendirir."""
    def scripted_send(request, **_kwargs):
        if behavior["send"] == "fail":
            raise ConnectionError("el sıkışma sonrası ilk RPC koptu")
        return asyncio.sleep(0)

    async def scripted_get_me():
        return SimpleNamespace(id=7)

    async def scripted_on_login(_user):
        return None

    client._sender.send = scripted_send
    client.get_me = scripted_get_me
    client._on_login = scripted_on_login
    client._authorized = True  # is_user_authorized RPC'sini atla (önbellek yolu)


class RealTelethonLifecycleTest(unittest.IsolatedAsyncioTestCase):
    """1. denetim: başarısız connect() sonrası aynı istemciyle yeniden deneme güvenli mi?

    Gerçek TelegramClient + gerçek MTProtoSender kullanılır; yalnızca transport
    sahtedir. Amaç: Telethon'un yarım kalan bağlantı durumunu ve bu durumun
    temizlik sonrası tam kurulumla kapanmasını doğrulamak.
    """

    def _real_client(self):
        return make_real_client()

    def _script_requests(self, client, behavior):
        script_requests(client, behavior)

    async def test_failed_midway_connect_leaves_half_state_and_cleanup_normalizes_it(self):
        client = self._real_client()
        behavior = {"send": "fail"}
        self._script_requests(client, behavior)
        try:
            # Telethon'un gerçek davranışı: sender "bağlı" kalır, update döngüsü başlamaz.
            with self.assertRaises(ConnectionError):
                await client.connect()
            self.assertTrue(client._sender.is_connected(), "yarım durum: sender hâlâ 'bağlı'")
            self.assertIsNone(client._updates_handle, "yarım durum: update döngüsü hiç başlamadı")
            self.assertIsNotNone(client._sender._send_loop_handle)
            self.assertFalse(client._sender._send_loop_handle.done())

            # Temizlik yarım durumu normalleştirir: döngüler iptal, transport kapalı.
            await bot.cleanup_partial_connection(client)
            self.assertFalse(client._sender.is_connected())
            self.assertTrue(client._sender._send_loop_handle.done(), "gönderme döngüsü iptal edilmeli")
            self.assertTrue(client._sender._recv_loop_handle.done(), "alma döngüsü iptal edilmeli")
            self.assertFalse(client._sender._transport_connected(),
                             "transport kapanmalı (açık socket kalmamalı)")

            # Aynı istemci üzerinde yeniden deneme TAM kurulum yapar.
            behavior["send"] = "ok"
            me = await bot.connect_with_retry(client, asyncio.Event(), sleep=asyncio.sleep)
            self.assertEqual(me.id, 7)
            self.assertTrue(client._sender.is_connected())
            self.assertIsInstance(client._updates_handle, asyncio.Task)
            self.assertFalse(client._updates_handle.done(), "update döngüsü yeniden kurulmalı")
            self.assertFalse(client._keepalive_handle.done(), "keepalive döngüsü yeniden kurulmalı")
        finally:
            await client.disconnect()
        self.assertFalse(client._sender._transport_connected())

    async def test_connect_with_retry_cleans_up_before_retrying_on_real_client(self):
        client = self._real_client()
        behavior = {"send": "fail"}
        self._script_requests(client, behavior)
        observed = []

        async def backoff_and_observe(_seconds):
            observed.append((client._sender.is_connected(), client._sender._transport_connected()))
            behavior["send"] = "ok"

        try:
            me = await bot.connect_with_retry(client, asyncio.Event(), sleep=backoff_and_observe)
            self.assertEqual(me.id, 7)
            self.assertEqual(observed, [(False, False)],
                             "yeniden denemeden önce yarım durum temizlenmeli (sender kapalı, transport kapalı)")
            self.assertFalse(client._updates_handle.done())
        finally:
            await client.disconnect()

    async def test_session_error_path_cleans_up_before_exiting(self):
        client = self._real_client()

        def scripted_send(request):
            raise tg_errors.AuthKeyUnregisteredError(request=None)

        client._sender.send = scripted_send
        client._authorized = True
        with self.assertRaises(SystemExit) as ctx:
            await bot.connect_with_retry(client, asyncio.Event())
        self.assertIn("SESSION_STRING", str(ctx.exception))
        self.assertFalse(client._sender.is_connected(),
                         "oturum hatası yolunda da yarım durum temizlenmeli")
        self.assertTrue(client._sender._send_loop_handle.done())
        self.assertFalse(client._sender._transport_connected())


class TaskHygieneTest(unittest.IsolatedAsyncioTestCase):
    """2. denetim: /restart ve SIGTERM bekleme görevlerini açık kalmadan sonlandırmalı."""

    @staticmethod
    def _runtime(client):
        return SimpleNamespace(
            client=client, store=object(), poll_delivery_tasks=set(),
            shutdown_prepared=False, shutdown_lock=asyncio.Lock(),
            restart_exit_event=asyncio.Event(), restart_disconnect_task=None,
            sigterm_requested=False,
        )

    @staticmethod
    def _leftovers():
        return [t for t in asyncio.all_tasks()
                if t is not asyncio.current_task() and not t.done()]

    async def _persist_ok(self, _store):
        return True, "yedek alındı"

    async def test_wait_or_restart_cancels_sleep_and_leaves_no_pending_tasks(self):
        class StuckSleep:
            def __init__(self):
                self.cancelled = []

            async def __call__(self, seconds):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.cancelled.append(seconds)
                    raise

        event = asyncio.Event()
        stuck = StuckSleep()
        before = self._leftovers()
        waiter = asyncio.create_task(bot.wait_or_restart(event, 30.0, sleep=stuck))
        await asyncio.sleep(0)  # bekleme görevleri kurulsun
        event.set()
        self.assertTrue(await asyncio.wait_for(waiter, 2))
        self.assertEqual(stuck.cancelled, [30.0], "uyku görevi iptal edilmeli")
        await asyncio.sleep(0)
        self.assertEqual(self._leftovers(), before, "bekleme görevlerinin hiçbiri açık kalmamalı")

    async def _run_wait_with_shutdown(self, shutdown_coro_factory):
        class StuckClient:
            def __init__(self):
                self.cancelled = []
                self.disconnect_calls = 0

            def is_connected(self):
                return True

            async def disconnect(self):
                self.disconnect_calls += 1

            async def run_until_disconnected(self):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.cancelled.append(True)
                    raise

        client = StuckClient()
        rt = self._runtime(client)
        before = self._leftovers()
        waiter = asyncio.create_task(bot.wait_for_disconnect_or_restart(client, rt.restart_exit_event))
        await asyncio.sleep(0)
        shutdown = asyncio.create_task(shutdown_coro_factory(rt))
        await asyncio.wait_for(waiter, 2)
        self.assertTrue(await asyncio.wait_for(shutdown, 2))
        self.assertEqual(client.cancelled, [True], "bağlantı görevi iptal edilmeli")
        self.assertEqual(client.disconnect_calls, 1, "kontrollü çıkış disconnect'i yapmalı")
        self.assertTrue(rt.restart_exit_event.is_set())
        await asyncio.sleep(0)
        self.assertEqual(self._leftovers(), before,
                         "bekleyen bağlantı/uyku/görev hiçbiri açık kalmamalı")
        return rt

    async def test_restart_during_connection_wait_leaves_no_open_tasks(self):
        async def shutdown(rt):
            with mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                                   self._persist_ok):
                return await lifecycle.request_user_restart(rt)

        rt = await self._run_wait_with_shutdown(shutdown)
        self.assertTrue(rt.shutdown_prepared)

    async def test_sigterm_during_connection_wait_leaves_no_open_tasks(self):
        async def shutdown(rt):
            rt.sigterm_requested = True  # gerçek sinyal işleyicisinin yaptığı gibi
            with mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                                   self._persist_ok):
                return await bot.graceful_sigterm_shutdown(rt)

        rt = await self._run_wait_with_shutdown(shutdown)
        self.assertTrue(rt.shutdown_prepared)
        self.assertTrue(rt.sigterm_requested)


class RealTelethonTaskCleanupTest(unittest.IsolatedAsyncioTestCase):
    """2. denetim (gerçek Telethon): iptal/kapanış yolları transportu kapatmalı.

    StuckClient tabanlı görev hijyenleri yalnızca sarmalayıcının davranışını
    kanıtlar; bu sınıf aynı yolları gerçek TelegramClient + MTProtoSender üzerinde
    koşturur. ``run_until_disconnected()`` görevi iptal edildiğinde Telethon'un
    kendi ``finally: disconnect()`` temizliği çalışmalı; /restart ve SIGTERM
    kapanışları da gerçek transportu kapatıp açık görev bırakmamalı.
    """

    @staticmethod
    def _leftovers():
        return [t for t in asyncio.all_tasks()
                if t is not asyncio.current_task() and not t.done()]

    async def _persist_ok(self, _store):
        return True, "yedek alındı"

    async def _connected_client(self):
        client = make_real_client()
        script_requests(client, {"send": "ok"})
        await client.connect()
        self.assertIsInstance(client._updates_handle, asyncio.Task)
        return client

    async def _assert_telethon_cleaned(self, client):
        self.assertFalse(client.is_connected())
        self.assertFalse(client._sender.is_connected())
        self.assertTrue(client._sender._send_loop_handle.done())
        self.assertTrue(client._sender._recv_loop_handle.done())
        self.assertFalse(client._sender._transport_connected(),
                         "transport kapanmalı (açık socket kalmamalı)")
        self.assertTrue(client._updates_handle.done(), "update döngüsü sonlanmalı")
        self.assertTrue(client._keepalive_handle.done(), "keepalive döngüsü sonlanmalı")

    async def test_cancelled_run_until_disconnected_runs_telethon_cleanup(self):
        """run_until_disconnected() iptali Telethon'un kendi temizliğini çalıştırır."""
        before = self._leftovers()
        client = await self._connected_client()
        run_task = asyncio.create_task(client.run_until_disconnected())
        await asyncio.sleep(0.02)  # GetStateRequest geçilir; disconnected future'ında bekler
        self.assertFalse(run_task.done(), "bağlantı görevi iptale kadar sürmeli")
        run_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await run_task
        await self._assert_telethon_cleaned(client)
        await asyncio.sleep(0)
        self.assertEqual(self._leftovers(), before, "iptal sonrası açık görev kalmamalı")

    async def test_restart_signal_on_real_client_closes_transport_and_tasks(self):
        """/restart yolu gerçek istemcide transportu kapatır ve açık görev bırakmaz."""
        before = self._leftovers()
        client = await self._connected_client()
        rt = TaskHygieneTest._runtime(client)
        waiter = asyncio.create_task(
            bot.wait_for_disconnect_or_restart(client, rt.restart_exit_event))
        await asyncio.sleep(0.02)
        with mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                               self._persist_ok):
            shutdown = asyncio.create_task(lifecycle.request_user_restart(rt))
            await asyncio.wait_for(waiter, 2)
            self.assertTrue(await asyncio.wait_for(shutdown, 2))
        await self._assert_telethon_cleaned(client)
        self.assertTrue(rt.shutdown_prepared)
        self.assertTrue(rt.restart_exit_event.is_set())
        await asyncio.sleep(0)
        self.assertEqual(self._leftovers(), before, "/restart sonrası açık görev kalmamalı")

    async def test_sigterm_shutdown_on_real_client_closes_transport_and_tasks(self):
        """SIGTERM güvenli kapanışı gerçek istemcide transportu kapatır."""
        before = self._leftovers()
        client = await self._connected_client()
        rt = TaskHygieneTest._runtime(client)
        rt.sigterm_requested = True  # gerçek sinyal işleyicisinin yaptığı gibi
        waiter = asyncio.create_task(
            bot.wait_for_disconnect_or_restart(client, rt.restart_exit_event))
        await asyncio.sleep(0.02)
        with mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                               self._persist_ok):
            shutdown = asyncio.create_task(bot.graceful_sigterm_shutdown(rt))
            await asyncio.wait_for(waiter, 2)
            self.assertTrue(await asyncio.wait_for(shutdown, 2))
        await self._assert_telethon_cleaned(client)
        self.assertTrue(rt.shutdown_prepared)
        self.assertTrue(rt.sigterm_requested)
        await asyncio.sleep(0)
        self.assertEqual(self._leftovers(), before, "SIGTERM sonrası açık görev kalmamalı")


if __name__ == "__main__":
    unittest.main()
