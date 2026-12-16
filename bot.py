"""Telegram indirim mesajı filtresi.

Kişisel Telegram hesabı (user client) ile çalışır; bot hesabı kaynak kanalları
okuyamaz. Yapılandırma config.json dosyasından gelir, sırlar ortam
değişkenlerinden gelir.

Önemli tasarım notu: Telethon'daki `events.NewMessage(chats=...)` filtresi chat
listesini *ilk mesaj geldiğinde* çözer ve tek bir chat bile çözülemezse tüm
handler devre dışı kalır (üstelik hata yalnızca "Task exception was never
retrieved" olarak loglanır). Bu yüzden burada bütün chat'ler açılışta tek tek
çözülür, çözülemeyenler atlanır ve handler'lara hazır int ID listesi verilir.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import logging
import os
import signal
import struct
from collections.abc import Sequence

from telethon import errors as tg_errors
from telethon import events, TelegramClient
from telethon.sessions import StringSession

import appstate
import controlcmds
import lifecycle
import listener
import preflight
import runtimecfg
import startup
import timefmt
from commandtext import ConfigStore
from confutil import config_flag, config_path, load_config
from delivery import notify_retry_worker, send_copy, send_forward, send_link_card, send_media, send_text_only
from dmcontrol import prepare_private_offer
from lifecycle import private_status_changed
from listener import fast_poll_loop
from private_bot import BotAPI, poll_health, poll_private_commands, PrivateOfferQueue
import systemd_notify
import updateflow
from runtime import Runtime
from textutil import display_name

# Runner UTC çalışır; log saatlerini TSİ'ye sabitle ki kullanıcı saatle
# karşılaştırabilsin (Actions log'unda "10:44" görünen satırlar TSİ 13:44'tü).
# Sınıf özniteliği olarak atandığı için staticmethod sarmalayıcı gerekir;
# aksi hâlde Python bunu bağlı metot sanıp iki argüman geçirir.
logging.Formatter.converter = staticmethod(
    lambda seconds: timefmt.local(seconds).timetuple()
)
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("telegram-filter")


# ---------------------------------------------------------------------------
# Giriş noktası: argüman ayrıştırma, --check ve ana akış (main)
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """Komut satırı bağımsız değişkenleri: --check ve --config."""
    parser = argparse.ArgumentParser(description="Telegram indirim mesajı filtresi")
    parser.add_argument(
        "--check", action="store_true",
        help="Telegram'a bağlanmadan secret/config kontrolü yap ve raporu yazdır",
    )
    parser.add_argument("--config", default=None, help="config.json yolu (varsayılan: $CONFIG_FILE veya config.json)")
    return parser


def run_check(config_path: str | None) -> int:
    """Telegram'a bağlanmadan secret/config doğrulaması yapar; sorun varsa 1, yoksa 0 döner."""
    try:
        config = load_config(config_path)
    except FileNotFoundError:
        print(f"✗ config.json bulunamadı (bakılan yol: {config_path or os.getenv('CONFIG_FILE', 'config.json')})", flush=True)
        return 1
    except json.JSONDecodeError as exc:
        print(f"✗ config.json geçerli bir JSON değil: {exc}", flush=True)
        return 1

    if not isinstance(config, dict):
        print("✗ config.json geçerli bir nesne olmalı (üst düzey JSON bir object olmalı).", flush=True)
        return 1

    problems = preflight.check_environment(config)
    preflight.print_report(config, problems)
    return 1 if problems else 0


async def graceful_sigterm_shutdown(rt: Runtime) -> bool:
    """Persist before closing the client; on failure let systemd enforce its stop timeout."""
    try:
        if not await lifecycle.prepare_scheduled_restart(rt):
            appstate.RESTARTING = True
            log.critical("SIGTERM cursor write failed; keeping client up until systemd hard stop.")
            return False
    except Exception:  # noqa: BLE001 - don't disconnect with an unpersisted cursor
        appstate.RESTARTING = True
        log.exception("Graceful SIGTERM drain failed; retain the previous disk cursor.")
        return False
    await lifecycle.disconnect_after_scheduled_restart(rt)
    return True


