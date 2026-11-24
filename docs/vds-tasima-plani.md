# VDS/VPS Taşıma Planı — indtkp-asist + otoXtra-bot + rlstg-asist

> Bu belge, konuşmalarımızın tamamından çıkarılmış **tek ve eksiksiz** taşıma planıdır.
> Amaç: GitHub Actions bağımlılığını bitirmek (hesap kısıtı riski), üç botu tek bir VPS'te
> 7/24 çalıştırmak, günlük yedek almak ve yeni sunucuya **2 komutla** geçebilmek.
>
> Durum: **PLAN** — henüz hiçbir kod değişikliği yapılmadı.
> Tarih: 2026-11-24 · Dal: `arena/859f03ff-indtkp-asist`

---

## 0. Özet (tek bakışta)

| Karar | Sonuç |
|---|---|
| Nerede çalışacak | Tek VPS — **8 GB / 4 vCPU** (zorunlu değil: 6 GB/3 vCPU da olur; 4 GB sınırda) |
| GitHub'ın rolü | **Sadece kod + yedek deposu.** Actions **kapatılacak** (ban riskinin kaynağı) |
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

git clone https://github.com/cnbrkc/indtkp-asist.git /opt/indtkp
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

Her bot için `.env`, izin `600`, sahibi `root`.

### `/etc/indtkp.env`
```dotenv
API_ID=1234567
API_HASH=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
SESSION_STRING=1BVtsOK...
ADMIN_USER_ID=123456789
CONFIG_FILE=/opt/indtkp/config.json
# VPS'te GitHub'a config push ETME (tek yazma kaynağı GitHub olsun):
# GH_PAT ve CONFIG_PUSH_TOKEN bilinçli olarak BOŞ
```

> `appstate.py`'deki `AUTO_RESTART` değişkeni VPS'te **kullanılmaz**; sürekliliği
> systemd `Restart=always` sağlar. GitHub Actions zamanlayıcısı kapanacağı için
> bu mekanizmaya gerek kalmıyor.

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

### 7.1 `indtkp` → systemd (repoda hazır dosya var)

`deploy/telegram-filter.service` mevcut; VPS yollarına göre güncellenir:

```ini
[Unit]
Description=Telegram indirim takipçisi (indtkp-asist)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/indtkp
EnvironmentFile=/etc/indtkp.env
ExecStart=/opt/indtkp/.venv/bin/python /opt/indtkp/bot.py
Restart=always
RestartSec=15
# bellek sızıntısına karşı güvenlik ağı (servis yeniden başlar, kuyruk bozulmaz)
MemoryMax=1G

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload && systemctl enable --now telegram-filter
```

> **Not:** `config.json` repoda takip ediliyor ve bot onu yazabiliyor (`gitops.py`).
> VPS'te `GH_PAT` boş olduğu için push denenmez; yalnızca yerel dosya güncellenir.
> Yine de çakışma olmaması için `git update-index --skip-worktree config.json`
> ve güncelleme script'inde `config.json`'ı koruma (aşağıda Faz 7.2) uygulanır.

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

## 9. Faz 6 — GitHub tarafını sakinleştir (risk azaltma)

| Adım | Ne yapılır | Neden |
|---|---|---|
| 6.1 | `telegram-monitor.yml`, `epey-test.yml`, `akakce-probe.yml` **disable** | Actions kotası/deseni = ban riski |
| 6.2 | `otoXtra-bot/bot.yml` **disable**; Cloudflare Worker **sil** | Aynı sebep; tetikleyici artık cron |
| 6.3 | Cloudflare'deki webhook'u **kaldır** (`deleteWebhook`) | Long-poll ile çakışır |
| 6.4 | `indtkp` deposunda `config.json` push'unu kapat (`.env`'de token yok) | Tek yazma kaynağı GitHub olur |
| 6.5 | Actions **tamamen kapat** (Settings → Actions → Disable) | Ban riski sıfırlanır |
| 6.6 | (Opsiyonel) Repo'ları private yap | Görünürlük azalır |

