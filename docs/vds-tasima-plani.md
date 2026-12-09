# VDS/VPS Taşıma Planı — indtkp-asist + otoXtra-bot + rlstg-asist

> Bu belge, konuşmalarımızın tamamından çıkarılmış **tek ve eksiksiz** taşıma planıdır.
> Amaç: GitHub Actions bağımlılığını bitirmek (hesap kısıtı riski), üç botu tek bir VPS'te
> 7/24 çalıştırmak, günlük yedek almak ve yeni sunucuya **2 komutla** geçebilmek.
>
> Durum: **AŞAMALI HAZIRLIK** — indtkp VPS kurulum altyapısı bu depoda uygulanıyor; otoXtra ve rlstg ayrı sohbetlerde kendi depolarında hazırlanacak. Üç depo son kez çapraz kontrol edilmeden VDS alınmayacak.
> **GitHub Actions şu anda kapalı/kullanılamaz; hiçbir aşamada yeniden açma veya çalıştırma yok.** VPS doğrulaması doğrudan VPS'te yapılacak.
> Tarih: 2026-11-24 · Dal: `arena/859f03ff-indtkp-asist`

---

## 0. Özet (tek bakışta)

| Karar | Sonuç |
|---|---|
| Nerede çalışacak | Tek VPS — **8 GB / 4 vCPU** (zorunlu değil: 6 GB/3 vCPU da olur; 4 GB sınırda) |
| GitHub'ın rolü | **Sadece kod + ayrı şifreli yedek deposu.** Actions şu anda kapalı; kapalı kalacak |
| `indtkp-asist` | systemd servisi, 7/24 long-polling (~90 MB) |
| `otoXtra-bot` | cron, günde ~10 tetikleme, **tek seferlik çalışıp çıkar** (~600 MB pik) |
| `rlstg-asist` | kalıcı listener + FIFO kuyruk, **aynı anda tek video** (~2–2.5 GB pik) |
| Botlar arası iletişim | `/opt/shared/queue` dosya kuyruğu (+ SQLite kilit) |
| Yedek | Günlük 04:00, şifreli (AES-256), ayrı **private** GitHub deposu, 30 gün saklama |
| Yeni sunucuya geçiş | 2 komut, ~10 dakika |

**Toplam aylık maliyet hedefi:** ~150–450 TL (sağlayıcıya göre).

---

## 1. Neden taşıyoruz — doğru teşhis

Konuşmada netleşti:

- Fatura **$0**; listede görünen ~$204 tamamen "dahil kullanım" indirimiyle karşılanmış.
  Yani sorun **para değil**, **otomasyon deseni**.
- `rlstg-asist` deposu **87 MB** ve içinde video/ffmpeg işleme var → GitHub Actions
  "compute platformu olarak kullanılıyor" görünümü veriyor.
- 7 depo × günde 8–10 tetikleme × ağır iş = **AUP §4 (kitlesel otomatik etkinlik)** riski.
- GitHub Actions'ta cron **en az 5 dk**, yoğunlukta **30–60 dk gecikir** →
  "tam saatinde paylaşım" orada zaten güvenilir değil.

**Sonuç:** Kod GitHub'da kalır (versiyon kontrolü + yedek). **Çalıştırma VPS'e taşınır.**

> ⚠️ GitHub Actions'ı **kapatmadan** VPS'e geçmek riski bitirmez. Plan, Faz 6'da
> Actions'ın devre dışı bırakılmasını içeriyor.

---

## 2. Hedef mimari

```
VPS  (Ubuntu 24.04 LTS, 8 GB / 4 vCPU, TR lokasyon önerilir)
│
├── systemd ─ indtkp.service        → 7/24 Telegram dinleme (long-poll)
│                                     RSS ~90 MB, pik ~110 MB
│
├── systemd ─ rlstg-listener.service → 7/24 Telegram long-poll (bot token)
│     └── FIFO kuyruk: /opt/shared/queue/incoming/
│         her video tek tek: indir → pipeline (ffmpeg + Gemini TTS) → çıktı
│         RSS idle ~200 MB, pik ~2.5 GB, CPU 1 çekirdek
│
├── cron ── otoXtra   :05,:35 her saat  (flock ile tek örnek)
│                                     RSS pik ~600 MB, ~10 dk
│
├── cron ── rlstg-yayin  her 5 dk      → /opt/shared/queue/scheduled/ zamanı geleni yayınlar
│
├── cron ── yedekle.sh   04:00         → şifreli yedek → private GitHub deposu
│
├── /opt/shared/queue/                 → botlar arası dosya kuyruğu
│     ├── incoming/     rlstg'nin işleyeceği videolar
│     ├── processed/    işlenmiş, yayına hazır (mp4 + json)
│     ├── scheduled/    zamanı bekleyen yayınlar
│     ├── done/         yayınlanmış (arşiv)
│     └── failed/       hatalı (elle inceleme)
│
├── swap 2 GB  (sigorta — sadece baskı altında devreye girer)
└── ufw + fail2ban + unattended-upgrades
```

