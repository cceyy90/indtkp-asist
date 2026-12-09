# İlk VPS kurulumu ve yeni VPS'ye geçiş

Bu rehber, `indtkp-asist` için Ubuntu VPS'ini ilk kez kuran veya arızalı bir VPS'den yenisine geçen kişi içindir. Komutları **kendi VPS'inin SSH penceresine** gir. GitHub PAT'ı, Telegram kodunu, iki aşamalı doğrulama parolasını veya oturum bilgisini sohbete, e-postaya ya da destek mesajına yapıştırma.

## Hazırlık: GitHub'da salt-okunur token oluştur

Bu, GitHub hesabının parolası değildir.

1. GitHub'da **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token** sayfasını aç.
2. Repository owner olarak depoyu seç; **Only select repositories** altında yalnız `indtkp-asist` seç.
3. Repository permissions bölümünde yalnız **Contents: Read-only** ver. Başka izin ekleme.
4. GitHub izin veriyorsa **süresiz (No expiration)** seçeneğini tercih et. Hesap, organizasyon veya enterprise politikası süresiz token'ı yasaklıyorsa sunulan **en uzun süreli** seçeneği kullan. Token'ı gerektiğinde çalışan bot üzerinden `/tokenyenile` ile değiştirebilirsin.
5. Token'ı oluşturduğunda GitHub bir kez gösterir. Güvenli bir yerde geçici olarak tut; terminal dışında kimseyle paylaşma.

## İlk kurulum — sağlayıcı paneli ve SSH (bir defaya mahsus)

İlk kurulumda bot henüz çalışmadığından Telegram'dan `/tokenyenile` gönderemezsin. VPS'yi oluşturmak için sağlayıcı paneli; ilk GitHub klonlaması ve Telegram oturumu için güvenilir SSH/web konsol oturumu gerekir. Bu adımlar tamamlanıp bot çalışınca olağan yönetimi Telegram'dan yapabilirsin; panel/SSH'ye günlük güncelleme veya token rotasyonu için gerekmez.

1. Sağlayıcının panelinde Ubuntu 22.04 veya 24.04 VPS oluştur (en az 2 GB RAM önerilir). Kendi bilgisayarının **public SSH key**'ini ekle; parola ile root SSH açma. Daha önce SSH key oluşturmadıysan bilgisayarında Terminal/PowerShell açıp `ssh-keygen -t ed25519 -C "indtkp-vps"` çalıştır; oluşturulan `.pub` dosyası public key'dir. Panel yalnız public key'i ister. Özel key dosyanı kimseye gönderme. Panelde gösterilen IP adresini not et.
2. SSH ile `ssh KULLANICI_ADI@VPS_IP_ADRESI` komutunu kullanarak bağlan. Kullanıcı adı ve IP'yi sağlayıcı panelinden al. Terminal uygulaması bilmiyorsan sağlayıcının web konsolunu kullanabilirsin. İstenen ilk GitHub PAT'ını komut satırına değil, Git'in gizli parola istemine yaz.
3. Aşağıdaki komutları sırayla çalıştır:

   ```bash
   sudo apt-get update
   sudo apt-get install -y git sudo
   sudo git -c credential.helper= clone --branch main --single-branch https://github.com/cceyy90/indtkp-asist.git /opt/indtkp
   sudo bash /opt/indtkp/deploy/install.sh
   ```

   Klonlama sırasında GitHub kullanıcı adı sorulursa GitHub kullanıcı adını; parola sorulursa **Fine-grained PAT'ı** yaz. Parola terminalde görünmez. PAT'ı komuta veya URL'ye ekleme. Kurulum betiği `origin/main`'i fetch edip yalnız o commit'ten kurulum yapar; istemde PAT'ı yeniden isteyebilir ve fetch başarısız olursa hiçbir şey kurmadan durur.
4. Kurulum betiği sırayla Telegram `API_ID`, `API_HASH`, gerekiyorsa bildirim botu token'ı ve Telegram giriş bilgilerini ister. Telegram giriş kodu ve varsa iki aşamalı doğrulama parolasını yalnızca bu güvenilir VPS terminaline gir. Ardından kurucu, aynı GitHub PAT'ını ikinci kez gizli istemde alır ve `main` salt-okunur erişimini doğrular. PAT, root korumalı dosyaya kaydedilir; botun Telegram süreci bu PAT'ı almaz.
5. Kurulum bittiğinde `indtkp` servisi çalışır. Telegram'da `/durum` ile bağlantıyı kontrol et. Kurulum veya kimlik doğrulama başarısızsa tekrar denemeden önce terminaldeki hata mesajını incele; gizli değerleri kimseye gönderme.

