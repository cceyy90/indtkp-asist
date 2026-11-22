# Bildirilen 7 örnek (4. parti): kök neden analizi ve düzeltmeler (2026-11)

Kullanıcı 7 gerçek gönderi iletti (6'sı `///` ile ayrılmış; DJI ve Koorui
arasındaki `VE` yalnızca **ayırıcıdır**, çift birleştirilmemiştir). Belirtiler
benzer görünse de **kök nedenler farklıdır**; her biri ayrı ve dar bir kalıpla
düzeltildi. Değişiklikler `price_filter.py` ve `quotes.py` içinde;
`dedupmatch.py` **hiç değiştirilmedi**.

> Kural: doğru tespitleri bozmadan ilerlemek. Bu yüzden her düzeltme **dar bir
> kalıba** bağlandı; blanket kural denemeleri geri alındı (§7).

---

## 1. Koorui — adın kaynağı FİYAT ÖNEKLİ satır

**Belirti.** Ad/link doğru; ama alıntıdaki mükerrer ad satırı
(`⚡ 2.997 TL - Koorui …`) gövdede kalıyor.

**Kök neden.** İki aday da (`₺2.997 — Koorui …` üst satırı ve `⚡ 2.997 TL -
Koorui …` alıntı satırı) **fiyat taşıyor**. Fiyatı atan ortak bir normalizasyon
olmadığı için ikisi de "adın kendisi" sayılmıyordu; `free` (fiyatsız) havuz
boş kalıyor, `_title_pick_sources` hiçbir şey seçemiyordu (`srcs: []`).

**Düzeltme.** `_strip_price_prefix` zaten vardı (yalnız `_line_is_quote_title`
içinde kullanılıyordu). Artık:

* `_title_quote_targets` ayrıca `_is_price_prefixed_source` denetler,
* `_title_pick_sources` toleranslı eşleşmeyi fiyat öneki atılmış satırda da dener,
* adaylar `>1` ise **üst satır OLMAYAN** satır (mükerrer) seçilir — üst satır
  zaten görünürdedir ve alıntıdan silinmez.

**Fiyat korunması (quotes.py).** Fiyat satırı koşulsuz korunuyordu; Koorui'de
mükerrer ad satırı fiyat taşıdığı için korunuyordu. Yeni `_price_is_carried`:
satır **ad kaynağıysa** (reason `title`) ve taşıdığı tutar **başka bir ad
satırında zaten yazılıysa** silinebilir. Farklı tutar taşıyan satır
(`💰 11.499 TL`) her zaman korunur → fiyat kaybı yok.

## 2. Jacobs — üst satır tavanda kesik, `line_title` de kesik

**Belirti.** Üst satır `… Kapsül Kahve 18` (kesik); alıntıdaki tam ad
`… Kapsül Kahve 18 Adet`. Mükerrer ad satırı kalkmıyor.

**Kök neden.** `_title_collect_entries` satırın kendi `line_title`'ını da
kırpıyor (`… 18`). `_line_is_quote_title` bu **kırpılmış** başlıkla katı
`_line_is_strict_product` çağırıyor; ham satır `Adet` sözünü taşıdığı için
tüketilemiyor ve satır kaynak sayılmıyordu.

**Düzeltme.** Satır, `line_title`'dan **daha uzunsa** ve **tam adı** taşıyorsa
kaynaktır. Üst satırla aynı kısa satır buraya girmez (bkz. §7).

## 3. USPA — kupon BAŞLIĞI ürün adı değil, kupon KOŞULU tekrar anahtarı

**Belirti.** Üst satır `₺519 — indirimi USPA500 koduyla` (anlamsız); gerçek ad
alıntıdaki uzun satır.

**Kök neden.** Bu satırı elemek için eklenen `_is_coupon_code_line` "kod…"
ile **başlayan** satırları da eliyordu. `KOD200 koduyla 3 adet alımda 250 TL`
bir koşul satırıdır ve farklı gönderilerde tekrar anahtarı olarak işe yarar;
elenince birleştirme bozuldu.