### Kaynak bütçesi (en kötü senaryo dâhil)

| Bileşen | Boşta | Pik |
|---|---|---|
| Ubuntu + sistem | 350 MB | 450 MB |
| indtkp | 90 MB | 110 MB |
| rlstg listener (boşta) | 200 MB | — |
| rlstg işleme (tek video) | — | 2 500 MB |
| otoXtra (cron, kısa) | 0 | 600 MB |
| Yedek script | 0 | 100 MB |
| **Eşzamanlı en kötü** | — | **≈ 3.5–3.8 GB** |

`flock` sayesinde otoXtra ile rlstg işleme **aynı saniyeye denk gelmez**;
buna rağmen 4 GB'de pay kalmıyor → **6–8 GB önerilir**, 4 GB ancak 2 GB swap ile.

---

## 3. Faz 0 — Karar ve ön koşullar (0 TL, 1 gün)

**Yapılacaklar**

1. VPS sağlayıcı + paket seç: **8 GB / 4 vCPU / 80 GB SSD**, Ubuntu 24.04.
   - TR lokasyon (Natro, Turhost, Radore, Vargonen, Hostixo) → Türk sitelerinden
     veri çekmede daha az engel, düşük gecikme. ~300–450 TL/ay.
   - Yurt dışı (Hetzner CX32 ≈ €7, Contabo) → daha ucuz, ama Meta/Cloudflare
     engelleri biraz daha sık.
2. **IP tipi endişesi yok**: her VDS IP'si "datacenter"dır; "İstanbul" etiketi
   coğrafi konumdur, bağlantı tipi değil. Botlar **resmî API** kullanıyor
   (tarayıcı otomasyonu yok) → sorun çıkmaz.
   Doğrulama: `curl -s https://ipinfo.io/json` → `"hosting": true` **normaldir**.
3. **Ayrı GitHub hesabında private yedek deposu** aç: `vps-yedek`.
   (Aynı hesap kapanırsa yedek de gider — ayrı hesap olmalı.)
4. Şifreleme parolasını **sunucu dışında** sakla (parola yöneticisi / yazılı kâğıt).
5. DNS/domain **gerekmiyor** (long-polling kullanacağız, webhook yok).

**Çıktı:** VPS erişim bilgileri + `vps-yedek` deposu + yedek parolası hazır.

---

## 4. Faz 1 — Sunucuyu kur (≈30 dk)

```bash
# 1) Temel paketler
apt update && apt install -y python3.12 python3-venv python3-pip ffmpeg git \
    rsync openssl curl ufw fail2ban unattended-upgrades sqlite3

# 2) Swap (2 GB) — sigorta
fallocate -l 2G /swapfile && chmod 600 /swapfile
mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
sysctl -w vm.swappiness=10 && echo 'vm.swappiness=10' >> /etc/sysctl.conf

# 3) Güvenlik
ufw default deny incoming && ufw default allow outgoing
ufw allow 22/tcp && ufw --force enable
systemctl enable --now fail2ban

# 4) Saat dilimi (cron'lar TR saatine göre çalışsın)
timedatectl set-timezone Europe/Istanbul

# 5) Dizinler
mkdir -p /opt/{indtkp,otoxtra,rlstg,shared/queue/{incoming,processed,scheduled,done,failed},yedekler,bin}
```

> **SSH anahtarıyla giriş** önerilir; parola girişi kapatılmalı (`/etc/ssh/sshd_config`
> → `PasswordAuthentication no`). Sağlayıcı panelinden anahtar eklemek en kolayı.

---

## 5. Faz 2 — Kodları indir ve bağımlılıkları kur (≈20 dk)

```bash
# Her bot kendi venv'inde (bağımlılık çakışması olmasın)
for d in indtkp otoxtra rlstg; do python3 -m venv /opt/$d/.venv; done

git clone https://github.com/cceyy90/indtkp-asist.git /opt/indtkp
git clone https://github.com/cnbrkc/otoXtra-bot.git  /opt/otoxtra
git clone https://github.com/cnbrkc/rlstg-asist.git  /opt/rlstg

/opt/indtkp/.venv/bin/pip install -r /opt/indtkp/requirements.txt
/opt/otoxtra/.venv/bin/pip install -r /opt/otoxtra/requirements.txt
/opt/rlstg/.venv/bin/pip install -r /opt/rlstg/requirements.txt
```

> **`rlstg` ffmpeg'i**: `imageio-ffmpeg` paketi kendi ffmpeg'ini getirir; sistemdeki
> `ffmpeg` de kurulu olsun (yedek). Kod önce `imageio_ffmpeg`'i, bulamazsa `ffmpeg`'i
> kullanıyor (`core/media.py:27-33`).

---

## 6. Faz 3 — Sırlar / ortam dosyaları (≈20 dk)