> İlk klonlama sırasında private depoya erişilemiyorsa token'ın yalnız bu depoya eriştiğini, **Contents: Read-only** izni olduğunu ve süresinin dolmadığını kontrol et. Token'ı komuta yazma.

## Kurulum sonrası — Telegram'dan yönetim

- **`/guncelle`** — Yetkili admin olarak botun kontrol sohbetinde gönder. Yalnız GitHub `main` sürümünü indirir; yeni sürüm önce kontrol edilir. Başarılı başlangıç doğrulanamazsa önceki sürüme geri döner ve sonucu Telegram'dan bildirir. Config, Telegram sırları ve ürün takipleri release kodundan ayrıdır.
- **`/restart`** — Yetkili admin olarak kontrol sohbetinde gönder. Yalnız çalışan servisi yeniden başlatır; kod indirmez veya güncellemez.
- **`/tokenyenile`** — Yalnız yetkili adminin botla yaptığı **özel sohbette** gönder. Bot hazır olduğunu söyledikten sonra yeni Fine-grained PAT'ı ayrı, tek mesaj olarak gönder. 5 dakika içinde gönderilmelidir. Bot önce mesajı silmeyi dener, erişim veya Telegram sınırlamaları nedeniyle silme garanti değildir. Token mesajı sohbet geçmişinde, bildirim önizlemesinde veya başka cihazlarda kalabilir; bunu gizli bilgi gibi koru. Başarısız doğrulamada eski token korunur. Yeni token doğrulandıktan sonra GitHub'da eski token'ı iptal etmeden önce `/guncelle` ile yeni token'ı sınayabilirsin.

Güncelleme, yeniden başlatma ve token değişimi aynı bakım kilidiyle çakışmaya karşı korunur. İşlem sürerken yeniden komut gönderme; botun sonucunu bekle.

Systemd birimlerini veya helper'ları yenilemek için etkin release'in kurucusunu çalıştır: `sudo bash /opt/indtkp/current/deploy/install.sh`. Bu komut da yalnız doğrulanmış GitHub `main` dosyalarını kurar ve çalışan release'i kendiliğinden değiştirmez. Bu düzeltmeden önce kurulmuş bir sunucuda ilk geçiş için [VPS kılavuzundaki](indtkp-vps.md) "Bu değişiklikten önce kurulmuş sunucu" yordamını kullan.

## Yedek: saklanacak üç dosya

Düzenli yedeğin kapsamı yalnızca aşağıdaki üç dosyadır:

1. `/etc/indtkp.env` — Telegram API ve oturum sırları (`SESSION_STRING` dahil). **En hassas dosyadır.**
2. `/etc/indtkp/config.json` — kaynaklar, filtreler ve bot ayarları.
3. `/etc/indtkp/product_watches.json` — web ürün takibi listesi ve hedefleri.

Arşivi oluşturmak için VPS'de şu komutu çalıştırabilirsin (çıktı yalnızca bu üç dosyayı içerir):

```bash
sudo tar -czf "$HOME/indtkp-backup.tar.gz" -C / \
  etc/indtkp.env \
  etc/indtkp/config.json \
  etc/indtkp/product_watches.json
sudo chown "$USER:$USER" "$HOME/indtkp-backup.tar.gz"
chmod 0600 "$HOME/indtkp-backup.tar.gz"
```

Arşivi şifreli SSH dosya aktarımıyla kendi bilgisayarına indir; orada şifreli depoda sakla ve VPS'deki geçici kopyayı güvenli aktarımın doğrulandığında sil. Bu arşiv Telegram sırlarını içerir: **VPS dışında şifrelemeden saklama**; e-posta, sohbet veya herkese açık bulut klasörüne koyma.

GitHub deploy PAT'ı yedekleme: yeni VPS kurarken GitHub'da yeni bir, yalnızca bu depoya salt-okunur PAT oluştur. Böylece eski VPS veya yedeği ele geçirilse bile token'ı ayrıca taşımak zorunda kalmazsın. `/etc/indtkp.github.env`, tüm `/etc`, tüm `/opt/indtkp`, Git checkout'u veya logları yedek kapsamına alma.