**Düzeltme.** Lead yalnız `indirim… / kupon… / kampanya…` (isteğe bağlı
`sepet…`) ile başlar. `kod…` tek başına yetmez.

> Kural: `indirim\w*\s*` boşluğu yutuyordu → `\s+`; literal `➕` `norm`
> sonrası tutmaz → `[\u2795+]`; `sepette?` ≠ `sepet`.

## 4. ASUS — uzun ad satırı, `|` sonrası farklı sözler

**Belirti.** "Alıntıdaki adı neden kaldıramadık?"

**Kök neden.** Kaynak satırı başlıktan **uzun** ve başlık tavanda kesilmemiş
(`… ITX Anakart` vs `… ITX Anakart | Intel H810 … Lisansı!`). Tam kelime öneki
karşılaştırması `|` sonrası sözler yüzünden tutmuyordu; `_segments_are_product_text`
kapısı da yalnız ilk parçayı doğruluyordu.

**Düzeltme.** Eşleşme **toleranslı önek** ile: satırın ilk sözleri adı
tüketmeli ve satırın tamamı temiz ürün metni olmalı (fiyat/URL/CTA/imza yok).
Ayrıca üst satırla aynı kısa satırlar kaynak sayılmaz (§7).

## 5. Thrustmaster / Philips / DJI — kanal imzası başlık olmamalı

**Kök neden.** Üst satır `₺6.171 — YAKALA` (CTA) ya da imza satırı seçiliyordu.
`_title_quote_targets`'ta **puan kapısı (≥1.0)** uzun adı eksi puanla
(`-2.50`) eliyordu; satır "üst satırdaki adın kaynağı mı" sorusu için puan
eşiği anlamsızdır.

**Düzeltme.** Kapı kaldırıldı; yerine yapısal koşul: satır üst satıra yazılan
adı **taşımalı** ve **kanal imzası olmamalı** (`_CHANNEL_SIGNATURE_WORDS`).
Bare `fırsat` CTA listesine **eklenmedi** (`🔥 FIRSAT 🔥` korunur); CTA sözleri
`yakala, hemen, koş, tıkla, kaçırma…` olarak `DEAL_WORDS`'e eklendi.

## 6. Birleşme hatası — kök neden BAŞLIK, `dedupmatch.py` değil

Ölçüm (`/tmp/probe/merge_wrong.py`): Thrustmaster + farklı ürün (Logitech) aynı
şablonla gelince başlık `YAKALA`ya çöküyor; `dedup_offer_key` ikisi için de
`yakala` oluyor ve **2 ürün tek bildirime** birleşiyordu.

**Düzeltme.** Başlık düzeldiği için anahtarlar ayrı:

```
DELIVERED: 2 | deduped: 0
KEY: … hotas … thrustmaster … | count: 1
KEY: flight g logitech pc pro simulatoru system ucus yoke | count: 1
```

Ayrıca 7 gönderinin tamamı uçtan uca **7 ayrı bildirim** olarak teslim edilir
(testte kilitli). DJI + Koorui hiçbir zaman birleşmiyordu (ölçüldü: DELIVERED 2,
deduped 0); `VE` yalnız ayırıcıdır.

## 7. Denenip GERİ ALINAN kurallar (denial listesi)

| Deneme | Neden geri alındı |
|---|---|
| `all(len(word) <= 2)` → generic | `LG TV`, `TV`, `PC` gibi kısa **marka** adları başlıktan düşüyor, tekrar anahtarı kayboluyor (birleştirme bozulur). |
| `all(len(word) <= 1)` | `ia ❓` / `/ia` artık başlık oluyor (teaser geri gelir). |
| Satır, `product_title`'dan uzunsa kaynak | `🔥 başlık` gibi CTA satırları ürün adı sanıldı (altın referansta 2 kayıt bozuldu). **`line_title`** ile karşılaştırmak gerekir. |
| Fiyat satırlarını tümden silmek | `💰 12.999 TL` tek taşıyıcı olabilir; `quotes.py` sözleşmesi korunur. |
| `dedupmatch.py` değişikliği | Gerek yok: hata başlık tarafında. |
| `\bsıfır\b` / `\btakip\b` blanket yasağı | `Sıfır Yanık Garantisi`, `Hareket Tespit ve Takibi` gibi meşru adları eler. |

