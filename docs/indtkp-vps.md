# indtkp'yi VPS'e kurma

Bu belge yalnızca `indtkp-asist` içindir. otoXtra ve rlstg ayrı servisler olarak, kendi depolarından kurulacaktır; birlikte günlük yedek ve failover adımları son bağlam kontrolünde birleştirilecek.

## Gereken VPS

Ubuntu 22.04 veya 24.04, en az 2 GB RAM (tek başına indtkp için yeterli), SSH/root veya `sudo` erişimi. VPS'e geçince Actions gerekmez; bot `systemd` tarafından 7/24 çalıştırılır ve çökerse tekrar başlatılır.

## İlk kurulum

VPS'in SSH terminalinde aşağıdaki komutları sırayla çalıştır. Depo private ise klonlama isteminde GitHub kullanıcı adını ve yalnız bu depoya `Contents: read` yetkili fine-grained PAT'ı gir; PAT'i URL'ye ekleme. Kurulum ayrıca token'ı güvenli güncellemeler için `/etc/indtkp.github.env` dosyasına kaydetmeni ister.

```bash
sudo apt-get update
sudo apt-get install -y git
sudo git clone https://github.com/cnbrkc/indtkp-asist.git /opt/indtkp
sudo git -C /opt/indtkp checkout --detach <onaylı-main-SHA>
sudo bash /opt/indtkp/deploy/install.sh
```

Kurulum Ubuntu paketlerini ve Python sanal ortamını yükler, mevcut `config.json`'ı sunucunun ayrı ve kalıcı `/etc/indtkp/` dizinine kopyalar, sonra güvenli şekilde kurulum sorularını sorar:

1. `API_ID` — my.telegram.org'dan alınan sayı.
2. `API_HASH` — aynı sayfadaki 32 karakterlik değer (ekranda görünmez).
3. `NOTIFY_BOT_TOKEN` — mevcut config `private_control: true` olduğu için gerekli (ekranda görünmez; BotFather token'ı).
4. Telefon, Telegram giriş kodu ve varsa iki aşamalı doğrulama parolası — `SESSION_STRING` sunucuda üretilip doğrudan korumalı dosyaya yazılır; ekrana basılmaz.

**Telegram kodunu ve parolayı yalnızca kendi VPS terminaline gir. Sohbete, GitHub'a veya birine gönderme.** Oturum değeri `/etc/indtkp.env` dosyasına kaydedilir; dosya `root:indtkp`, `0640` izinlidir.

Kurucu önce token'ı gizli istemde alıp GitHub `main` salt-okunur erişimini doğrular; geçerli token `/etc/indtkp.github.env` içine root:root `0600` ile kaydedilir. Sonra `bot.py --check` ile sır/config doğrulanır. `indtkp.service` Telegram bağlantısını kurup systemd `READY=1` bildirdikten sonra hazır sayılır. Güncellemeler doğrulanmış `main` commit'ini ayrı release dizinine hazırlar, atomik `current` symlink'iyle etkinleştirir ve readiness başarısızsa önceki release'i geri getirir.

## Çalışma ve komutlar

```bash
sudo systemctl status indtkp        # çalışıyor mu?
sudo journalctl -u indtkp -f        # canlı loglar
sudo systemctl restart indtkp       # yalnızca yeniden başlat
sudo systemctl stop indtkp          # durdur
sudo bash /opt/indtkp/deploy/update.sh  # GitHub main'deki son birleştirilmiş kodu güvenli çek
```

`/guncelle` yalnızca `admin_user_id` yetkili hesabından çalışır ve kurulu `indtkp-update.path` bir root-owned updater'ı tetikler. Güncelleme sırasında lock alınır; token Git URL'sine/komut satırına/loga yazılmaz ve Telegram servisinin environment'ına verilmez. Eski release, yeni release Telegram'a bağlanıp systemd `READY=1` bildirene kadar saklanır; hata olursa symlink eski release'e çevrilip servis yeniden başlatılır. Sonuç Telegram'a iletilir. SSH yedek yolu: `sudo bash /opt/indtkp/deploy/update.sh`. Telegram'daki `/restart` yalnız cursor'ı kaydedip bağlantıyı kapatır; kod güncellemesi yapmaz.

## Sır ve ayar yönetimi

- Telegram kimlik bilgileri ve bildirim botu token'ı: `/etc/indtkp.env` — **Git'e ekleme, terminal çıktısına yapıştırma, paylaşma.**
- Bot ayarları: `/etc/indtkp/config.json`.
- Ürün takibi: `/etc/indtkp/product_watches.json`.
- Bot içi ayar komutları config'i bu yerel kalıcı dosyalara yazar; sunucudan GitHub'a push/token gerekmez.
- Telegram hesabı oturumu yenilenecekse: `sudo bash /opt/indtkp/deploy/configure-secrets.sh --replace`.
- Config'i elle değiştirdiysen önce kontrol: `sudo systemd-run --wait --pipe --collect --property=User=indtkp --property=Group=indtkp --property=WorkingDirectory=/opt/indtkp/current --property=EnvironmentFile=/etc/indtkp.env --property=Environment=DEPLOYMENT_MODE=server /opt/indtkp/current/.venv/bin/python /opt/indtkp/current/bot.py --check`.

GitHub token'ı yalnız özel depodaki `main` kodunu okumak içindir; fine-grained ve repo kapsamlı `Contents: read` izniyle oluştur. `/etc/indtkp.github.env` root:root `0600` korunur ve `/guncelle` bu dosya/token geçerliyse etkinleşir. Token rotasyonu: `sudo bash /opt/indtkp/deploy/configure-github-token.sh --replace`; eski token geçerliliğini yitirmiş olsa bile yeni token onaylanana kadar eski dosya korunur. `config.json` depodaki başlangıç kopyasıdır; canlı config `/etc/indtkp/config.json` dosyasındadır.

## Güvenli güncelleme ve geri alma

- Güncelleme öncesi config ve sırlar uygulama dizininden ayrıdır. Yeni kodun `--check` testi geçmezse update script eski commit'e döner.
- Servis `SIGTERM` aldığında dinlemeyi bırakır, devam eden işleri kısa süre boşaltır ve kaynak cursor'larını kalıcı config'e yazar; systemd daha sonra durdurabilir veya yeniden başlatabilir.
- Hatalı kod sonrası önceki sürüme dönmek gerekirse, eski commit değeri `git -C /opt/indtkp reflog` ile bulunabilir. Normal kullanıcının bunu yapması beklenmez; update başarısızlığı çıktısını saklayıp yardım iste.
- Bu depodaki kurulum tek bot içindir. **Günlük şifreli off-site yedek ve tek akışta üç botu geri kurma**, diğer iki depo bağlandıktan sonra ortak script olarak hazırlanıp VDS alınmadan test edilmelidir. Sunucunun içindeki tek kopya, sunucu kaybına karşı yedek sayılmaz.