## VPS arızasında yeni VPS'ye geçiş

**Aynı Telegram hesabını aynı anda iki çalışan listener'a bağlama.** Eski VPS erişilebiliyorsa önce `sudo systemctl stop indtkp` çalıştır. Erişilemiyorsa sağlayıcı panelinden eski VPS'yi durdur/kapat veya servisin çalışmadığını doğrula. Başka bir sunucu ya da Actions listener'ı varsa onun da kapalı olduğu doğrulanmadan yeni listener'ı başlatma.

1. Sağlayıcı panelinden yeni Ubuntu VPS oluştur ve SSH public key'ini ekle. İlk kurulum adımlarındaki `git clone` ve `deploy/install.sh` komutlarını uygula. GitHub'dan yeni salt-okunur PAT üret; klonlama isteminde ve kurulumun token isteminde gizli olarak kullan.
2. Kurulum tamamlandıktan sonra yeni servisi durdur:

   ```bash
   sudo systemctl stop indtkp
   ```

3. Kendi güvenli bilgisayarında sakladığın yedek arşivini yeni VPS'deki kendi kullanıcı dizinine SCP ile aktar (örnek: yerel bilgisayarında `scp indtkp-backup.tar.gz KULLANICI_ADI@VPS_IP_ADRESI:~/`). Arşiv yalnızca yukarıdaki üç dosyayı içermeli. Şifreli arşiv kullanıyorsan, parolayla yalnızca kendi bilgisayarında aç ve düz arşivi VPS'ye yalnızca şifreli SSH aktarımıyla gönder. Arşivi terminalde açıp içindeki sırları ekrana yazdırma.
4. SSH terminalinde dosyaları geri yükle ve izinleri düzelt:

   ```bash
   sudo tar -xzf "$HOME/indtkp-backup.tar.gz" -C /
   sudo chown root:indtkp /etc/indtkp.env
   sudo chmod 0640 /etc/indtkp.env
   sudo chown indtkp:indtkp /etc/indtkp/config.json /etc/indtkp/product_watches.json
   sudo chmod 0640 /etc/indtkp/config.json /etc/indtkp/product_watches.json
   sudo rm -f "$HOME/indtkp-backup.tar.gz"
   sudo systemctl start indtkp
   ```

   `indtkp-backup.tar.gz` yerine aktardığın arşivin adını kullan. Arşiv şifreliyse önce kendi bilgisayarında güvenli biçimde aç; parolayı sohbet veya komut geçmişinde paylaşma. Arşivde dosyalar farklı yollarla kaydedilmişse bu `tar` komutunu çalıştırmadan yardım al.
5. Telegram'da `/durum` ve `/webtakipler` ile servis ve kayıtlı takipleri kontrol et. Ardından özel sohbette `/tokenyenile` ile yeni PAT'ı tanımlayabilirsin; kurulum sırasında oluşturup etkinleştirdiğin PAT zaten çalışıyorsa bu adım zorunlu değildir. Eski VPS'deki GitHub PAT'ını GitHub Settings'ten iptal et.

Arşiv yoksa `/etc/indtkp.env` içindeki Telegram oturumunu ve özel ayar/listeleri geri getirmek mümkün olmayabilir; eski VPS erişilebilir durumdaysa önce güvenli yedek al. GitHub PAT her zaman yeniden oluşturulabilir, ancak Telegram sırlarını yedek yerine koyamaz.

## Sağlayıcı paneli ne zaman gerekir?

Panel genellikle yeni VPS oluştururken (işletim sistemi, bölge, boyut, SSH key ve ağ kuralları) ve erişilemeyen eski sunucuyu durdururken gerekir. VPS çalıştıktan sonra `/guncelle`, `/restart` ve `/tokenyenile` için panele veya SSH'ye ihtiyaç yoktur. Panel kullanımını azaltmak için sağlayıcının **cloud-init/IaC/API** özelliğiyle Ubuntu, SSH public key ve temel güvenlik ayarlarını otomatik oluşturabilirsin. İlk özel GitHub erişim token'ı ve Telegram giriş doğrulaması ise güvenilir bir ilk terminal/console adımı gerektirir; gizli değerleri cloud-init metnine veya panel kayıt alanlarına düz metin koyma.
