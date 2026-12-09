# indtkp'yi VPS'e kurma

Bu belge yalnızca `indtkp-asist` içindir. otoXtra ve rlstg ayrı servisler olarak, kendi depolarından kurulacaktır; birlikte günlük yedek ve failover adımları son bağlam kontrolünde birleştirilecek.

## Gereken VPS

Ubuntu 22.04 veya 24.04, en az 2 GB RAM (tek başına indtkp için yeterli), SSH/root veya `sudo` erişimi. VPS'e geçince Actions gerekmez; bot `systemd` tarafından 7/24 çalıştırılır ve çökerse tekrar başlatılır.

## İlk kurulum

İlk kurulumda Telegram listener henüz çalışmadığı için `/tokenyenile` ile ilk token alınamaz. Bir defalık SSH terminali (veya sağlayıcının ilk konsol/cloud-init girişi) gerekir. Private repo klonlanırken GitHub kullanıcı adı sorusuna hesabını, parola sorusuna Fine-grained PAT'ı gir; parola gizli girilir. Credential helper kapalıdır, token URL/komut satırı/geçmişe eklenmez. Kurulum betiği `origin/main` ucunu fetch eder, doğrulanan SHA'yı `Verified source: origin/main <SHA>` olarak yazar ve yalnız o commit'ten kurulum yapar. Sonunda `git -C /opt/indtkp rev-parse origin/main` aynı değeri, `readlink -f /opt/indtkp/current` etkin release'i gösterir.

```bash
sudo apt-get update
sudo apt-get install -y git sudo
sudo git -c credential.helper= clone --branch main --single-branch https://github.com/cceyy90/indtkp-asist.git /opt/indtkp
sudo bash /opt/indtkp/deploy/install.sh
```

Kurulumda GitHub PAT'ı gizli istemlerde istenebilir: private repo'yu klonlamak, `origin/main`'i fetch ederek doğrulamak ve salt-okunur `main` erişimini doğrulayıp kalıcı secrets dosyasına yazmak. Bu ilk önyükleme gereksinimidir; sonraki rotasyonlar Telegram'dan yapılabilir. `/etc/indtkp.github.env` zaten geçerliyse fetch ve token adımı istem sormadan çalışır.

Kurulum Ubuntu paketlerini ve Python sanal ortamını yükler, mevcut `config.json`'ı sunucunun ayrı ve kalıcı `/etc/indtkp/` dizinine kopyalar, sonra Telegram sırlarını SSH terminalinde güvenli şekilde sorar:

1. `API_ID` — my.telegram.org'dan alınan sayı.
2. `API_HASH` — aynı sayfadaki 32 karakterlik değer (ekranda görünmez).
3. `NOTIFY_BOT_TOKEN` — mevcut config `private_control: true` olduğu için gerekli (ekranda görünmez; BotFather token'ı).
4. Telefon, Telegram giriş kodu ve varsa iki aşamalı doğrulama parolası — `SESSION_STRING` sunucuda üretilip doğrudan korumalı dosyaya yazılır; ekrana basılmaz.

**Telegram kodunu ve parolayı yalnızca kendi VPS terminaline gir. Sohbete, GitHub'a veya birine gönderme.** Oturum değeri `/etc/indtkp.env` dosyasına kaydedilir; dosya `root:indtkp`, `0640` izinlidir.

Telegram sırları kurulduktan sonra kurucu token'ı gizli istemde alıp GitHub `main` salt-okunur erişimini doğrular; geçerli token `/etc/indtkp.github.env` içine root:root `0600` ile kaydedilir. Ardından `bot.py --check` çalışır ve listener Telegram bağlantısı kurup systemd `READY=1` bildirdikten sonra hazır sayılır. Güncellemeler doğrulanmış `main` commit'ini ayrı release dizinine hazırlar, transaction journal'ını diske fsync ederek atomik `current` symlink'iyle etkinleştirir; readiness başarısızsa önceki release seçilip tekrar başlatılır. Telegram'dan başlatılan bir güncellemede VPS kesilirse, açılışta `indtkp-update.path` **yalnızca diskte bekleyen Telegram isteğini** yeniden tetikler ve o tetiklenen çalıştırma journal kurtarmasını da yapar (bkz. "Güvenli güncelleme ve geri alma"). SSH/elle çalıştırmalarda otomatik boot tetikleyicisi yoktur. Telegram sonucu servis yeniden erişilebilir olunca bildirilir.

## Kurulum kaynağı ve mevcut sunucuyu aynı standarda getirme

Tek kaynak GitHub `main`'dir; kurulum ve güncelleme aynı doğrulanmış commit'ten beslenir:

- `deploy/install.sh` herhangi bir kurulum adımından **önce** `origin` adresini doğrular: yalnız `https://github.com/cceyy90/indtkp-asist.git` (updater ile aynı standart) kabul edilir; farklı, credential içeren veya beklenmeyen remote'ta hiçbir release, config tohumu, helper ya da systemd dosyası kurulmaz. Ardından `origin/main`'i fetch eder ve doğrulanan SHA'yı yazar; fetch başarısız olursa kurulum durur, yani bayat veya farklı bir commit'ten sessizce kurulum yapılmaz.
- Systemd birimleri, tmpfiles/rotate helper'ları, sır betikleri, `config.json` tohumu ve ilk release `git archive <origin/main>` çıktısından yazılır. Checkout'un çalışma ağacı kaynak olarak kullanılmaz; `git -C /opt/indtkp rev-parse HEAD` doğrulanmış commit'ten farklıysa kurulum yalnız doğrulanmış commit'i yazar ve bunu `NOTE` satırıyla bildirir.
- Kurulum, mevcut çalışan release'i kendiliğinden değiştirmez. Release geçişi (checkpoint, şifreli yedek, atomik symlink, rollback) yalnız updater'ın işidir.
- Birim/helper yenilemek veya kurulumu onarmak için etkin release'in kopyasını çalıştır: `sudo bash /opt/indtkp/current/deploy/install.sh`. Bu komut da yalnız doğrulanmış `origin/main` dosyalarını kurar. Checkout'taki `deploy/` kopyası yalnız ilk kurulum içindir.

### Bu değişiklikten önce kurulmuş sunucu (tek seferlik)

Eski sunucuda diskteki `deploy/` kopyaları (checkout çalışma ağacı ve etkin release) bu düzeltmeden öncesine aittir; etkin release'in updater'ı rollback kilidini symlink değişiminden **sonra** kurduğu için ilk geçişi `/guncelle` ile başlatma. Onun yerine doğrulanmış `main`'i geçici bir dizine çıkar ve onun kurucusunu `--converge` ile çalıştır:

```bash
sudo bash -c 'set -eu
tmp=$(mktemp -d); trap "rm -rf \"$tmp\"" EXIT
git -C /opt/indtkp -c credential.helper= fetch --prune origin main
git -C /opt/indtkp archive origin/main | tar -x -C "$tmp"
bash "$tmp/deploy/install.sh" --converge'
```

Bu blok kalıcı bir kod kopyası bırakmaz (`tmp` silinir) ve elle dosya değiştirmez. Sırasıyla doğrulanmış `main`'den release ağacı, birimler ve helper'lar kurulur; ardından o release'in updater'ı normal akışı işletir: checkpoint → şifreli yedek → atomik symlink → `READY=1`. Geçiş başarısız olursa eski release seçili kalır ve eski servis yeniden başlatılır. Sonrasında olağan yol `/guncelle` ya da `sudo bash /opt/indtkp/current/deploy/update.sh`, birim yenileme `sudo bash /opt/indtkp/current/deploy/install.sh`.

**Geçiş sırasında kesinti olursa:** SSH/elle çalıştırmalar da Telegram akışıyla aynı transaction journal'ını yazar, ancak bu çalıştırmalar için **otomatik bir boot tetikleyicisi yoktur**: `indtkp-update.path` yalnızca bekleyen Telegram isteğini izler, dolayısıyla journal kurtarması reboot'ta kendiliğinden çalışmaz. Symlink değişiminden hemen sonra VPS kapanır veya süreç ölürse açılışta `indtkp.service` yine de (seçili release ile) kalkar; ardından aynı komutu — bu blok ya da `sudo bash /opt/indtkp/current/deploy/update.sh` — yeniden çalıştır. Journal bulunduğunda updater önce kurtarma yapar: yeni release doğrulanırsa güncelleme tamamlanır, doğrulanamazsa symlink eski release'e geri alınır ve eski servis başlatılır. "Zaten güncel" kısayolu journal varken çalışmaz, yani bozuk bir release seçili kalmaz; bu yüzden yeniden çalıştırma adımı atlanmamalıdır.

## Çalışma ve komutlar

```bash
sudo systemctl status indtkp        # çalışıyor mu?
sudo journalctl -u indtkp -f        # canlı loglar
sudo systemctl restart indtkp       # yalnızca yeniden başlat
sudo systemctl stop indtkp          # durdur
sudo bash /opt/indtkp/current/deploy/update.sh  # SSH yedek güncelleme yolu
```

`/guncelle` yalnızca `admin_user_id` yetkili hesabından çalışır ve kurulu `indtkp-update.path` bir root-owned updater'ı tetikler. Güncelleme sırasında lock alınır; token Git URL'sine/komut satırına/loga yazılmaz ve bot servisinin environment'ına verilmez. Eski release, yeni release Telegram'a bağlanıp systemd `READY=1` bildirene kadar saklanır; hata olursa symlink eski release'e çevrilip servis yeniden başlatılır. Başarılı güncellemenin transaction kaydı kapatılıp Telegram sonucu yazıldıktan sonra, yalnız güvenle doğrulanmış eski release dizinleri arasından temizleme yapılır; aktif ve en az iki önceki release tutulur. Belirsiz release yerleşimi veya temizleme hatası güncelleme sonucunu değiştirmez ve temizleme atlanır. Sonuç Telegram'a iletilir. SSH yedek yolu: `sudo bash /opt/indtkp/current/deploy/update.sh`. Telegram'daki `/restart` yalnız cursor'ı kaydedip bağlantıyı kapatır; kod güncellemesi yapmaz.

## Sır ve ayar yönetimi

- Telegram kimlik bilgileri ve bildirim botu token'ı: `/etc/indtkp.env` — **Git'e ekleme, terminal çıktısına yapıştırma, paylaşma.**
- Bot ayarları: `/etc/indtkp/config.json`.
- Ürün takibi: `/etc/indtkp/product_watches.json`.
- Bot içi ayar komutları config'i bu yerel kalıcı dosyalara yazar; sunucudan GitHub'a push/token gerekmez.
- Telegram hesabı oturumu yenilenecekse: `sudo bash /opt/indtkp/current/deploy/configure-secrets.sh --replace`.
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

## Şifreli kalıcı veri yedeği

`/guncelle` her seferinde, cursor checkpoint'i doğrulanıp eski servis kontrollü biçimde durdurulduktan **sonra** ve `current` symlink'i yeni release'e geçirilmeden **önce** kalıcı verilerin şifreli bir kopyasını alır. Kapsam yalnızca şu dört dosyadır:

- `/etc/indtkp.env`
- `/etc/indtkp.github.env`
- `/etc/indtkp/config.json`
- `/etc/indtkp/product_watches.json`

Dosyaların içeriği, sahibi, grubu ve izin modu arşivde saklanır. Dört dosyadan biri eksik, okunamaz veya arşive eksik girmişse güncelleme **ilerlemez**: eski release seçili kalır, eski servis yeniden başlatılır, sonuç Telegram'a başarısız olarak bildirilir. Yedek, release geçişini denetleyen bir ön koşuldur; sessizce atlanmaz.

### Şifreleme modeli

- Şifreleme **açık anahtarlıdır** (OpenSSL CMS, AES-256-GCM). VPS'te yalnızca herkese açık alıcı sertifikası bulunur.
- **Özel anahtar VPS'e asla kopyalanmaz.** Yedeği açmak için özel anahtar kendi bilgisayarında (veya çevrimdışı bir ortamda) durur.
- Bu nedenle şifreleme sonrası doğrulama, özel anahtar gerektirmeden yapılır: üretilen CMS zarfının ASN.1 yapısı eksiksiz ayrıştırılır, alıcı seri numarası doğrulanmış sertifikayla eşleştirilir ve şifre algoritmasının AES-256-GCM olduğu kontrol edilir. Kriptografik olarak çözülebilirlik yalnızca özel anahtarın bulunduğu makinede kanıtlanabilir; bu yüzden operatörün ara sıra bir yedeği gerçekten açabildiğini doğrulaması önerilir.
- Açık metin arşiv yalnızca saniyeler boyunca yaşar: systemd'nin root'a özel tmpfs dizininde (`/run/indtkp-update`, `0700`) tutulur, başarı/hata durumunda hemen silinir ve süreç kesilse bile birim durduğunda tmpfs ile birlikte yok olur.

### Gereken OpenSSL sürümü

- **OpenSSL 3.0 veya üzeri zorunludur.** CMS içinde AES-256-GCM (`AuthEnvelopedData`) desteği OpenSSL 3.0 ile geldi; 1.1.1 ve öncesi `openssl cms -encrypt` çağrısında AEAD şifrelerini reddeder.
- Ubuntu 22.04 ve 24.04 varsayılan olarak uygun sürümü getirir (`openssl version` ile kontrol et).
- `deploy/install.sh` bu kontrolü yapar: sürüm 3.0'dan eskiyse veya bilinmeyen bir TLS kütüphanesi (LibreSSL gibi) görürse açık hatayla durur. Updater da aynı kontrolü her çalıştırmada yapar; uygun olmayan sürümde yedek alınmaz ve release geçişi reddedilir.

### Anahtar üretimi ve kurulumu (VPS dışında)

Anahtar çiftini **VPS'te değil**, yedekleri saklayacağın kendi makinen/çevrimdışı ortamında üret. Özel anahtar **parola korumalı** üretilir; komut `-nodes` (parolasız) kullanmaz ve parolayı komut satırından/ortam değişkeninden almaz — parolayı yalnızca interaktif istemde, ekranda görünmeden girersin:

```bash
openssl req -x509 -newkey rsa:4096 -days 3650 -sha256 \
  -subj "/CN=indtkp-backup" \
  -keyout indtkp-backup-key.pem \
  -out indtkp-backup-recipient.pem
```

- Komut iki kez `Enter PEM pass phrase:` istemi gösterir. Uzun ve benzersiz bir parola seç; parolayı özel anahtar dosyasından **ayrı** bir yerde (parola yöneticisi, donanım anahtarı) sakla.
- `-nodes` / `-passout` / `-passin` kullanma: bunlar özel anahtarı parolasız bırakır ya da parolayı komut satırına, kabuk geçmişine ve loglara yazar.
- `indtkp-backup-key.pem` özel anahtardır: yalnızca çevrimdışı/parola korumalı ortamda kalsın. **Hiçbir koşulda VPS'e kopyalama (`scp` dahil), Git deposuna ekleme, PR'a/sohbete yapıştırma veya `~/.ssh` benzeri yedeklenen dizinlerde tutma.** Özel anahtar kaybolursa eski yedekler açılamaz.
- Yedeği açarken (`openssl cms -decrypt -inkey indtkp-backup-key.pem`) parola yine interaktif olarak sorulur; parolayı komut satırına yazma.
- `indtkp-backup-recipient.pem` yalnızca açık sertifikadır ve VPS'e şu şekilde kurulur:

```bash
scp indtkp-backup-recipient.pem vps:/tmp/
sudo install -o root -g root -m 0644 /tmp/indtkp-backup-recipient.pem /etc/indtkp-backup-recipient.pem
rm -f /tmp/indtkp-backup-recipient.pem
sudo openssl x509 -in /etc/indtkp-backup-recipient.pem -noout -fingerprint -sha256
```

Yerel makinedeki parmak iziyle karşılaştır. `deploy/install.sh` bu dosyayı ve izinlerini doğrular; dosya yoksa kurulum uyarır ve bu durumda `/guncelle` release geçişini reddeder. Sertifika yoksa, bozuksa, süresi geçmişse, root'a ait değilse veya grup/dünya tarafından yazılabiliyorsa yedek alınmaz ve güncelleme durur.

Sertifikayı yenilerken eski özel anahtarı **sakla**: eski yedekler yalnızca o anahtarla açılabilir.

### Saklama ve bütünlük

- Yedekler `/var/backups/indtkp` altında tutulur (`root:root`, `0700`). Bot kullanıcısı bu dizini okuyamaz veya yazamaz.
- Bu sürümden **önce** kurulmuş bir birimin ilk güncellemesinde updater `/var/backups` dizinine yazamaz; o tek çalıştırmada yedek yine root'a özel `/opt/indtkp/.git/indtkp-backups` dizinine yazılır (bot yazamaz, `git status` etkilenmez). Tercih edilen yola dönmek için yeni birimin kurulması, yani `sudo bash /opt/indtkp/current/deploy/install.sh` çalıştırılması gerekir.
- Dosya adı zaman damgası ve rastgele kimlik içerir: `indtkp-backup-YYYYMMDDTHHMMSSZ-<8 hex>.cms`. Var olan bir yedeğin üzerine yazılmaz.
- Kalıcılık doğrulanır: şifreli dosya son isimle yayınlanmadan **önce** `fsync` edilir, yayınlandıktan ve manifest yazıldıktan sonra dizin `fsync` edilir. Bu adımlardan biri başarısızsa yarım kalan yedek silinir, yedek başarısız sayılır ve güncelleme durur; yani "başarılı" yanıtı yalnız disk kalıcılığı kanıtlandıktan sonra döner.
- Zarfın doğru alıcıya gittiği yalnız seri numarasıyla değil, **alıcı issuer (DN) + seri numarası** çiftiyle doğrulanır; aynı seri numarasını taşıyan başka bir sertifika kabul edilmez.
- Her yedeğin yanında `.manifest.json` bütünlük kaydı vardır: şifreli dosyanın SHA-256'sı, açık arşivin SHA-256'sı, alıcı sertifikanın issuer/seri numarası, OpenSSL sürümü ve her kaynak dosyanın yol + izin (uid/gid) + SHA-256 bilgisi. Manifest dosya içeriği taşımaz; sahip/grup adları ve boyutlar arşiv başlıklarında durur.
- Bu aşamada otomatik retention/pruning yoktur; eski yedekler elle yönetilir. Yedekler yalnızca sunucuda durur, otomatik off-site aktarım yoktur; sunucunun kaybına karşı bu tek kopya yeterli değildir.
- Bu sürümde otomatik geri yükleme (`/gerial`) **yoktur**.

### Elle doğrulama ve açma (kendi makinen)

```bash
scp vps:/var/backups/indtkp/indtkp-backup-<zaman>-<id>.cms .
openssl cms -decrypt -inform DER -in indtkp-backup-<zaman>-<id>.cms \
  -inkey indtkp-backup-key.pem -out restored.tar
tar -tvf restored.tar
```

`openssl cms -decrypt` özel anahtarın parolasını interaktif olarak sorar; parolayı komut satırına ekleme. Geri yükleme gerekiyorsa arşivdeki izin ve sahiplikleri koruyarak aç (`tar -xpf`) ve servisi yeniden başlat. Bu adım elle yapılır; bot tarafında otomatik bir geri yükleme akışı yoktur.

### Test ve yerel deneme

Updater şu ortam değişkenlerini dikkate alır: `INDTKP_BACKUP_DIR` (varsayılan `/var/backups/indtkp`), `INDTKP_BACKUP_RECIPIENT` (varsayılan `/etc/indtkp-backup-recipient.pem`), `INDTKP_BACKUP_WORK_DIR` (varsayılan `/run/indtkp-update`), `INDTKP_OPENSSL_BIN` (varsayılan `openssl`). Bunlar yalnızca test/yerel deneme içindir; üretimde varsayılanlar kullanılır.

## Güvenli güncelleme ve geri alma

- Güncelleme öncesi config, Telegram secrets, ürün takipleri ve diğer kalıcı state `/etc/indtkp` altında; release içerikleri `/opt/indtkp/releases/<SHA>` altında ayrıdır. Güncellemeler `.venv`'i de release başına oluşturur.
- Root updater yalnızca gerektiği kadar yazma alanına sahiptir (`/opt/indtkp`, `/etc/indtkp`, `/run/lock/indtkp`, `/var/backups/indtkp`), `NoNewPrivileges`, kernel korumaları, daraltılmış capability set ve ağ aileleri ile çalışır. User bot için sudo izni yalnız sabit no-argument token-rotation launcher'ına verilmiştir.
- Güncelleme isteği ve atomik transaction journal kesinti boyunca diskte kalır; journal SSH/elle çalıştırmalarda da yazılır, böylece symlink değişiminden sonraki bir güç kesintisi `"zaten güncel"` diye yutulmaz ve sıradaki updater çalıştırması yeni release'i doğrular ya da eski release'e geri döner.
- Açılışta `indtkp-update.path` yalnızca **diskte bekleyen Telegram isteğini** (`/etc/indtkp/update-request.json`) yeniden tetikler; tetiklenen updater çalıştırması journal kurtarmasını da yapar: symlink eski release'teyse eski servis hazır tutulur ve yarım aday iptal edilir; yeni release seçilmişse READY doğrulanır, başarısızsa eski symlink geri getirilip servis yeniden başlatılır. Sonuç, Telegram bağlantısı tekrar hazır olduğunda bildirilir.
- SSH/elle (ve `install.sh --converge`) çalıştırmalarda böyle bir boot tetikleyicisi yoktur: reboot sonrası journal kurtarması kendiliğinden çalışmaz, updater komutunun yeniden çalıştırılması gerekir. Bu, `indtkp.service`'in açılışta seçili release ile kalkmasını değiştirmez.
- Her güncelleme, botun değiştiremeyeceği root-owned `/run/lock/indtkp/update.lock` ile `/restart` ve `/tokenyenile` ile serileştirilir. systemd-tmpfiles kilit yolunu her açılışta kurar; `/restart` yalnız cursor kaydedip servisi yeniden başlatır, GitHub kodu çekmez.
- Yeni release `--check` ön kontrolünden geçmezse, şifreli kalıcı veri yedeği alınamaz/doğrulanamazsa veya `READY=1` bildirmezse etkin symlink değiştirilmez/geri alınır. Yedek adımı checkpoint sonrası, servis durdurulmuşken ve release geçişinden önce çalışır. SSH yedek komutu: `sudo bash /opt/indtkp/current/deploy/update.sh`.
- **İlk kurulum/bootstrap:** Henüz etkin release yoksa güncelleme komutunu çalıştırmayın; `deploy/install.sh` başlangıç release'ini doğrulanmış `origin/main`'den kurar. Normal güncelleme ancak bu sürüm servis olarak çalışırken yapılır. Mevcut eski bir servis kapanış kanıtı (aynı systemd invocation'ına ait başarılı cursor günlüğü ve temiz drain) sağlayamıyorsa updater fail-closed davranır; bunu exit 0 varsayarak aşmayın. Bu değişiklikten önce kurulmuş sunucudaki ilk geçiş için yukarıdaki "Bu değişiklikten önce kurulmuş sunucu" yordamını kullanın; etkin release'in eski updater'ı ile başlatmayın.
- Servis `SIGTERM` aldığında dinlemeyi bırakır, devam eden işleri kısa süre boşaltır ve kaynak cursor'larını kalıcı config'e yazar; systemd daha sonra durdurabilir veya yeniden başlatabilir.
- Hatalı kod sonrası önceki sürüme dönmek gerekirse, eski commit değeri `git -C /opt/indtkp reflog` ile bulunabilir. Normal kullanıcının bunu yapması beklenmez; update başarısızlığı çıktısını saklayıp yardım iste.
- Bu depodaki kurulum tek bot içindir. **Günlük şifreli off-site yedek ve tek akışta üç botu geri kurma**, diğer iki depo bağlandıktan sonra ortak script olarak hazırlanıp VDS alınmadan test edilmelidir. Sunucunun içindeki tek kopya, sunucu kaybına karşı yedek sayılmaz.