Env dosyaları sır içerir; yalnız ilgili servis kullanıcısı okuyabilmeli. indtkp için sahiplik `root:indtkp`, izin `0640` olur. Sırları Git'e **asla** ekleme.

### `/etc/indtkp.env` (bu depodaki kurulum aracı üretir)
```dotenv
API_ID=1234567
API_HASH=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
SESSION_STRING=...                  # configure-secrets.sh üretir; ekrana basmaz
NOTIFY_BOT_TOKEN=...                # private_control=true olduğu için gerekli
CONFIG_FILE=/etc/indtkp/config.json # canlı config checkout dışındadır
DEPLOYMENT_MODE=server
AUTO_RESTART=false
# GH_PAT ve CONFIG_PUSH_TOKEN tanımlanmaz; sunucu GitHub'a config push etmez.
```

`sudo bash /opt/indtkp/deploy/configure-secrets.sh` API bilgilerini ve bildirim token'ını
sorar, Telegram OTP/2FA ile session'ı VPS'te üretir ve root:indtkp 0640 dosyaya yazar.
Tokenlar terminalde gösterilmez. `ADMIN_USER_ID` ve benzeri uygulama ayarları `config.json`
dosyasındadır. otoXtra/rlstg sırları kendi env dosyalarında ayrı saklanır.

> `appstate.py`'deki `AUTO_RESTART` değişkeni VPS'te **kullanılmaz**; sürekliliği
> systemd `Restart=always` sağlar. Actions'a yenileme çağrısı yapılmaz.

### `/etc/otoxtra.env`
```dotenv
GEMINI_API_KEY=...
GROQ_API_KEY=...
HUGGINGFACE_API_KEY=...
TELEGRAM_BOT_TOKEN=...
FB_PAGE_ID=...
FB_PAGE_TOKEN=...
IG_USER_ID=...
THREADS_USER_ID=...
THREADS_TOKEN=...
# Cloudflare Worker tetikleyicisi ve GH_PAT VPS'te GEREKMEZ
```

### `/etc/rlstg.env`
```dotenv
TELEGRAM_BOT_TOKEN=...      # aynı bot olabilir; ayrı bot önerilir
GEMINI_API_KEYS=key1,key2   # TTS + analiz
# Yayın hedefleri (mevcut kodda kullanılan anahtarlar korunur)
FB_PAGE_ID=...
FB_PAGE_TOKEN=...
IG_USER_ID=...
THREADS_TOKEN=...
```

**Sırların taşınması:** GitHub Actions secret'ları **okunamaz** (yalnızca yazılabilir).
Bu yüzden değerler elle girilir — Telegram `my.telegram.org`, Meta Business, Google AI Studio
panellerinden alınır. `SESSION_STRING` için repo'daki `session_generator_colab.ipynb` kullanılır.

---

## 7. Faz 4 — Üç servisi çalıştır

### 7.1 `indtkp` → systemd (bu depoda hazır)

`deploy/telegram-filter.service` artık doğrudan VPS için hazırdır: `indtkp` servis kullanıcısı,
`/opt/indtkp/.venv`, `/etc/indtkp.env`, `MemoryMax=1G`, güvenlik kısıtları ve SIGTERM ile
kapanışta cursor kaydı içerir. İlk kurulumdan sonra servis adı `indtkp.service` olur.

```bash
sudo systemctl status indtkp
sudo journalctl -u indtkp -f
```

İlk kurulum için [VPS kılavuzundaki](indtkp-vps.md) üç komut kullanılır: public depoyu
`/opt/indtkp` altına klonla, `sudo bash /opt/indtkp/deploy/install.sh` çalıştır, kurulum
sorularına VPS terminalinde cevap ver. Kurucu `--check` başarılı olmadan servisi başlatmaz.

> **Canlı config ve durum dosyaları repo dışındadır:** `/etc/indtkp/config.json` ve
> `/etc/indtkp/product_watches.json`. `CONFIG_FILE` bunu belirler. `gitops.py` sunucu
> modunda yalnızca bu yerel kalıcı dosyaları yazar; `GH_PAT` gerekmez ve hiçbir
> `skip-worktree` hilesi kullanılmaz. Update script'i sadece kodu günceller.

### 7.2 `otoXtra` → cron (tek seferlik çalışır, `main()` çıkıyor)

`core/orchestrator.py:449` `main()` çalışıp **sonlanıyor**; kendi içinde günlük limit
(`max_daily_posts=10`) ve minimum aralık kontrolü var. Yani cron ile saat başı tetiklemek
**güvenli** (limit dolunca "skip" deyip çıkar).

```bash
# /etc/cron.d/otoxtra
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
5,35 * * * * root cd /opt/otoxtra && set -a && . /etc/otoxtra.env && set +a && \
  flock -n /var/lock/otoxtra.lock /opt/otoxtra/.venv/bin/python -m core.orchestrator \
  >> /var/log/otoxtra.log 2>&1
```