# ---------------------------------------------------------------------------
# Bağlantı dayanıklılığı: geçici ağ hatalarında artan beklemeyle yeniden deneme,
# çalışma sırasında kopan bağlantının yeniden kurulması ve oturum hatalarının
# bağlantı hatalarından ayrıştırılması.
# ---------------------------------------------------------------------------

# Oturum/kimlik hataları yeniden deneme sebebi DEĞİLDİR: SESSION_STRING bozuk,
# süresi dolmuş ya da yetkisizse süreç sonsuz deneme yerine açık raporla durur.
SESSION_ERRORS = (
    tg_errors.UnauthorizedError,  # 401 ailesi (AuthKeyUnregistered, SessionRevoked, UserDeactivated…)
    tg_errors.AuthKeyError,       # auth key RPC hataları (AuthKeyDuplicated…)
    tg_errors.AuthKeyNotFound,    # sunucu mevcut auth key'i tanımıyor
    tg_errors.SecurityError,      # auth key uyuşmazlığı
)

# Yalnızca geçici ulaşım hataları yeniden denenir; diğer istisnalar (uygulama,
# yapılandırma, RPC) dışarı sızmaz ve mevcut süreç sonlandırma davranışını korur.
CONNECTION_ERRORS = (OSError, asyncio.TimeoutError)  # ConnectionError/TimeoutError dahil

# İlk bağlantı ve kopma sonrası yeniden bağlanma bekleme aralıkları (sn).
CONNECT_BACKOFF_SCHEDULE = (5, 10, 20, 30, 60)


def connect_backoff_seconds(attempt: int) -> float:
    """Yeniden deneme bekleme aralığı: 5, 10, 20, 30, 60 sn; sonrasında 60 sn."""
    if 0 <= attempt < len(CONNECT_BACKOFF_SCHEDULE):
        return float(CONNECT_BACKOFF_SCHEDULE[attempt])
    return float(CONNECT_BACKOFF_SCHEDULE[-1])


def session_error_exit(exc: BaseException) -> SystemExit:
    """Oturum hatasını yeniden denemeden, açık raporla sonlandıran çıkış."""
    return SystemExit(
        f"Telegram oturumu geçersiz ya da yetkisiz ({type(exc).__name__}: {exc}). "
        "SESSION_STRING'i generate_session.py ile yenileyip ortam değişkenini güncelle."
    )


