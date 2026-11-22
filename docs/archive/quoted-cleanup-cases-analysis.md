# Alıntı temizliği: 4 kullanıcı bildirimi, kök neden ve düzeltmeler (2026-11)

Kullanıcı 4 örnek bildirdi; **her birinin kök nedeni farklı**. Aşağıda ölçülen
kök neden ve uygulanan dar düzeltme var. Bütün değişiklik `quotes.py`,
`price_filter.py` ve `composer.py` içinde; çalışan fiyat/ad tespiti **hiç
değişmedi** (altın referans: yalnız `prod`/`botdown` katmanlarında 23 kayıtta
**satır silme** farkı, üst satır/fiyat/ek bölümü/tüm başlıklar birebir aynı).

Kural: yalnız **emin olunan** satır silinir; şüpheli satır aynen kalır.

---

## 1. Tapo C200 — ad doğru tespit edildi ama alıntıda kaldı

**Belirti.** Üst satır `₺899 — Tapo C200, 1080P Full HD, … Bebek Ağlaması…`;
alıntıda hem kırpılmış `₺899 — …` satırı hem de `⚡` ile başlayan TAM ad satırı
duruyordu.

**Kök neden (ölçüldü).** İki ayrı engel:

1. `quotes` yalnız `price_filter.title_source_line(text)` (eski imza) çağırıyordu;
   bu fonksiyon "en yüksek puanlı **tek** katı ürün satırı" kuralıyla çalışır.
   Tapo metninde 7.0 puanlı `₺899 — …` satırı (fiyat/preamble) ve 5.0 puanlı
   `⚡ …` satırı birlikte durduğu için kural `None` dönüyordu → hiçbir satır
   silinmiyordu.
2. Üst satır, ada **sığdırma** yüzünden kırpılıyor (`…Ağlaması…`), alıntıdaki ad
   ise 192 karakterlik TAM addır. Eski kural birebir eşitlik aradığı için
   kırpılmış başlıkla tam satır eşleşemiyordu. Satır ayrıca `⚡` emojisiyle
   başlıyordu.

**Düzeltme.** `title_source_line(text, hints, limit, title=…, source_name=…)`
yeni bir çalışma biçimi kazandı: hedef, **üst satıra yazılan adı taşıyan TEK
satırdır** (`_line_is_quote_title`):

* tam eşleşme (katı ürün satırı),
* baştaki emoji düşünce eşleşme (`_strip_quote_prefix`),
* üst satır için kırpılmış ad → alıntıdaki tam satır (`_quote_title_fragment`):
  satırın kelimeleri üst satırdaki adın kelimelerinin **öneki** olmalı ve satırda
  kırpma izi (`…`) bulunmalı; **tek yönlü** olduğu için başka bir ürünün uzun adı
  eşleşmez.

Rakip BAŞKA bir ürün adı satırı varsa, satır ` | `/` — ` ile parçalanıyorsa ya da
komşu satırlarla genişliyorsa hedef yine **belirsiz** sayılır (`None`) ve hiçbir
şey silinmez. Ayrıca `extract_title` eşit puanlı satırlarda artık ürün adına
benzeyen uzunluğu (12…`limit`) tercih eder (`_title_pick_best(target=limit)`,
`_title_length_rank`); bu yalnız **seçim** sırasını değiştirir, puanı değiştirmez.

**Sonuç.** Alıntıdaki `⚡ <tam ad>` satırı silinir; fiyat/preamble taşıyan
kırpılmış `₺899 — …` satırı **kalır** (adın tek taşıyıcısı olabilir, fiyat
taşır).

---

## 2. "Ürün linkini de alıntıdan silebiliriz"

**Belirti.** `👉 Ürün Linki 👈` (ve `FIRSATA GİT` gibi) satırı alıntıda duruyor.

**Kök neden.** Eski kural link taşıyan satırı **hiç** silmiyordu (`_line_has_link`
→ "linkli satır silinmez"). Oysa bu satır ürün adı değil, kanalın sabit
yönlendirme/placeholder satırıdır ve ürün adresi bildirimin kendi
`👉 Ürün Linki 👈` ekinde (ya da bot klavyesinde) zaten taşınır.

**Düzeltme.** `_QUOTE_CTA_WORDS` + `_cta_line`: satır **yalnız** CTA sözlerinden
(ürün/linki → git, firsata, butona, tıkla, aşağıdaki, kaçırma …) oluşmalı; en çok
6 kelime. Böylece `Tapo C200 Ürün Kılıfı` gibi adlar CTA sayılmaz. Silme öncesi
**tek taşıyıcı güvencesi**: satırdaki her adres ekin ürün satırında ya da
(klavyeli bot bildiriminde) klavyede taşınıyor olmalı (`_link_is_carried`,
`_url_page` ile izleme parametreleri atlanır). Taşınmıyorsa satır **korunur**
(hesap kopyası + `link_appendix: off` vakası testli). Ürün adı satırında (linkli
başlık) kural değişmez: satır asla silinmez.

