# indtkp'yi VPS'e kurma

Bu belge yalnızca `indtkp-asist` içindir. otoXtra ve rlstg ayrı servisler olarak, kendi depolarından kurulacaktır; birlikte günlük yedek ve failover adımları son bağlam kontrolünde birleştirilecek.

## Gereken VPS

Ubuntu 22.04 veya 24.04, en az 2 GB RAM (tek başına indtkp için yeterli), SSH/root veya `sudo` erişimi. VPS'e geçince Actions gerekmez; bot `systemd` tarafından 7/24 çalıştırılır ve çökerse tekrar başlatılır.

## İlk kurulum

İlk kurulumda Telegram listener henüz çalışmadığı için `/tokenyenile` ile ilk token alınamaz. Bir defalık SSH terminali (veya sağlayıcının ilk konsol/cloud-init girişi) gerekir. Private repo klonlanırken GitHub kullanıcı adı sorusuna hesabını, parola sorusuna Fine-grained PAT'ı gir; parola gizli girilir. Credential helper kapalıdır, token URL/komut satırı/geçmişe eklenmez. `main`'in başındaki SHA'yı klonlama sırasında kaydet; kurulum sonunda `git -C /opt/indtkp rev-parse HEAD` ile kontrol et.

```bash
sudo apt-get update
sudo apt-get install -y git sudo
sudo git -c credential.helper= clone --branch main --single-branch https://github.com/cceyy90/indtkp-asist.git /opt/indtkp
sudo bash /opt/indtkp/deploy/install.sh
```

Kurulumda GitHub PAT'ı iki defa gizli istemde girersin: ilkinde private repo'yu klonlamak, ikincisinde salt-okunur `main` erişimini doğrulayıp kalıcı secrets dosyasına yazmak için. Bu ilk önyükleme gereksinimidir; sonraki rotasyonlar Telegram'dan yapılabilir.

Kurulum Ubuntu paketlerini ve Python sanal ortamını yükler, mevcut `config.json`'ı sunucunun ayrı ve kalıcı `/etc/indtkp/` dizinine kopyalar, sonra Telegram sırlarını SSH terminalinde güvenli şekilde sorar:

1. `API_ID` — my.telegram.org'dan alınan sayı.
2. `API_HASH` — aynı sayfadaki 32 karakterlik değer (ekranda görünmez).
3. `NOTIFY_BOT_TOKEN` — mevcut config `private_control: true` olduğu için gerekli (ekranda görünmez; BotFather token'ı).
4. Telefon, Telegram giriş kodu ve varsa iki aşamalı doğrulama parolası — `SESSION_STRING` sunucuda üretilip doğrudan korumalı dosyaya yazılır; ekrana basılmaz.

**Telegram kodunu ve parolayı yalnızca kendi VPS terminaline gir. Sohbete, GitHub'a veya birine gönderme.** Oturum değeri `/etc/indtkp.env` dosyasına kaydedilir; dosya `root:indtkp`, `0640` izinlidir.

Telegram sırları kurulduktan sonra kurucu token'ı gizli istemde alıp GitHub `main` salt-okunur erişimini doğrular; geçerli token `/etc/indtkp.github.env` içine root:root `0600` ile kaydedilir. Ardından `bot.py --check` çalışır ve listener Telegram bağlantısı kurup systemd `READY=1` bildirdikten sonra hazır sayılır. Güncellemeler doğrulanmış `main` commit'ini ayrı release dizinine hazırlar, journal'ı diske fsync ederek atomik `current` symlink'iyle etkinleştirir. VPS kesilirse bekleyen request/journal boot'ta path unit tarafından toparlanır; readiness başarısızsa önceki release seçilip tekrar başlatılır. Telegram sonucu servis yeniden erişilebilir olunca bildirilir.

## Çalışma ve komutlar

```bash
sudo systemctl status indtkp        # çalışıyor mu?
sudo journalctl -u indtkp -f        # canlı loglar
sudo systemctl restart indtkp       # yalnızca yeniden başlat
sudo systemctl stop indtkp          # durdur
sudo bash /opt/indtkp/current/deploy/update.sh  # SSH yedek güncelleme yolu
```

`/guncelle` yalnızca `admin_user_id` yetkili hesabından çalışır ve kurulu `indtkp-update.path` bir root-owned updater'ı tetikler. Güncelleme sırasında lock alınır; token Git URL'sine/komut satırına/loga yazılmaz ve bot servisinin environment'ına verilmez. Eski release, yeni release Telegram'a bağlanıp systemd `READY=1` bildirene kadar saklanır; hata olursa symlink eski release'e çevrilip servis yeniden başlatılır. Sonuç Telegram'a iletilir. SSH yedek yolu: `sudo bash /opt/indtkp/current/deploy/update.sh`. Telegram'daki `/restart` yalnız cursor'ı kaydedip bağlantıyı kapatır; kod güncellemesi yapmaz.

## Sır ve ayar yönetimi

- Telegram kimlik bilgileri ve bildirim botu token'ı: `/etc/indtkp.env` — **Git'e ekleme, terminal çıktısına yapıştırma, paylaşma.**
- Bot ayarları: `/etc/indtkp/config.json`.
- Ürün takibi: `/etc/indtkp/product_watches.json`.
- Bot içi ayar komutları config'i bu yerel kalıcı dosyalara yazar; sunucudan GitHub'a push/token gerekmez.
- Telegram hesabı oturumu yenilenecekse: `sudo bash /opt/indtkp/deploy/configure-secrets.sh --replace`.
- Config'i elle değiştirdiysen önce kontrol: `sudo systemd-run --wait --pipe --collect --property=User=indtkp --property=Group=indtkp --property=WorkingDirectory=/opt/indtkp/current --property=EnvironmentFile=/etc/indtkp.env --property=Environment=DEPLOYMENT_MODE=server /opt/indtkp/current/.venv/bin/python /opt/indtkp/current/bot.py --check`.

### GitHub fine-grained PAT oluşturma ve rotasyon

- GitHub **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token** bölümünden oluştur.
- Resource owner olarak repo sahibini, **Only select repositories → `indtkp-asist`** seç; Repository permissions içinde **Contents: Read-only** dışında izin verme. Organization ise token için yönetici onayı gerekebilir.
- Expiration alanında GitHub arayüzü **No expiration / infinite** seçeneği sunuyorsa seçebilirsin. GitHub, sonsuz süreli fine-grained token'lara izin verir; ancak organizasyon/enterprise maksimum ömür politikası bunu reddedebilir. Böyleyse izin verilen en uzun süreyi seç ve bitmeden `/tokenyenile` ile yenile. Güvenlik için mümkünse süreli token tercih et. [GitHub PAT yönergeleri](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#creating-a-fine-grained-personal-access-token)
- Çalışan VPS'te private chat'te `/tokenyenile` gönder; bot 5 dakika boyunca aynı yetkili adminin sonraki özel mesajını bekler. Token'ı **komuttan ayrı tek mesaj** olarak gönder. Formatı ve repo `main` salt-okunur erişimi doğrulanır; yalnız başarıda root helper `/etc/indtkp.github.env` dosyasını atomik değiştirir. Başarısızlıkta eski dosya/token korunur. Eski token'ı GitHub'da hemen iptal etmeden önce yeni token'la `/guncelle` başarısını doğrula; sonra eski PAT'ı GitHub Settings'ten revoke edebilirsin.
- Bot mesajı doğrulamadan önce silmeye çalışır. Telegram yetkisi/ağ hatası nedeniyle silme garanti değildir; token mesajı sohbet geçmişinde, bildirim önizlemesinde veya başka Telegram istemcilerinde kalmış olabilir. Token'ı başka kişilerle paylaşılan sohbete asla gönderme. Silme hatası bildirilirse Telegram'dan elle sil ve gerekirse GitHub'da token'ı iptal et. Bot token'ı log/yanıta koymaz; token rotasyonu bekleme durumu yalnız RAM'dedir ve 5 dakika sonra veya `/iptal`/servis yeniden başlayınca biter.
- SSH yedek rotasyonu hâlâ var: `sudo bash /opt/indtkp/current/deploy/configure-github-token.sh --replace`. Eski dosya yeni PAT doğrulanmadan değiştirilmez.

Telegram bot süreci GitHub PAT'ını almaz. Root updater token dosyasını yalnız Git fetch sırasında askpass için geçici child-process environment'ına verir; token komut argümanına, Git remote URL'sine, Git config'e veya loga yazılmaz. `/tokenyenile` aktarımı sabit root helper'a stdin üzerinden yapılır. `Contents: read-only` PAT, code write/merge yetkisi vermez.

`config.json` depodaki başlangıç kopyasıdır; canlı config `/etc/indtkp/config.json` dosyasındadır. Kalıcı dosyalar update release'lerinden ayrıdır.

## Panel bağımlılığı ve ilk token

İlk `/tokenyenile` Telegram'dan mümkün değildir: bot kapalıyken Telegram mesajını alacak güvenilir listener yoktur. İlk private-repo klonu ve ilk root-owned token kurulumu için tek seferlik SSH/console veya user-data/cloud-init provisioning gerekir. Sonraki token değişimleri ve normal kod güncellemeleri Telegram'dan yapılır; SSH ve sağlayıcı paneli gerekmez. Yeni VPS oluşturma, ağ/SSH anahtarını verme ve kurtarma gibi sağlayıcı işlemleri yine sağlayıcının API/panel/console imkanına bağlıdır; bunu uygulama kurulum betiği ortadan kaldıramaz. Paneli azaltmak için cloud-init/IaC varsa kullan; aksi hâlde yalnız sunucuyu oluşturup SSH anahtarı tanımlamak için paneli kullan.

## Güvenli güncelleme ve geri alma

- Güncelleme öncesi config, Telegram secrets, ürün takipleri ve diğer kalıcı state `/etc/indtkp` altında; release içerikleri `/opt/indtkp/releases/<SHA>` altında ayrıdır. Güncellemeler `.venv`'i de release başına oluşturur.
- Root updater yalnızca gerektiği kadar yazma alanına sahiptir (`/opt/indtkp`, `/etc/indtkp`, `/run/lock/indtkp`), `NoNewPrivileges`, kernel korumaları, daraltılmış capability set ve ağ aileleri ile çalışır. User bot için sudo izni yalnız sabit no-argument token-rotation launcher'ına verilmiştir.
- Güncelleme isteği ve atomik transaction journal kesinti boyunca diskte kalır. Açılışta Path unit pending request'i tekrar işler: symlink eski release'teyse eski servis hazır tutulur ve yarım aday iptal edilir; yeni release seçilmişse READY doğrulanır, başarısızsa eski symlink geri getirilip servis yeniden başlatılır. Sonuç, Telegram bağlantısı tekrar hazır olduğunda bildirilir.
- Her güncelleme, botun değiştiremeyeceği root-owned `/run/lock/indtkp/update.lock` ile `/restart` ve `/tokenyenile` ile serileştirilir. systemd-tmpfiles kilit yolunu her açılışta kurar; `/restart` yalnız cursor kaydedip servisi yeniden başlatır, GitHub kodu çekmez.
- Yeni release `--check` ön kontrolünden geçmezse veya `READY=1` bildirmezse etkin symlink değiştirilmez/geri alınır. SSH yedek komutu: `sudo bash /opt/indtkp/current/deploy/update.sh`.
- **İlk kurulum/bootstrap:** Henüz etkin release yoksa güncelleme komutunu çalıştırmayın. `docs/indtkp-vps.md` içindeki ilk kurulum yordamı (`deploy/install.sh`) başlangıç release'ini doğrudan kurar; ardından `sudo systemctl start indtkp.service` ile başlatın. Normal güncelleme ancak bu sürüm servis olarak çalışırken yapılır. Mevcut eski bir servis kapanış kanıtı (aynı systemd invocation'ına ait başarılı cursor günlüğü ve temiz drain) sağlayamıyorsa updater fail-closed davranır; bunu exit 0 varsayarak aşmayın. Böyle eski sistemlerde güncelleme öncesi operatör tarafından denetlenmiş, ayrıca planlanmış bir migration/bootstrap gerekir.
- Servis `SIGTERM` aldığında dinlemeyi bırakır, devam eden işleri kısa süre boşaltır ve kaynak cursor'larını kalıcı config'e yazar; systemd daha sonra durdurabilir veya yeniden başlatabilir.
- Hatalı kod sonrası önceki sürüme dönmek gerekirse, eski commit değeri `git -C /opt/indtkp reflog` ile bulunabilir. Normal kullanıcının bunu yapması beklenmez; update başarısızlığı çıktısını saklayıp yardım iste.
- Bu depodaki kurulum tek bot içindir. **Günlük şifreli off-site yedek ve tek akışta üç botu geri kurma**, diğer iki depo bağlandıktan sonra ortak script olarak hazırlanıp VDS alınmadan test edilmelidir. Sunucunun içindeki tek kopya, sunucu kaybına karşı yedek sayılmaz.