> ⚠️ **6.5'i en son yap.** Önce VPS'te her şeyin çalıştığını doğrula (Faz 8,
> "paralel çalışma"), sonra Actions'ı kapat.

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

# A) Sırlar + session + config → ŞİFRELİ
tar czf - /etc/indtkp.env /etc/otoxtra.env /etc/rlstg.env \
          /opt/indtkp/config.json /opt/indtkp/*.session 2>/dev/null \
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
git clone https://github.com/cnbrkc/indtkp-asist.git /opt/indtkp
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
cp /opt/indtkp/deploy/telegram-filter.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now telegram-filter
echo "== 6/6 güvenlik =="
ufw allow 22/tcp && ufw --force enable && systemctl enable --now fail2ban
echo "✅ Hazır. Kontrol: systemctl status telegram-filter; tail -f /var/log/indtkp.log"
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

**Hafta 1 — paralel çalışma**
- VPS'te her şey çalışsın, GitHub Actions **hâlâ açık** ama **çakışmasın**:
  - `telegram-monitor.yml` disable (tek Telegram tüketicisi `indtkp` olsun — çift
    gönderim olmasın).
  - `otoXtra` **paylaşım yapmayacak** şekilde duraklat (ör. `max_daily_posts=0`)
    veya yalnızca log modunda çalıştır. İki kaynaktan çift paylaşım riski burada!
- `rlstg`: Telegram webhook'u kaldır (6.3), listener long-poll başlasın.

**Kabul ölçütleri (hepsi ✅ olmadan Faz 6.5 yapılmaz)**

| # | Ölçüt | Komut |
|---|---|---|
| 1 | indtkp 30 dk kesintisiz, mesaj iletimi doğru | `systemctl status telegram-filter` · `journalctl -u telegram-filter -n 50` |
| 2 | rlstg tek video işledi, RAM zirvesi < 3 GB | `systemd-cgtop` veya `/usr/bin/time -v` |
| 3 | OOM yok | `dmesg \| grep -i 'killed process'` → **boş** |
| 4 | swap kullanımı düşük | `free -m` · `vmstat 5` |
| 5 | otoXtra paylaşım yaptı, istatistik doğru | `/var/log/otoxtra.log` |
| 6 | kuyruk → otoXtra köprüsü çalıştı | `ls /opt/shared/queue/done/` |
| 7 | yedek deposunda dosya var | `gh repo view cnbrkc/vps-yedek` |
| 8 | Deneme geri yükleme (ikinci bir test VPS'te) | `kur.sh` → bot ayağa kalktı mı |

**Hafta 2 — GitHub Actions kapat** (Faz 6.5), Cloudflare Worker sil, repoları private yap.

---

## 12. Faz 9 — İşletim (kalıcı düzen)

| İş | Zamanlama |
|---|---|
| Log rotasyonu | `/etc/logrotate.d/bots` — günlük, 14 gün |
| `unattended-upgrades` | güvenlik yamaları otomatik |
| Haftalık kontrol | `dmesg` OOM, `df -h`, `free -m`, yedek deposu boyutu |
| Aylık | `git pull` + `pip install -r requirements.txt` (kontrollü, `deploy/guncelle.sh` ile) |
| Uyarı (öneri) | küçük bir script: bot çöktüyse / disk %90 ise Telegram'dan mesaj |

**Kod güncelleme akışı (senin istediğin "GitHub'da düzelt → çek" düzeni):**

```bash
# /opt/bin/guncelle.sh
#!/bin/bash
set -euo pipefail
for d in indtkp otoxtra rlstg; do
  cd /opt/$d
  # config.json gibi yerel dosyaları koru
  git stash -q --include-untracked || true
  git fetch -q origin && git reset -q --hard origin/main
  /opt/$d/.venv/bin/pip install -q -r requirements.txt
done
systemctl restart telegram-filter rlstg-listener
echo "✅ Güncellendi: $(date)"
```

- Ben GitHub'da PR açarım → sen merge edersin → VPS'te **tek komut**: `/opt/bin/guncelle.sh`
- İstersen Telegram'dan `/guncelle` komutu (Faz 10, opsiyonel)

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
| Sırlar sızar | Hesap ele geçer | `.env` 600, repo private, yedek şifreli, `fail2ban` |
| Yedek parolası kaybı | Yedek açılmaz | Parola sunucu dışında, 2 kopya |
| Telegram 20 MB limiti | Büyük video işlenemez | Faz 10.3 (Telethon) veya videoyu küçült |
| `config.json` çakışması | Ayarlar sıfırlanır | `skip-worktree` + `guncelle.sh`'de stash |
| GitHub Actions tekrar açılır | Ban riski geri gelir | Faz 6.5 kalıcı kapatma + panel kontrolü |

---

## 15. Zaman çizelgesi

| Gün | İş | Süre |
|---|---|---|
| 1 | Faz 0 + VPS satın al + Faz 1 (kurulum) | 1 saat |
| 2 | Faz 2 + 3 (kod, venv, sırlar) | 1 saat |
| 3 | Faz 4 (üç servis) + Faz 5 (kuyruk köprüsü) | 2–3 saat |
| 4 | Faz 7 (yedek + `kur.sh`) + test geri yükleme | 1,5 saat |
| 5–11 | Faz 8 paralel çalışma + ölçütler | günde 10 dk kontrol |
| 12 | Faz 6.5 → Actions kapat | 15 dk |
| 12+ | Faz 9–10 işletim / iyileştirmeler | sürekli |

---

## 16. Yapılacak kod işleri (benim tarafım)

| # | Dosya | Ne | Risk |
|---|---|---|---|
| K1 | `deploy/telegram-filter.service` | VPS yollarına güncelle, `MemoryMax` ekle | Çok düşük |
| K2 | `deploy/rlstg-listener.service` | Yeni (rlstg deposunda) | Düşük |
| K3 | `rlstg/telegram/telegram_listener.py` | Yeni long-poll listener (~120 satır) | Orta |
| K4 | `rlstg` worker CLI | `--input/--out-dir` kabul eden sarmalayıcı | Düşük |
| K5 | `otoxtra/core/orchestrator.py` | `_consume_file_queue_payload()` ekle | Düşük (geri alınabilir) |
| K6 | `deploy/queue-schema.md` | JSON sözleşmesi (tek kaynak) | Yok |
| K7 | `deploy/yedekle.sh`, `deploy/kur.sh`, `deploy/guncelle.sh` | Yedek/geçiş/güncelleme | Düşük |
| K8 | `docs/vds-tasima-plani.md` | **Bu belge** | Yok |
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

## 18. İlk üç adım (bugün yapılabilir)

1. **VPS seç ve al** — 8 GB / 4 vCPU, Ubuntu 24.04, TR lokasyon önerilir.
2. **`vps-yedek` private deposunu** ayrı bir GitHub hesabında aç + yedek parolasını üret ve sakla.
3. **Bana "K1 + K5 + K7 + K6"yı hazırla** de → deploy dosyalarını ve kuyruk köprüsünü
   PR olarak hazırlayayım (hiçbiri çalışan kodu bozmuyor, hepsi geri alınabilir).
   **K3 (listener)** için karar: Bot API (basit, 20 MB limit) mi, Telethon (2 GB) mi?

---

*Bu plan konuşmalarımızdaki tüm kararları içerir: zram/Viva değerlendirmesi, Hopper
uygunluğu, VDS/datacenter-IP teşhisi, `otoXtra` RAM levers (20→3 aday), video kuyruğu,
`rlstg` ↔ `otoXtra` köprüsü, yedekleme + 2 komutla geçiş, GitHub Actions'ı kapatma,
ve ölçülmüş RAM profilleri (indtkp ~54 MB ölçüldü; otoXtra ~600 MB kod analizi).*
