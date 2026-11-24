# indtkp'yi VPS'e kurma

Bu belge yalnızca `indtkp-asist` içindir. otoXtra ve rlstg ayrı servisler olarak, kendi depolarından kurulacaktır; birlikte günlük yedek ve failover adımları son bağlam kontrolünde birleştirilecek.

## Gereken VPS

Ubuntu 22.04 veya 24.04, en az 2 GB RAM (tek başına indtkp için yeterli), SSH/root veya `sudo` erişimi. VPS'e geçince Actions gerekmez; bot `systemd` tarafından 7/24 çalıştırılır ve çökerse tekrar başlatılır.

## İlk kurulum

VPS'in SSH terminalinde aşağıdaki komutları sırayla çalıştır. Depo public olduğu sürece ayrıca GitHub token'ı gerekmez:

```bash
sudo apt-get update
sudo apt-get install -y git
sudo git clone https://github.com/cnbrkc/indtkp-asist.git /opt/indtkp
sudo bash /opt/indtkp/deploy/install.sh
```

Kurulum Ubuntu paketlerini ve Python sanal ortamını yükler, mevcut `config.json`'ı sunucunun ayrı ve kalıcı `/etc/indtkp/` dizinine kopyalar, sonra güvenli şekilde kurulum sorularını sorar:

1. `API_ID` — my.telegram.org'dan alınan sayı.
2. `API_HASH` — aynı sayfadaki 32 karakterlik değer (ekranda görünmez).
3. `NOTIFY_BOT_TOKEN` — mevcut config `private_control: true` olduğu için gerekli (ekranda görünmez; BotFather token'ı).
4. Telefon, Telegram giriş kodu ve varsa iki aşamalı doğrulama parolası — `SESSION_STRING` sunucuda üretilip doğrudan korumalı dosyaya yazılır; ekrana basılmaz.

**Telegram kodunu ve parolayı yalnızca kendi VPS terminaline gir. Sohbete, GitHub'a veya birine gönderme.** Oturum değeri `/etc/indtkp.env` dosyasına kaydedilir; dosya `root:indtkp`, `0640` izinlidir.

Kurucu önce `bot.py --check` ile bütün zorunlu sırları ve config'i doğrular; bu geçmeden servisi başlatmaz. Sonra `indtkp.service`'i açılışta başlatılacak şekilde etkinleştirir.

## Çalışma ve komutlar

```bash
sudo systemctl status indtkp        # çalışıyor mu?
sudo journalctl -u indtkp -f        # canlı loglar
sudo systemctl restart indtkp       # yalnızca yeniden başlat
sudo systemctl stop indtkp          # durdur
sudo bash /opt/indtkp/deploy/update.sh  # GitHub main'deki son birleştirilmiş kodu güvenli çek
```

`update.sh` repo kodunu güncellemeden önce sır/config doğrulaması yapar. Hata varsa eski koda döner; çalışan servis doğrulama başarısızsa yeniden başlatılmaz. Bot ayarları, cursor'lar ve ürün takip listesi Git checkout'unda değil `/etc/indtkp/` altında kalır; dolayısıyla güncelleme veya yeniden kurulum bunları ezmez. Telegram'daki `/restart` komutu cursor'ı kaydedip bağlantıyı kapatır; `systemd Restart=always` servisi yeniden başlatır (Actions çağrısı yapılmaz).

## Sır ve ayar yönetimi

- Telegram kimlik bilgileri ve bildirim botu token'ı: `/etc/indtkp.env` — **Git'e ekleme, terminal çıktısına yapıştırma, paylaşma.**
- Bot ayarları: `/etc/indtkp/config.json`.
- Ürün takibi: `/etc/indtkp/product_watches.json`.
- Bot içi ayar komutları config'i bu yerel kalıcı dosyalara yazar; sunucudan GitHub'a push/token gerekmez.
- Telegram hesabı oturumu yenilenecekse: `sudo bash /opt/indtkp/deploy/configure-secrets.sh --replace`.
- Config'i elle değiştirdiysen önce kontrol: `sudo systemd-run --wait --pipe --collect --property=User=indtkp --property=Group=indtkp --property=WorkingDirectory=/opt/indtkp --property=EnvironmentFile=/etc/indtkp.env --property=Environment=DEPLOYMENT_MODE=server /opt/indtkp/.venv/bin/python /opt/indtkp/bot.py --check`.

**GH_PAT, GitHub Actions token'ı veya deploy key istenmez.** VPS, public GitHub deposundan kodu okur; sırlar yalnızca VPS'te saklanır. `config.json` depodaki başlangıç kopyasıdır; VPS'te botun yazdığı canlı config ayrı `/etc/indtkp/config.json` dosyasındadır.

## Güvenli güncelleme ve geri alma

- Güncelleme öncesi config ve sırlar uygulama dizininden ayrıdır. Yeni kodun `--check` testi geçmezse update script eski commit'e döner.
- Servis `SIGTERM` aldığında dinlemeyi bırakır, devam eden işleri kısa süre boşaltır ve kaynak cursor'larını kalıcı config'e yazar; systemd daha sonra durdurabilir veya yeniden başlatabilir.
- Hatalı kod sonrası önceki sürüme dönmek gerekirse, eski commit değeri `git -C /opt/indtkp reflog` ile bulunabilir. Normal kullanıcının bunu yapması beklenmez; update başarısızlığı çıktısını saklayıp yardım iste.
- Bu depodaki kurulum tek bot içindir. **Günlük şifreli off-site yedek ve tek akışta üç botu geri kurma**, diğer iki depo bağlandıktan sonra ortak script olarak hazırlanıp VDS alınmadan test edilmelidir. Sunucunun içindeki tek kopya, sunucu kaybına karşı yedek sayılmaz.
