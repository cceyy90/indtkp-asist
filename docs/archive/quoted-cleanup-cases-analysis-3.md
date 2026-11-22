# Kasım 2026 (3. parti) — 11 alıntı temizliği vakası + ürün linki kapısı

Kullanıcı 11 gerçek ileti iletti. Ortak belirti iki taneydi: (a) üst satırdaki
ürün adı ile alıntıdaki ad satırı **aynıyken** o satır gövdede kalıyordu
(mükerrer ad), (b) bazı vakalarda fiyat `❓` olarak çıkıyordu.

Aşağıda her vakanın **kök nedeni** ve uygulanan **dar** düzeltme var. Güncel
davranış için `docs/tespit-ve-mesaj-kurma.md` ve `docs/iletim-ve-linkler.md`
okunmalı; bu dosya kayıttır.

Testler: `tests/test_reported_november_2026_batch3.py`.

---

## Ortak kök neden 1 — "başlık kaynağı" katı süzgeci fazla katıydı

`title_source_lines` → `_title_quote_targets` yalnız `_line_is_quote_source`
(→ `_line_is_strict_product`) süzgecinden geçen satırları hedef sayıyordu.
Eski kural ad satırını **birebir** üst satırdaki adla eşleştiriyordu. Kaynak
şablonu adı iki farklı biçimde yazınca satır hiç bulunamıyordu:

| vaka | üst satır | alıntıdaki satır | fark |
|---|---|---|---|
| Altınmarka S9 | `… S 20-22 …` | `… S9 %20-22 …` | `%` ve bitişik `S9` |
| Altınmarka natürel | `Natürel -12` | `Natürel %10-12` | `%` |
| Koroplast streç | `… Sebze…` (tavan) | `… Sebze Saklama … Streci%100 …` | kırpma + `%` |
| Koroplast/Cook çöp | `… (1 x 40` | `… (1 x 40 Adet)` | kırpma |

**Düzeltme** (üç parça, hepsi dar):

1. `_title_quote_targets` artık **kanal imzası** satırlarını (`indirimalarmi
   Sıcak Fırsatlar`, `Fırsatlar (Sadece Paylaşım)`) hedef saymıyor — bu satırlar
   ad sözlerini içerdiği için yanlış eşleşme üretiyordu. Hiç hedef kalmazsa
   `_line_word_matches_title(prefix_only=False)` ile son bir kelime bazlı
   şans denenir.
2. `_line_is_strict_product(raw, title, *, tolerant=False)`: hoşgörülü kipte
   tüm sözcükler tek tek `_line_word_matches_title` ile karşılaştırılır.
   **Fiyat/yüzde** süzgeci (`_PERCENT_RE`) yalnız KATI kipte kalır: ad
   satırında `%20-22` geçebilir, `%50 indirim` geçemez.
3. `_title_looks_truncated` → `_title_looks_unstable`: yeni imzalar “ad
   `limit`in 8 karakter altına kadar uzuyor” (tavan kırpması) ve kapanmamış
   parantez. Kesik/oynak görünmeyen kısa adlar (`Ürün X`, `iPhone 15`) bu
   kademeye **girmez**.

Not: bu segmentte yüzde+model kodu imzası **kaldırıldı**. Ad artık birinci
kademede birebir bulunduğu için ölü koddı; corpus'ta 0 fark verdi.

## Ortak kök neden 2 — CTA sözcük dağarcığı eksikti

`🛒 FIRSATI YAKALA`, `🛒 Hepsiburada Link !` gibi satırlar alıntıda kalıyordu.
`quotes.py` tarafında:

* CTA sözcüklerine `yakala/yakalayın/yakalayin` eklendi,
* mağaza sözcüklerine `mağazası/magazasi` eklendi,
* `_browse_cta_line` artık mağaza sözcüğü + `link/linki/linke` kalıbını da CTA
  sayıyor (`🛒 Hepsiburada Link !`).