---

## 8. Doğrulama

* **Tam süit:** 1389 test, **0 hata** (golden dahil).
* **Korpus A/B** (`/tmp/ab`, 563 kayıt, `ca7234e` tabanı):
  * başlık farkı **4**, fiyat farkı **0**, gövde farkı **5**;
  * 3 başlık farkı iyileşme (`Akakçe Takip Bildirimi` → gerçek ürün adı);
  * 1 başlık farkı koşul satırının elenmesi (`kodunu kullanın` → boş);
  * 5 gövde farkının tamamı **mükerrer ad satırının silinmesi** (istenen davranış).
* **Golden:** `expected.json` yeniden üretildi (onay kodu sonrası); değişen
  kayıtlar yukarıdaki 4 başlık + 5 gövde farkıyla birebir örtüşür.
* **7 vaka:** başlık 7/7 doğru, fiyat 7/7 doğru, kaynak satır 7/7 doğru
  (`srcs` hep `[4]` — Jacobs `[4]`, Koorui `[4]`).

---

## 9. Merge öncesi hedefli inceleme (iki risk)

İncelemede iki potansiyel risk bildirildi; ikisi de **yeniden üretildi** ve dar
bir düzeltmeyle kapatıldı.

### 9.1 `_VARIANT_NOTE_RE` gerçek ürün adlarını eliyordu

`renk … seçenek` alternatifi satırın **herhangi bir yerinde** eşleşiyordu:

| Satır | Önce | Sonra |
|---|---|---|
| `Kulaklık Siyah Renk Seçenekleri` | generic ✗ | ürün ✓ |
| `Bluetooth Kulaklık Renk Seçenekli` | generic ✗ | ürün ✓ |
| `RGB Renk Seçenekli Mekanik Klavye` | generic ✗ | ürün ✓ |
| `Şarj Kablosu Var` | generic ✗ | ürün ✓ |
| `Kargo Ücretsiz Var` | generic ✗ | ürün ✓ |
| `Araç İçin Telefon Tutucu Var` | generic ✗ | ürün ✓ |
| `Siyah Renk seçeneği var` | generic ✓ | generic ✓ |
| `Renk seçenekleri mevcut` | generic ✓ | generic ✓ |
| `2 renk seçeneği mevcut` | generic ✓ | generic ✓ |
| `Diğer renkler için bakınız` | generic ✓ | generic ✓ |
| `Yedek Var` / `Stokta Var` | generic ✓ | generic ✓ |

**Düzeltme.** Alternatif yalnız satır RENK ile **başlıyorsa** devreye girer
(isteğe bağlı `sayı / tüm / farklı / birçok / çeşitli` niceleyicisiyle);
`var$` alternatifi en fazla **iki sözlü** satırı kapsar.

### 9.2 `_price_is_carried` tek ortak sözle silme yetkisi veriyordu

Eski `_shares_title_words` yalnız **tek ortak söz** arıyordu; aynı tutarı
taşıyan **farklı ürün** satırı "mükerrer" sanılıp alıntıdan çıkarılabiliyordu.
Yeniden üretim: `Xiaomi Buds` başlığı + alıntıda `Xiaomi Watch 5 599 TL` →
`_price_is_carried` **True** dönüyordu (yalnız `xiaomi` ortak).

**Düzeltme.** Silme yetkisi yalnız iki durumda:

1. satırın **ürün sözlerinin tamamı** diğer satırda geçiyor (birebir kimlik),
2. `title_words` diğer satırın kimliğini **tam kapsıyor**.

Fiyat/tutar sözleri (`tl`, `fiyat`, `adet`, tutar aralıkları) kimlik
karşılaştırmasından çıkarılır (`_product_words`). Kullanılmayan
`_shares_title_words` kaldırıldı.