- `flock -n`: önceki çalışma bitmediyse **atlar** (üst üste binme yok).
- Günlük 10 paylaşım limiti kodda var; saatlik 2 tetikleme = günde 48 → limit
  dolunca sessizce çıkar. İstersen `5,35` yerine `0 */2 * * *` ile 12 tetiklemeye indir.

### 7.3 `rlstg` → iki parça: listener (systemd) + yayıncı (cron)

**Önemli mimari değişiklik.** Bugün zincir şöyle:
`Telegram → Cloudflare Worker → GitHub Actions (video indirir, işler, paylaşır)`.
VPS'te Cloudflare ve Actions kalkacağı için:

- **Yeni:** kalıcı listener Telegram'ı **long-poll** eder (`getUpdates`), videoyu indirir.
- **Aynen korunur:** `pipeline_calistir(...)` — işleme mantığı (ffmpeg, Gemini TTS, DUO).
- **Değişir:** yayın, kuyruktan zamanı gelince yapılır (cron, 5 dk'da bir).

`rlstg-listener.service`:
```ini
[Unit]
Description=rlstg-asist Telegram video intake (long-poll)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/rlstg
EnvironmentFile=/etc/rlstg.env
ExecStart=/opt/rlstg/.venv/bin/python /opt/rlstg/telegram/telegram_listener.py
Restart=always
RestartSec=15
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=6

[Install]
WantedBy=multi-user.target
```

**Listener'ın yapması gerekenler (yeni dosya, ~120 satır):**
1. `getUpdates` long-poll (offset kalıcı: `/opt/rlstg/data/offset.json`).
2. Yalnızca izinli `chat_id` kabul et (mevcut `ALLOWED_CHAT_IDS` mantığı taşınır).
3. Video dosyası ise → `getFile` + indir → `/opt/shared/queue/incoming/`'ye taşı.
4. Aynı `update_id` ikinci kez işlenmesin (SQLite ile idempotency).
5. **Bot API indirme limiti 20 MB** — büyük videolar için sınırı kontrol et,
   aşarsa kullanıcıya net mesaj gönder ("bu yol 20 MB ile sınırlı").
   *(Alternatif: Telethon tabanlı dinleyici → 2 GB'a kadar. `indtkp` zaten Telethon
   kullanıyor; aynı altyapı buraya da taşınabilir. Kararı Faz 8'de veriyoruz.)*

`rlstg-worker` (kuyruğu tüketir, tek video):
```bash
# /opt/bin/rlstg-worker.sh
#!/bin/bash
set -euo pipefail
set -a; . /etc/rlstg.env; set +a
cd /opt/rlstg
exec 9>/var/lock/rlstg.lock
flock -n 9 || exit 0                      # zaten çalışıyor → atla
NEXT=$(ls -1 /opt/shared/queue/incoming/*.mp4 2>/dev/null | head -1) || exit 0
[ -z "$NEXT" ] && exit 0

/opt/rlstg/.venv/bin/python -m telegram.telegram_pipeline_worker \
    --input "$NEXT" --out-dir /opt/shared/queue/processed \
  >> /var/log/rlstg.log 2>&1 || { mv "$NEXT" /opt/shared/queue/failed/; exit 1; }
mv "$NEXT" /opt/shared/queue/done/"$(basename "$NEXT")"
```

```bash
# /etc/cron.d/rlstg
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
*/2 * * * * root /opt/bin/rlstg-worker.sh        # kuyrukta iş varsa tek tek işle
*/5 * * * * root /opt/bin/rlstg-yayin.sh         # zamanı gelen yayınları paylaş
```

`flock` sayesinde **aynı anda asla iki video işlenmez** — istediğin kural bu.

---

## 8. Faz 5 — Botlar arası iletişim (`rlstg` → `otoXtra`)

### Sözleşme: `processed/<isim>.json`

```json
{
  "job_id": "2026-11-24T09-00-00_a1b2",
  "video": "video_2026-11-24T09-00-00_a1b2.mp4",
  "caption": "Kapak başlığı + açıklama…",
  "hashtags": ["#firsat", "#indirim"],
  "platforms": ["facebook", "instagram", "threads"],
  "schedule_at": "2026-11-24T20:00:00+03:00",
  "created_at": "2026-11-24T09:04:11+03:00",
  "state": "ready"
}
```

### Akış

```
1) Sen Telegram'a video atarsın
2) rlstg-listener indirir → queue/incoming/
3) rlstg-worker (cron 2 dk) işler → queue/processed/ (mp4 + json, state=ready)
4) rlstg-yayin (cron 5 dk): schedule_at geldi mi?
      ├─ EVET ve platforms ⊇ {fb,ig,threads} → kendisi yayınlar → done/
      └─ HAYIR → otoXtra'ya devreder (aşağıdaki köprü)
5) otoXtra cron (:05,:35) çalışırken ÖNCE kuyruğa bakar (mevcut
   `_run_telegram_priority_share()` genişletilir) → hazır işi paylaşır → done/
```

### `otoXtra` tarafındaki değişiklik (küçük ve geri alınabilir)

`core/orchestrator.py:389` `_run_telegram_priority_share()` zaten "Telegram'dan gelen
öncelikli içerik varsa normal akışı durdur ve onu paylaş" mantığında. Bu fonksiyonun
**veri kaynağına** ikinci bir yol eklenir:

```python
# bugün:  telegram_payload = tg_platform.consume_pending_shareable_content()
# sonrası: aynı sözleşme, dosya kuyruğundan da okunur

def _consume_file_queue_payload():
    for meta_path in sorted(Path("/opt/shared/queue/processed").glob("*.json")):
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("state") != "ready":
            continue
        if meta.get("schedule_at") and parse(meta["schedule_at"]) > now_tr():
            continue
        return meta          # video + caption aynı sözleşmede
    return None
```

**Avantaj:** Yeni bir servis yok; otoXtra'nın mevcut yayın hattı (FB/IG/Threads
paylaşımı, istatistik, rapor) aynen kullanılır. Risk düşük, geri alma kolay
(fonksiyon çağrısını kaldır → eski davranış).

> Alternatif (daha sıkı ayrım): `queue` için küçük bir HTTP servisi (`FastAPI`,
> 127.0.0.1:8080). Gerek yok; dosya kuyruğu aynı sunucuda en basit ve en dayanıklı yol.

---

## 9. Faz 6 — GitHub tarafını sakinleştir (Actions zaten kapalı)

**Önemli güncel durum:** Actions şu anda devre dışı ve çalıştırılamıyor. Hiçbir workflow'u
tekrar etkinleştirme, dispatch etme veya test amacıyla tetikleme. Bu nedenle eski plandaki
"bir hafta Actions açık paralel çalışsın, sonra kapat" adımı **iptal edildi**.

| Adım | Ne yapılır | Durum |
|---|---|---|
| 6.1 | indtkp Actions workflow'ları kapalı kalır; yeni çalışma tetiklenmez | Şimdi |
| 6.2 | otoXtra Actions ve Cloudflare tetikleyicileri VPS'e geçince kaldırılır/etkisiz bırakılır | otoXtra sohbetinde hazırlanacak |
| 6.3 | rlstg webhook intake devre dışı kalır; VPS listener'a geçilir | rlstg sohbetinde hazırlanacak |
| 6.4 | `indtkp` VPS'i `DEPLOYMENT_MODE=server` ile çalışır; config GitHub'a push edilmez | Bu depodaki kod hazırlandı |
| 6.5 | Repo visibility yalnızca ayrı güvenlik kararıyla değiştirilir | Opsiyonel; yedek deposu private olmalı |

Doğrulama artık Actions log'unda değil, VPS'te `systemctl`, `journalctl`, bot komutları ve
kabul ölçütleriyle yapılır. Tek Telegram hesabını aynı anda iki listener'a bağlamamak için
VPS indtkp başlatılmadan önce eski runner'ın gerçekten kapalı olduğuna emin ol.

---

## 10. Faz 7 — Yedekleme ve yeni sunucuya geçiş

### 7.1 Yedek parolası (sunucu dışında!)

```bash
# Sunucuda DEĞİL, parola yöneticinde / kâğıtta:
openssl rand -base64 32 > /root/.yedek-anahtar   # sadece ilk kurulumda oluştur
# çıktıyı parola yöneticisine kopyala, sonra dosyayı sil (veya USB'de tut)
```

> Parola kaybolursa yedekler **açılamaz**. Bitwarden/1Password + yazılı kopya önerilir.

### 7.2 `/opt/bin/yedekle.sh`

```bash
#!/bin/bash
# Günlük 04:00 — kod, sırlar (şifreli), veri, sistem durumu
set -euo pipefail
TARIH=$(date +%Y-%m-%d)
VPS_ID=${VPS_ID:-vps1}
YEDEK=/opt/yedekler
KEY=/root/.yedek-anahtar
mkdir -p "$YEDEK/sirlar" "$YEDEK/veri" "$YEDEK/sistem"

# A) Sırlar + session + config → ŞİFRELİ (indtkp canlı state /etc/indtkp altında)
tar czf - /etc/indtkp.env /etc/otoxtra.env /etc/rlstg.env \
          /etc/indtkp /etc/otoxtra /etc/rlstg 2>/dev/null \
  | openssl enc -aes-256-cbc -pbkdf2 -salt -pass file:"$KEY" \
  > "$YEDEK/sirlar/sirlar-$VPS_ID-$TARIH.tar.gz.enc"

# B) Veri: kuyruk + state + bot verileri (video dosyaları hariç, boyut için)
tar czf "$YEDEK/veri/veri-$VPS_ID-$TARIH.tar.gz" \
    --exclude='*.mp4' --exclude='*.wav' \
    /opt/shared/queue /opt/rlstg/data /opt/otoxtra/data 2>/dev/null || true

# C) Sistem durumu
dpkg --get-selections            > "$YEDEK/sistem/paketler-$TARIH.txt"
crontab -l                       > "$YEDEK/sistem/cron-$TARIH.txt" 2>/dev/null || true
systemctl list-unit-files --state=enabled > "$YEDEK/sistem/servisler-$TARIH.txt"
cp -r /etc/cron.d                "$YEDEK/sistem/cron.d-$TARIH" 2>/dev/null || true

# D) GitHub'a it (private depo: cnbrkc/vps-yedek)
cd "$YEDEK"
if [ ! -d .git ]; then
  git init -q && git remote add origin git@github.com:cnbrkc/vps-yedek.git
  git checkout -q -b main
fi
git add -A
git -c user.name="yedek" -c user.email="yedek@local" commit -q -m "yedek $VPS_ID $TARIH" || exit 0
git push -q origin main

# E) 30 günden eski yerel yedekleri sil
find "$YEDEK" -type f -mtime +30 -delete
```

```bash
# /etc/cron.d/yedek
0 4 * * * root /opt/bin/yedekle.sh >> /var/log/yedek.log 2>&1
```

**Ek güvence (öneri):** aynı şifreli sırlar dosyasını **ikinci bir yere** kopyala
(ör. Backblaze B2 / başka bir sunucu / e-posta kendine). Tek nokta kalmasın.

### 7.3 `/opt/bin/kur.sh` — yeni sunucuda tek komut

```bash
#!/bin/bash
# YENİ VPS'te: bash <(curl -fsSL https://raw.githubusercontent.com/cnbrkc/vps-yedek/main/kur.sh)
set -euo pipefail
echo "== 1/6 paketler =="
apt update && apt install -y python3.12 python3-venv ffmpeg git rsync openssl curl ufw fail2ban
echo "== 2/6 swap + saat =="
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
timedatectl set-timezone Europe/Istanbul
echo "== 3/6 kod =="
mkdir -p /opt/{shared/queue/{incoming,processed,scheduled,done,failed},bin}
git clone https://github.com/cceyy90/indtkp-asist.git /opt/indtkp
git clone https://github.com/cnbrkc/otoXtra-bot.git  /opt/otoxtra
git clone https://github.com/cnbrkc/rlstg-asist.git  /opt/rlstg
for d in indtkp otoxtra rlstg; do
  python3 -m venv /opt/$d/.venv
  /opt/$d/.venv/bin/pip install -q -r /opt/$d/requirements.txt
done
echo "== 4/6 sırları geri yükle (şifreli) =="
git clone https://github.com/cnbrkc/vps-yedek.git /opt/yedekler-restore
SON=$(ls -t /opt/yedekler-restore/sirlar/sirlar-*.enc | head -1)
openssl enc -d -aes-256-cbc -pbkdf2 -pass file:/root/.yedek-anahtar \
    -in "$SON" | tar xzf - -C /
FIRST=$(ls -t /opt/yedekler-restore/veri/veri-*.tar.gz | head -1)
tar xzf "$FIRST" -C /
echo "== 5/6 servisler + cron =="
cp /opt/yedekler-restore/sistem/cron.d-*/* /etc/cron.d/ 2>/dev/null || true
cp /opt/indtkp/deploy/telegram-filter.service /etc/systemd/system/indtkp.service
systemctl daemon-reload && systemctl enable --now indtkp.service
echo "== 6/6 güvenlik =="
ufw allow 22/tcp && ufw --force enable && systemctl enable --now fail2ban
echo "✅ Hazır. Kontrol: systemctl status indtkp; journalctl -u indtkp -f"
```

**Yeni sunucuya geçiş = 2 komut:**

```bash
scp ~/yedek-anahtar root@YENI_IP:/root/.yedek-anahtar     # 1) anahtarı taşı
ssh root@YENI_IP 'bash <(curl -fsSL https://raw.githubusercontent.com/cnbrkc/vps-yedek/main/kur.sh)'  # 2) kur
```

> Not: `vps-yedek` **private** olduğu için `kur.sh`'i görmek üzere bir PAT gerekir;
> en basiti `kur.sh`'i kendi bilgisayarına indirip `scp` ile sunucuya atmaktır.

---

## 11. Faz 8 — Devreye alma ve doğrulama (kritik)

**Aşamalı canlı doğrulama — Actions kullanılmadan**
- GitHub Actions kapalı kalır; indtkp doğrulaması VPS `systemd` ve Telegram komutlarıyla yapılır.
- Her bot için tek tüketici kuralı korunur: VPS listener açılmadan önce ilgili eski webhook/runner kapalı olmalı. Actions çalıştırma yok.
- Önce `indtkp.service`, sonra otoXtra cron, en son rlstg listener + tek-video kuyruğu canlıya alınır.

**VDS alındıktan sonraki kabul ölçütleri:**

| # | Ölçüt | Komut |
|---|---|---|
| 1 | indtkp 30 dk kesintisiz, mesaj iletimi doğru | `systemctl status indtkp` · `journalctl -u indtkp -n 50` |
| 2 | rlstg tek video işledi, RAM zirvesi < 3 GB | `systemd-cgtop` veya `/usr/bin/time -v` |
| 3 | OOM yok | `dmesg \| grep -i 'killed process'` → **boş** |
| 4 | swap kullanımı düşük | `free -m` · `vmstat 5` |
| 5 | otoXtra paylaşım yaptı, istatistik doğru | `/var/log/otoxtra.log` |
| 6 | kuyruk → otoXtra köprüsü çalıştı | `ls /opt/shared/queue/done/` |
| 7 | yedek deposunda dosya var | `gh repo view cnbrkc/vps-yedek` |
| 8 | Deneme geri yükleme (ikinci bir test VPS'te) | `kur.sh` → bot ayağa kalktı mı |

Actions'ı sonradan kapatma adımı **yok**; kapalı kalır. Cloudflare Worker eski tetikleyici olarak kullanılmaz; rlstg listener devredeyken webhook çakışması kontrol edilir.

---

## 12. Faz 9 — İşletim (kalıcı düzen)

| İş | Zamanlama |
|---|---|
| Log rotasyonu | `/etc/logrotate.d/bots` — günlük, 14 gün |
| `unattended-upgrades` | güvenlik yamaları otomatik |
| Haftalık kontrol | `dmesg` OOM, `df -h`, `free -m`, yedek deposu boyutu |
| Aylık | `git pull` + `pip install -r requirements.txt` (kontrollü, `deploy/guncelle.sh` ile) |
| Uyarı (öneri) | küçük bir script: bot çöktüyse / disk %90 ise Telegram'dan mesaj |

**Kod güncelleme akışı ("GitHub'da düzelt → VPS'te çek"):**

```bash
# indtkp için hazır ve doğrulamalı güncelleme aracı (etkin release üzerinden):
sudo bash /opt/indtkp/current/deploy/update.sh
```

Bu araç `main` dalını çeker, önceki commit'i saklar, config/secrets kontrolü yapar ve
başarısızlıkta kodu geri alır. Canlı config ve ürün verisi checkout dışında kaldığı için
`stash` veya `skip-worktree` kullanılmaz. otoXtra/rlstg update ve ortak tek-komut kurulum
aracı, o depolar hazırlandıktan sonra birleştirilecektir.

- Ben GitHub'da PR açarım → sen merge edersin → VPS'te ilgili `update.sh` çalıştırılır.
- İstersen Telegram'dan `/guncelle` komutu (Faz 10, opsiyonel).

---

## 13. Faz 10 — Opsiyonel iyileştirmeler (sonra)

| # | Ne | Fayda |
|---|---|---|
| 10.1 | `indtkp`'ye `/guncelle` Telegram komutu | SSH'sız güncelleme |
| 10.2 | Telegram'dan `/durum` komutu (RAM, disk, kuyruk) | Telefonla izleme |
| 10.3 | `rlstg` listener'ı **Telethon**'a çevir | 20 MB indirme limiti kalkar (2 GB) |
| 10.4 | `otoXtra` aday fotoğraf 20 → 3 | RAM 600 → ~200 MB |
| 10.5 | `uptime-kuma` / `monit` | çökme bildirimi |
| 10.6 | İkinci ucuz VPS (soğuk yedek) | yedekten 10 dk'da devreye girer |

---

## 14. Risk tablosu ve karşılıklar

| Risk | Etki | Karşılık |
|---|---|---|
| VPS sağlayıcı çöker | Botlar durur | Günlük yedek + `kur.sh` → 10 dk'da taşınır |
| OOM (RAM yetmez) | Bot/servis ölür | 8 GB + 2 GB swap + `flock` + `MemoryMax` |
| Çift paylaşım (iki kaynak) | Aynı içerik iki kez | Faz 8: önce tek tüketiciye indir, sonra geçiş |
| Sırlar sızar | Hesap ele geçer | env dosyası `root:indtkp 0640`, repo'ya sır koyma, yedek şifreli, `fail2ban` |
| Yedek parolası kaybı | Yedek açılmaz | Parola sunucu dışında, 2 kopya |
| Telegram 20 MB limiti | Büyük video işlenemez | Faz 10.3 (Telethon) veya videoyu küçült |
| `config.json` çakışması | Ayarlar sıfırlanır | indtkp canlı config `/etc/indtkp/config.json` altında, repo dışında; update script'i kodu günceller |
| GitHub Actions tekrar açılır | Ban riski geri gelir | Faz 6.5 kalıcı kapatma + panel kontrolü |

---

## 15. Zaman çizelgesi

| Sıra | İş | Süre |
|---|---|---|
| 1 | indtkp kodu + VPS kurulumu/sır saklama hazırla, PR incele/merge et | bu sohbet |
| 2 | otoXtra deposunu ayrı sohbette hazırla | sonra |
| 3 | rlstg deposunu ayrı sohbette hazırla; listener kararını ver | sonra |
| 4 | Üç depo bağlamı, kuyruk, yedek ve geri alma planını çapraz kontrol et; sadece uygunsa VDS al | VDS öncesi zorunlu |
| 5 | Ortak VPS kurulumu, secrets girişi, servisleri sırayla başlat | 1–2 saat |
| 6 | Kabul ölçütleri + şifreli off-site yedek/restore testi | birkaç gün ölçüm |
| 7 | Actions kapalı kalır; olağan güncelleme `update.sh` ile yapılır | sürekli |

---

## 16. Yapılacak kod işleri (benim tarafım)

| # | Dosya | Ne | Risk |
|---|---|---|---|
| K1 | `deploy/telegram-filter.service` | VPS servisi, `MemoryMax`, güvenlik kısıtları ve SIGTERM kapanışı | ✅ Bu PR'da hazır |
| K2 | `deploy/rlstg-listener.service` | Yeni (rlstg deposunda) | Düşük |
| K3 | `rlstg/telegram/telegram_listener.py` | Yeni long-poll listener (~120 satır) | Orta |
| K4 | `rlstg` worker CLI | `--input/--out-dir` kabul eden sarmalayıcı | Düşük |
| K5 | `otoxtra/core/orchestrator.py` | `_consume_file_queue_payload()` ekle | Düşük (geri alınabilir) |
| K6 | `deploy/queue-schema.md` | JSON sözleşmesi (tek kaynak) | Yok |
| K7 | `deploy/install.sh`, `configure-secrets.sh`, `update.sh` + ortak yedek/kur scriptleri | indtkp kurulum, güvenli sır girişi ve kontrollü kod güncellemesi hazır; şifreli off-site yedek ve 3 botluk `kur.sh` diğer depolar bağlanınca tamamlanacak | Kısmi, kalan ortak işler sonra |
| K8 | `docs/vds-tasima-plani.md` + `docs/indtkp-vps.md` | Üç bot planı + indtkp adım adım VPS kılavuzu | Bu PR'da güncellendi |
| K9 | (Ops) `indtkp` `/guncelle` komutu | Faz 10.1 | Orta |

> K3 en büyük iş. Alternatif: listener'ı Telethon ile yaz (K3-T) → 20 MB limiti yok,
> `indtkp`'deki mevcut desenler yeniden kullanılır. Faz 8'de karar verilebilir.

---

## 17. Neyi **yapmıyoruz** (bilinçli kararlar)

- ❌ **Modem'de (Hopper/Viva) barındırma** — 256 MB yetmez, OOM ağ erişimini düşürür.
  Viva'yı **mesh AP** olarak kullanmak bedava menzil kazancı (ayrı, bağımsız iş).
- ❌ **Titan/Keenetic yükseltmesi** (~9 145 TL) — 100 Mbps hat için gereksiz.
- ❌ **Residential proxy** — botlar resmî API kullanıyor; datacenter IP sorun değil.
- ❌ **Kendi Git sunucusu (Gitea)** — GitHub kod için yeterli, sadece Actions kapatılır.
- ❌ **Ham MTProto yazmak** — gerek yok, Telethon yeterli.

---

## 18. Sıradaki adımlar (VPS almadan önce)

1. Bu depodaki indtkp VPS kurulumunu ve güvenli sır girişini tamamla; PR'ı `main`e al.
2. Yeni sohbette otoXtra deposunu bağla; aynı mimariye göre VPS hazırlığını yap.
3. Ardından yeni sohbette rlstg deposunu bağla; K3 listener tercihini (Bot API 20 MB veya Telethon 2 GB) orada netleştir.
4. Son bir sohbette üç deponun kurulum, sırlar, servisler, dosya kuyruğu, zamanlama, yedek ve geri alma uyumunu birlikte kontrol et.
5. Ancak çapraz kontrol + şifreli off-site yedek/restore testi tamamlanınca VPS satın al; sonra ortak kurulum komutuyla sırları VPS'te girip servisleri başlat.

**Bu sırada Actions'ı çalıştırma veya yeniden açma yok.** İndtkp için bugün VPS alınması
istenmiyor; amaç önce üç repo bağlamını tamamlamak ve hiçbir entegrasyon boşluğu bırakmamak.

---

*Bu plan konuşmalarımızdaki tüm kararları içerir: zram/Viva değerlendirmesi, Hopper
uygunluğu, VDS/datacenter-IP teşhisi, `otoXtra` RAM levers (20→3 aday), video kuyruğu,
`rlstg` ↔ `otoXtra` köprüsü, yedekleme + 2 komutla geçiş, GitHub Actions'ı kapatma,
ve ölçülmüş RAM profilleri (indtkp ~54 MB ölçüldü; otoXtra ~600 MB kod analizi).*