**Çıkarılan tuzak:** çıplak `fırsat` sözcüğü CTA listesine konmuştu; bu, bölüm
başlığı `🔥 FIRSAT 🔥` satırını CTA sanıp gövdeden siliyordu. Kaldırıldı.
Aynı şekilde `🛒 FIRSATI YAKALA` gövdeden çıkarken **içinde fiyat taşıyan**
satırlar hiçbir zaman silinmez (`strip_quoted_detected_lines`: fiyat
satırları koşulsuz korunur).

## Vaka 4 (tek başına) — Rampage: `✅ Siyah Renk seçeneği var` başlık oluyordu

`_score_line` çentikli (`✅`) satırlara +4 "ürün" bonusu veriyor:
`✅ Kapüşonlu Uzun Kollu …`. Bu bonus, **varyant notu** satırını
(`✅ Siyah Renk seçeneği var`) gerçek ürün adının önüne geçiriyordu.

**Düzeltme:** `_VARIANT_NOTE_RE` + `_is_variant_note` eklendi; eşleşen satır
`is_generic_title` içinde reddedilir ve çentik bonusu verilmez. Kural
`renk|beden|boyut|model|varyant|seçenek` + `seçeneği|mevcut|var|seçin|için`
birlikteliğini ister: `Kapüşonlu Uzun Kollu Sweatshirt`, `iPhone 15 128 GB
Siyah` ve `Renkli Kalem Seti 24 Adet` etkilenmez.

## Fiyat düzeltmeleri

* `Altınmarka` (294/228): `🎯 344 TL / TADINDA100 koduyla 2 adet alımda tanesi
  294 TL` satırında iki güçlü aday vardı → `ambiguous`. `_extract_select_best`
  artık belirsizlik durumunda **havuzdaki değerle eşleşen tek bir güçlü
  `multi_unit`/`unit` adayı** varsa onu benimser ve belirsizliği kaldırır
  (birden fazla güçlü birim adayı farklı değerlere işaret ediyorsa dokunmaz).
* `Razer` (4160): `♻️ İkinci El - Yeni Gibi : 4160 TL` → `condition_price`,
  liste fiyatı 4379'a üstün gelir. (Mevcut kural, doğrulandı.)

## Yeni istek — ürün linki olmayan ileti iletilmesin

Kullanıcı kuralı: "ürün linki bulunamayan mesaj hiç iletilmesin". Gerçek
kaynakta kayıp pratikte yoktu; yalnız içeriği **kanal imzasından** ibaret
iletiler (`ia ❓ / /ia / indirimalarmi Sıcak Fırsatlar`) boş bir bildirim
üretiyordu.

`listener.process_source_event` başında üçü birden sağlanırsa ileti elenir:

1. ürün sayfası bağlantısı **yok** (`composer.has_product_link`,
   `is_product_link` ölçütü — arama servisi/sohbet/görsel dosyası sayılmaz),
2. güvenli fiyat **yok** (`extract_price(...).confidence` `high`/`medium`
   değil),
3. başlık **yalnızca kanal imzası** (`_only_channel_signature`).

Medya varsa (afiş de bir fırsat olabilir), başlık hiç yoksa (salt medya) ya da
fiyat varsa ileti eskisi gibi iletilir. İmleç `pollcursor._cursor_mark_success`
ile ilerletilir; mesaj sonsuza dek yeniden denenmez.

## Golden referans

Corpus 563 kayıt: yalnız 4 kayıt değişti — hepsi bu belgedeki düzeltmelerin
doğrudan sonucu:

| # | kaynak | değişim |
|---|---|---|
| 26 | `test_bot.py:1718` | `Ürün linki: https://…` satırı (klavye linki varken) çıktı |
| 394 | `test_price_engine_regressions.py:106` | mükerrer `%0 Yağlı Yoğurt` ad satırı çıktı |
| 435 | `test_price_filter.py:72` | `🛒 FIRSATI YAKALA` CTA satırı çıktı |
| 553 | `test_user_november_cases.py:9` | mükerrer `✅ Fropie …` ad satırı çıktı |

Onay kodu `a67ada2bfe15`; yeni `expected.json` sha256
`7ad7c22fc9336cf56b1f8a001623be976ad7125ecabefa38d2609a568812ebad`.