**Doğrulama.** Gerçek Koorui mükerreri hâlâ True; `Xiaomi Buds`/`Xiaomi Watch`,
`Philips Ütü`/`Philips Lamba` (aynı tutar) False; tek taşıyıcı fiyat satırı
(`💰 11.499 TL`) silinmiyor.

### 9.3 Sonuçlar

* tam süit: **1395 test, 0 hata** (1389 + 6 yeni koruma testi),
* golden: **birebir aynı** (sha256 `041262944a0372f3`) — `expected.json`
  güncellenmedi, gereksiz golden değişikliği yok,
* korpus A/B: **fiyat farkı 0**; bu turda başlık/gövde farkı **0**
  (düzeltmeler mevcut doğru davranışı hiç değiştirmedi),
* `git diff --check` temiz.

### 9.4 Sınır testleri: tek kelimelik adlar + aynı marka/farklı ürün

`_price_is_carried`'in iki sınır alanı yeniden üretildi; **ikisi de açıktı**.

**A) Tek kelimelik ürün adı.** Kimlik tek söz olduğunda alt-küme testi her
şeyi kapsıyor görünüyordu:

| Üst satır | Alıntıdaki satır | Önce | Sonra |
|---|---|---|---|
| `Kettle` | `Kettle 450 TL` (mükerrer) | True ✓ | True ✓ |
| `Kettle` | `Kettle Pro Max 450 TL` | **True ✗** | False ✓ |
| `Kettle` | `Bosch Kettle 450 TL` | **True ✗** | False ✓ |
| `TV` | `TV Box 6.999 TL` | **True ✗** | False ✓ |

**B) Aynı marka / ortak söz, farklı ürün.** Model eki kimliğe katılmıyordu:

| Üst satır | Alıntıdaki satır | Önce | Sonra |
|---|---|---|---|
| `Xiaomi Buds` | `Xiaomi Buds 5 Pro` | **True ✗** | False ✓ |
| `Xiaomi Buds` | `Xiaomi Buds 5` | **True ✗** | False ✓ |
| `iPhone 15` | `iPhone 16` | **True ✗** | False ✓ |
| `Philips Ütü` | `Philips Lamba` | False ✓ | False ✓ |

**Kök neden 1 — alt küme.** `line_words <= other_words` "satırın sözleri
diğerinde geçiyor" demek; tek sözlü kimlikte bu neredeyse her zaman doğru.
**Düzeltme:** `_identity_is_duplicate`; ek olarak **diğer satır model/marka
eklememeli** (`not other - source`). Ölçüm: gerçek mükerrerlerde fazla söz
**0**, farklı üründe **≥1**.

**Kök neden 2 — çıplak sayı.** `_PRICE_SPAN_RE` para birimini **isteğe bağlı**
sayıyordu; `Xiaomi Buds 5 599 TL` satırında `5` model numarası tutar sanılıp
siliniyor, `Buds` ↔ `Buds 5` yanlışlıkla eşleşiyordu.
**Düzeltme:** para birimi artık **zorunlu** (`₺2.997` ya da `2.997 TL`); çıplak
sayı model numarasıdır ve kimliğe katılır (`iPhone 15`, `Buds 4`, `128 GB`).

**Doğrulama.** 14/14 sınır vakası doğru; gerçek Koorui/Jacobs/iPhone mükerrerleri
korunuyor; composer yolunda farklı ürün satırları **silinmiyor** (yalnız CTA);
7 gerçek vakada kaynak satır `[4]` değişmedi.

| Kontrol | Sonuç |
|---|---|
| Tam süit | **1400 test, 0 hata** (1395 + 5 yeni sınır testi) |
| Golden | **birebir aynı** (`041262944a0372f3`) |
| A/B fiyat farkı | **0** |
| A/B bu turun etkisi | başlık 0 / fiyat 0 / gövde 0 |
| `git diff --check` | temiz |