async def wait_or_restart(restart_exit_event: asyncio.Event, seconds: float,
                          *, sleep=asyncio.sleep) -> bool:
    """``seconds`` kadar bekle; /restart ya da SIGTERM isteği gelirse erken dön.

    True → kontrollü çıkış istendi, yeniden deneme yapılmamalı. Böylece yeniden
    başlatma isteği bağlantı bekleme döngüsünde kaybolmaz.
    """
    delay_task = asyncio.create_task(sleep(seconds))
    restart_task = asyncio.create_task(restart_exit_event.wait())
    try:
        await asyncio.wait({delay_task, restart_task}, return_when=asyncio.FIRST_COMPLETED)
        return restart_exit_event.is_set()
    finally:
        for task in (delay_task, restart_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(delay_task, restart_task, return_exceptions=True)


async def cleanup_partial_connection(client) -> None:
    """Başarısız bağlantı denemesinin yarım kalan Telethon durumunu temizler ve doğrular.

    ``TelegramClient.connect()`` el sıkışmadan sonraki ilk RPC'de (InvokeWithLayer,
    get_me) başarısız olursa sender "bağlı" kalır ama update/keepalive döngüleri
    hiç başlamaz; temizlik yapılmadan yeniden ``connect()`` çağrısı bu yarım durumu
    olduğu gibi bırakır ("User is already connected" erken dönüşü ve sessizce
    akmayan update akışı). ``disconnect()`` her durumda güvenlidir: hiç bağlanmadıysa
    no-op, tam bağlandıysa döngüleri iptal edip transportu kapatır.

    Temizlik ancak ``disconnect()`` hatasız tamamlanırsa doğrulanmış sayılır.
    Doğrulanamazsa aynı istemciyle yeniden deneme yapılmaz (doğrulanmamış yarım    durumla yeniden deneme sessiz zombi bağlantıya yol açabilir); açık bir
    SystemExit ile kontrollü çıkış yapılır.
    """
    try:
        await client.disconnect()
    except Exception as exc:  # noqa: BLE001 - doğrulanamayan temizlik güvenli çıkış ister
        log.error("Yarım bağlantı temizlenemedi (%s: %s); temizlik doğrulanamadı, yeniden deneme yapılmayacak.",
                  type(exc).__name__, exc)
        raise SystemExit(
            f"Telegram bağlantısı kapatılamadı ({type(exc).__name__}: {exc}); "
            "temizlik doğrulanamadığı için yeniden deneme yapılmayacak."
        ) from exc


async def connect_or_restart(client, restart_exit_event: asyncio.Event) -> bool:
    """``client.connect()`` ile /restart-SIGTERM isteğini yarıştırır.

    True → kontrollü çıkış istendi: bağlantı kurulum görevi iptal edilip
    tamamlanmış ve yarım durumu temizlenmiş; çağıran kurulum akışı devam
    etmemeli. False → bağlantı kuruldu. Bağlantı hataları (oturum hataları
    dahil) mevcut davranış gibi dışarı taşar.

    Bağlantı kurulumu kendi görevinde koşar; böylece kapanış ``disconnect()``
    bekleen RPC geleceğini iptal etse de (CancelledError) ya da bağlantı
    taşıma kurulumunda asılı kalsa da buradaki iptal+toplama kurulum
    coroutine'inin açık kalmadan sonlanmasını garantiler.
    """
    connect_task = asyncio.create_task(client.connect())
    restart_task = asyncio.create_task(restart_exit_event.wait())
    interrupted = False
    try:
        await asyncio.wait({connect_task, restart_task}, return_when=asyncio.FIRST_COMPLETED)
        # connect_task.cancelled(): kapanış disconnect'i bekleyen RPC geleceğini
        # iptal etmiş, kurulum kendi içinde CancelledError ile kapanmış olabilir.
        if connect_task.cancelled() or restart_task.done() or restart_exit_event.is_set():
            interrupted = True
        else:
            await connect_task  # bağlantı hataları mevcut davranış gibi dışarı taşar
    finally:
        for task in (connect_task, restart_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(connect_task, restart_task, return_exceptions=True)
    if interrupted:
        # Yarışta kurulmuş olabilecek yarım/tam bağlantı durumu doğrulanmış
        # temizlikle kapatılır; aksi hâlde sessiz zombi bağlantı kalabilir.
        await cleanup_partial_connection(client)
        return True
    return False


async def connect_with_retry(client, restart_exit_event: asyncio.Event,
                             *, sleep=asyncio.sleep):
    """Telegram bağlantısını artan bekleme aralıklarıyla kurar; ``get_me`` sonucunu döner.

    Geçici ağ/zaman aşımı hatalarında uygulama kapanmaz; 5, 10, 20, 30, 60 sn
    (sonrasında 60 sn) beklemeyle yeniden denenir. Her başarısız denemeden sonra
    yarım kalan Telethon durumu temizlenir; temizlik doğrulanamazsa yeniden
    deneme yapılmaz, açık bir hatayla kontrollü çıkış yapılır. Oturum hataları
    SystemExit ile raporlanır. None dönüşü, bekleme sırasında /restart ya da
    SIGTERM isteği geldiğini gösterir.
    """
    attempt = 0
    while True:
        if restart_exit_event.is_set():
            return None
        try:
            # Bağlantı kurulumu /restart-SIGTERM ile yarışır: istek gelirse kurulum
            # görevi iptal edilip tamamlanır ve None ile kontrollü çıkışa dönülür.
            if await connect_or_restart(client, restart_exit_event):
                return None
            if not await client.is_user_authorized():
                raise SystemExit(
                    "SESSION_STRING geçersiz veya oturumun süresi dolmuş. "
                    "generate_session.py ile yeni bir session üretip ortam değişkenini güncelle."
                )
            return await client.get_me()
        except SESSION_ERRORS as exc:
            await cleanup_partial_connection(client)
            raise session_error_exit(exc) from exc
        except CONNECTION_ERRORS as exc:
            await cleanup_partial_connection(client)
            delay = connect_backoff_seconds(attempt)
            attempt += 1
            log.warning("Telegram bağlantı denemesi %d başarısız (%s: %s); %s sn sonra yeniden denenecek.",
                        attempt, type(exc).__name__, exc, int(delay))
            # systemd Type=notify başlangıç zaman aşımını uzat: süreç uzun ağ
            # kesintilerinde bekleme sırasında TimeoutStartSec'e takılıp ölmesin.
            systemd_notify.extend_startup_timeout()
            if await wait_or_restart(restart_exit_event, delay, sleep=sleep):
                return None


async def wait_for_disconnect_or_restart(client, restart_exit_event: asyncio.Event,
                                         *, sleep=asyncio.sleep) -> None:
    """Return on Telethon disconnect or explicit restart, including disconnect exceptions.

    Telethon'un kendi otomatik yeniden bağlanmasını aşan kopmalarda uygulama
    kapanmaz: artan beklemeyle yeniden bağlanılır. Handler'lar ve arka plan
    görevleri bir kez kurulduğu için yeniden bağlanmada yeniden başlamaz.
    """
    while True:
        connection_task = asyncio.create_task(client.run_until_disconnected())
        restart_task = asyncio.create_task(restart_exit_event.wait())
        try:
            done, _ = await asyncio.wait({connection_task, restart_task}, return_when=asyncio.FIRST_COMPLETED)
            if restart_task in done:
                return
            try:
                await connection_task
                return  # temiz kopma — süreç kontrollü kapanır (eski davranış)
            except SESSION_ERRORS as exc:
                raise session_error_exit(exc) from exc
            except CONNECTION_ERRORS as exc:
                if restart_exit_event.is_set():
                    return
                log.warning("Telegram bağlantısı koptu (%s: %s); yeniden bağlanma denenecek.",
                            type(exc).__name__, exc)
                if await wait_or_restart(restart_exit_event, connect_backoff_seconds(0), sleep=sleep):
                    return
                me = await connect_with_retry(client, restart_exit_event, sleep=sleep)
                if me is None:
                    return
                log.info("Telegram bağlantısı yeniden kuruldu; dinleyiciler ve arka plan görevleri kaldığı yerden sürüyor.")
        finally:
            for task in (connection_task, restart_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(connection_task, restart_task, return_exceptions=True)


async def main(argv: Sequence[str] | None = None) -> int:
    """Botu kurar ve çalıştırır: ayarları yükle → Telegram'a bağlan → sohbetleri çöz → servisleri,
    teslim yollarını ve dinleyicileri kur → dinle. Geçici ağ hataları kapatmadan yeniden denenir;
    bağlantı koparsa mevcut dinleyicilerle yeniden bağlanılır. Ayrıntılar ``startup`` ve akış modüllerinde."""
    # Filtre/link bayraklarını apply_runtime_config yazar; burada yalnızca
    # kimlik atanır (diğer adlar yalnızca okunur, `global` gerekmez).
    rt = Runtime()
    rt.shutdown_prepared = False
    rt.shutdown_lock = asyncio.Lock()
    rt.restart_exit_event = asyncio.Event()
    rt.restart_disconnect_task = None
    rt.sigterm_requested = False

    args = build_parser().parse_args(argv)
    if args.check:
        return run_check(args.config)

    config = load_config(args.config)
    problems = preflight.check_environment(config)
    preflight.print_report(config, problems)
    if problems:
        for problem in problems:
            log.error("Yapılandırma sorunu: %s", problem)
        raise SystemExit(1)

    # Config nesnesi çalışan filtre ve geçici liste taslakları için kullanılır.
    rt.store = ConfigStore(config_path(args.config), config)

    rt.gh_pat = os.getenv("GH_PAT", "").strip()
    # Otomatik yenileme yalnızca Actions içindir: orada her çalışma ~6 saatte kesiliyor
    # ve yenisini GH_PAT ile tetiklemek gerekiyor. Sunucuda süreç kalıcıdır; ayrıca
    # Actions API'si artık kullanılmadığı için bu zamanlayıcı devre dışı kalır
    # (systemd Restart=always sürekliliği sağlar).
    on_actions = os.getenv("GITHUB_ACTIONS", "").strip().lower() == "true"
    auto_restart = bool(config.get("auto_restart", True)) and on_actions
    restart_minutes = max(1, int(os.getenv("RESTART_AFTER_MINUTES", "330")))

    # Telegram bağlantısı gerektirmeyen ayarlar (filtre, zincir, bayraklar).
    for note in runtimecfg.apply_runtime_config(config):
        log.info("%s", note)

    # Oturum dizesi biçimi bozuksa bağlantı denemesine girmeden açıkça dur.
    try:
        session = StringSession(os.environ["SESSION_STRING"].strip())
    except (ValueError, TypeError, struct.error) as exc:
        raise SystemExit(
            "SESSION_STRING biçimi geçersiz; generate_session.py ile yeni bir session "
            "üretip ortam değişkenini güncelle."
        ) from exc

    rt.client = TelegramClient(
        session,
        int(os.environ["API_ID"].strip()),
        os.environ["API_HASH"].strip(),
    )

    # SIGTERM uses the same prepare-before-disconnect protocol as /restart.
    # Bağlantı bekleme döngüsünde de kaybolmasın diye bağlantı kurulumundan
    # ÖNCE kaydedilir; bağlantı yokken bile cursor kaydı güvenli yapılır.
    loop = asyncio.get_running_loop()
    shutdown_task: asyncio.Task | None = None

    def request_sigterm_shutdown() -> None:
        nonlocal shutdown_task
        rt.sigterm_requested = True
        if shutdown_task is None or shutdown_task.done():
            shutdown_task = asyncio.create_task(graceful_sigterm_shutdown(rt))

    try:
        loop.add_signal_handler(signal.SIGTERM, request_sigterm_shutdown)
    except (NotImplementedError, RuntimeError):  # Windows/test event loop uyumu
        pass

    # İlk bağlantı geçici ağ hatalarında kapanmadan artan beklemeyle yeniden denenir;
    # oturum hataları SystemExit ile açıkça raporlanır.
    me = await connect_with_retry(rt.client, rt.restart_exit_event)
    if me is None:
        # /restart ya da SIGTERM bağlantı beklerken geldi; çıkış zaten hazırdır.
        if shutdown_task is not None:
            await asyncio.gather(shutdown_task, return_exceptions=True)
        appstate.RESTARTING = False
        rt.shutdown_prepared = False
        rt.sigterm_requested = False
        return 0

    appstate.SELF_ID = me.id
    log.info("Bağlanıldı: %s (id=%s)", display_name(me), me.id)

    startup.log_active_features()
    await startup.resolve_chats(rt, config)

    rt.settings_lock = asyncio.Lock()
    rt.private_api = BotAPI(appstate.NOTIFY_BOT_TOKEN) if appstate.NOTIFY_BOT_TOKEN else None
    startup.start_product_tracker(rt)
    rt.private_offers = PrivateOfferQueue(rt.private_api, functools.partial(prepare_private_offer, rt))

    # Teslim yolları: korumalı (noforwards) kanallarda forward ve copy patlar; zincir sırayla
    # denenir: forward -> copy -> medyayı indirip yeniden yükle -> sadece metin -> link.
    rt.senders = {
        "forward": functools.partial(send_forward, rt),
        "copy": functools.partial(send_copy, rt),
        "media": functools.partial(send_media, rt),
        "text": functools.partial(send_text_only, rt),
        "link": functools.partial(send_link_card, rt),
    }
    rt.account_send_lock = asyncio.Lock()

    await startup.prepare_caches(rt)

    # Handler'lara `chats=` VERMİYORUZ: Telethon o filtreyi ilk mesajda çözer ve
    # çözümleme hatası tüm update akışını öldürür. Filtreyi burada kendimiz yapıyoruz.
    @rt.client.on(events.NewMessage())
    async def on_control_message(event: events.NewMessage.Event) -> None:
        return await controlcmds.on_control_message(rt, event)

    @rt.client.on(events.NewMessage())
    async def on_new_message(event: events.NewMessage.Event) -> None:
        return await listener.on_new_message(rt, event)

    @rt.client.on(events.CallbackQuery(pattern=rb"^cmdmenu:"))
    async def on_command_menu_callback(event) -> None:
        return await controlcmds.handle_command_menu_callback(rt, event)

    rt.poll_delivery_tasks = set()

    # Özel komutlar ve fırsat kuyruğu ayrı görevlerde çalışır; açılış mesajı gönderilmez.
    private_tasks = [asyncio.create_task(
        updateflow.report_update_result(rt.client, private_api=rt.private_api),
    )]
    if os.getenv("DEPLOYMENT_MODE", "").strip().lower() == "server":
        private_tasks.append(asyncio.create_task(
            lifecycle.watch_update_checkpoint_requests(rt),
        ))
    if rt.tracker:
        private_tasks.append(asyncio.create_task(rt.tracker.run()))
    if rt.private_api:
        private_tasks.append(asyncio.create_task(rt.private_offers.run()))
        if config_flag(rt.store.config.get("private_control"), False):
            private_tasks.append(asyncio.create_task(poll_private_commands(
                rt.private_api, lambda: appstate.ADMIN_IDS | {appstate.SELF_ID}, on_control_message,
                functools.partial(private_status_changed, rt),
                callback_handler=functools.partial(controlcmds.handle_private_command_menu_callback, rt),
            )))
            await asyncio.sleep(0)  # poller görevi ilk adımını atsın
            for _ in range(40):  # poller başlangıcına en fazla ~10 sn tanı
                if poll_health()["status"] not in {"off", "starting"}:
                    break
                await asyncio.sleep(0.25)

    # Kesin 502/503/504 bildirimleri: sınırlı ve tekilleştirilmiş retry kuyruğu
    # (bkz. delivery.notify_retry_worker). Yalnızca bildirim botu yapılandırıldıysa
    # başlar; görev, diğer özel görevler gibi checkpoint/drain sırasında RESTARTING
    # ile durur ve kapanışta iptal edilir.
    if appstate.NOTIFY_BOT_TOKEN:
        private_tasks.append(asyncio.create_task(notify_retry_worker(rt)))

    lifecycle.start_background_tasks(rt, auto_restart, restart_minutes)

    if appstate.FAST_POLL:
        private_tasks.append(asyncio.create_task(fast_poll_loop(rt)))

    log.info("Dinleniyor... (kaynak=%d, kontrol=%s, hedef=%s)", len(appstate.SOURCE_IDS), sorted(appstate.CONTROL_IDS), appstate.DESTINATION_LABEL)
    if not rt.client.is_connected():
        raise RuntimeError("Telegram bağlantısı hazır olmadan systemd READY bildirilmeyecek.")
    if os.getenv("NOTIFY_SOCKET") and not systemd_notify.mark_ready(connected=True):
        raise RuntimeError("systemd READY bildirimi gönderilemedi.")

    try:
        await wait_for_disconnect_or_restart(rt.client, rt.restart_exit_event)
    finally:
        if shutdown_task is not None:
            await asyncio.gather(shutdown_task, return_exceptions=True)
        # An unexpected transport disconnect still gets one conservative snapshot.
        try:
            saved = await lifecycle.prepare_scheduled_restart(rt)
            if saved:
                log.info("Kapanış cursor kaydı tamamlandı.")
            else:
                log.error("Kapanış cursor kaydı başarısız; lifecycle logunu kontrol et.")
        except Exception:  # noqa: BLE001 - temizlik hatası asıl kapanışı engellemesin
            log.exception("Kapanışta cursor kaydı başarısız.")
        shutdown_tasks = [*private_tasks, *rt.poll_delivery_tasks]
        for task in shutdown_tasks:
            task.cancel()
        await asyncio.gather(*shutdown_tasks, return_exceptions=True)
        # /restart's flock intentionally remains open until this process exits;
        # the kernel releases it only after listener/task teardown is complete.
        appstate.RESTARTING = False
        rt.shutdown_prepared = False
        rt.sigterm_requested = False
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception:  # noqa: BLE001 - Actions log'unda net bir iz bırak
        log.exception("Takipçi beklenmeyen bir hatayla durdu.")
        raise