---

## 3. Selpak Extra Kağıt Havlu — ad tam tespit edildi, alıntıda kaldı

**Belirti.** Üst satır `₺117 — Selpak Extra Kağıt Havlu Yağ Emici 8'li`; alıntıda
`📦 Selpak Extra Kağıt Havlu Yağ Emici 8'li` satırı duruyordu.

**Kök neden (ölçüldü).** `📦` emojisi yüzünden satır katı ürün sayılmıyordu;
ayrıca metnin sonundaki kanal imzası
(`Amazon Platinum - Amazon İndirimleri - Depo Fırsatları`) 2.5 puanla "ikinci
ürün adı" gibi görünüyor ve hedefi belirsizleştiriyordu. `source_name` verilmediği
için de kanal satırı rakip sayılıyordu.

**Düzeltme.** `_line_is_strict_product` baştaki emoji düşürülünce de denenir;
template/metadata satırları (`onaylı satıcı`, `sağlandı`, `içerebilir`, `tanıtım`,
`#reklam`, `işbirliği`) katı ürün adı **değildir** (`_QUOTE_META_LINE_RE`).
`source_name` `composer → quotes` zincirinde artık geçiriliyor: kanalın kendi
imzası hedef/rakip **değildir** (kural: `Amazon Platinum` satırı `Selpak` adını
taşımıyor). Alıntıdan yalnız `📦 Selpak …` satırı, `👉 Ürün Linki 👈`, `#tanıtım`
ve `sağlandı … içerebilir` satırı çıkar; kanal imzası, fiyat ve `%41.10/Google`
satırları **kalır**.

---

## 4. Genel kural: "tanıtım" ürün adında değilse alıntıdan çıksın; alıntı boşalırsa kalksın

**Düzeltme.** `_meta_line` (`tanıtım|tanitim|reklam|işbirliği|sağlandı|
içerebilir|sponsorlu`, ayrıca `#tanıtım …` etiketi) satırı **ürün adının
kelimeleriyle kesişmiyorsa** silinir; kesişiyorsa (`Tanıtım Standı Ahşap Kaide`)
ürün satırıdır, dokunulmaz. Gerçek URL/gizli link taşıyan tanıtım satırı da
korunur (`#tanıtım` düz etiketi adres sayılmaz).

Boşalan alıntı: `strip_quoted_detected_lines` artık `""` döndürebilir; çağıran
(`_compose_build_entities`) gövde boşken blok alıntı kurmaz. Bu **yalnız tanıtım/
CTA/bezeme satırı çıkarıldığında** geçerlidir (`_promo_line_removed`); yalnız ürün
adı satırı çıkıp alıntı boşalıyorsa (tek satırlık alıntı, ör. Dyson) eski güvence
korunur ve hiçbir satır silinmez.

---

## Bilinçli olarak YAPILMAYANLAR

* **Fiyat satırını silmek.** `💰`, `🏷️` satırları korunur (mevcut testler ve
  doküman "alıntıda fiyat kalır" der). İlk denemede silinmişti; `test_price_context`
  ve belgelenmiş davranış bozulduğu için geri alındı.
* **Kanal imzası satırını silmek.** `Amazon Platinum - …` satırı kaynak adıyla aynı
  bilgiyi taşır ama ürün adı/CTA/tanıtım değildir; kullanıcı istemedi, silinmiyor.
* **"🔥 FIRSAT 🔥" gibi başlık etiketlerini silmek.** İstenen kapsam dışı; ilk
  denemede eklendi, gereksiz kapsam genişlemesi olduğu için geri alındı.
* **Cümle/emir kipi sezgisi** (`… birleşmeye devam etmeli`) eklemek: gerek kalmadı;
  "tek satırlık alıntı boşaltılmaz" güvencesi bu vakayı zaten korur.
* **Google'ı toptan ürün-dışı saymak.** `TCL … Google TV` gibi **doğru** adları
  eliyordu; kural genel ad-dışı sözcüklerle sınırlandı.

## Doğrulama

* `python -m unittest discover -s tests` → **1323 test OK**
  (20'si yeni: `tests/test_quoted_cleanup_november_2026.py`).
* Altın referans: `--review` ile fark kümesi incelendi; `--regenerate` ile
  onaylandı. 563 kayıtta **23** kayıt değişti, hepsi yalnız **satır silme**
  (CTA/tanıtım/başlık satırı); `price`, `classic`, `preload` katmanları ve tüm
  üst satırlar/ekler **birebir aynı**.
* `tests/link_reach_audit.py --base 881a13a` (54.000 ileti, 3 mod × bot/hesap ×
  metin/fotoğraf): **yeni kayıp 0, kayıplı ileti 0, botta kayıp buton 0, adres
  kaybı 0**.
* Ajan aracında bulunan iki eksik düzeltildi: `link_reach_audit` modül aramasında
  `confutil` ve `botentities` yoktu (`link_kinds_for`, `bot_api_entities`).
