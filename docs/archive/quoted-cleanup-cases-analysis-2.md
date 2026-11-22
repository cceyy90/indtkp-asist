# Kasım 2026 (2. parti) — üç bildirimin kök neden analizi

Kullanıcı üç gerçek iletiyi iletti: iki alıntı temizliği hatası + bir fiyat tespiti
hatası. Aşağıda her vakanın **kök nedeni**, neden eski kuralın görmediği ve
uygulanan **dar** düzeltme var. Güncel davranış için `docs/tespit-ve-mesaj-kurma.md`
ve `docs/iletim-ve-linkler.md` okunmalı; bu dosya kayıttır.

Testler: `tests/test_reported_november_2026_batch2.py`.

---

## 1) TeresonGümüş deodorant — `❓` (fiyat apaçıkken)

```
TeresonGümüş İyon Korumalı Krem Deodorant (40 ml)

💰 Fiyat: 118.19 TL

🎁 3 Al 2 Öde İle: 78.79 TL
```

### Kök neden (üç katman)

1. **Kampanya kalıbı iki noktayı görmedi.** `_relate_handle_campaign_and_unit`
   içindeki eski kalıp `\d+\s+al\s+\d+\s+öde(?:\s+ile)?(?:\s+toplam)?\s*$`
   idi. Satırın tutar öncesi bağlamı (norm) tam olarak
   `🎁 3 al 2 öde ile:` — yani `öde ile` sonrasında iki nokta var. Kalıp
   `\s*$` istediği için eşleşmiyordu. Sonuç: 78.79 **`price`/`normal`/`strong`
   olarak** sınıflandı, oysa kampanya tutarıdır.
2. **İki güçlü tutar → belirsizlik.** `_extract_build_pools` iki farklı
   `strong` normal tutarı aynı havuza koydu; `len(values) > 1` → `ambiguous`
   → güven `low` → üst satırda `❓`.
3. **Havuz seçimi ucuz tutara kayıyordu.** `_extract_select_best`, ayrı satırdaki
   `multi_unit` tutarı toplamdan düşükse onu seçiyordu. Bu, aynı satırdaki
   `toplam → birim` dökümü için doğrudur (`Fiyat: 189 TL / 2 al 1 öde ile 94 TL`
   → 94), ama **ayrı satırdaki** tutar başka bir ürüne/kampanya duyurusuna da
   ait olabilir.

### Düzeltme

* `_BUY_PAY_BEFORE_RE` / `_BUY_PAY_TOTAL_RE`: "N al M öde" ifadesinden sonra
  **ayraç** (iki nokta, tire, emoji) da kabul edilir. Aynı söz öbeği cümle
  içinde geçiyorsa (ör. "3 al 2 öde fırsatı") tutar etkilenmez, çünkü
  sınıflandırma yalnız satır sonuna yakın konuma bakmaz — tutarın önüne bakar
  ve kalıp "tutarın hemen öncesi" demektir.
* `_extract_select_best`: ayrı satırdaki `multi_unit` tutarı toplamı yalnız
  **açık birim işareti** varsa (`tanesi`, `adedi`, `1 adet`) gölgeler. Etiketsiz
  `🎁 3 Al 2 Öde İle: 78.79 TL` satırı `💰 Fiyat:` satırını yenemez.

### Korunan davranışlar
`Fiyat : 189 TL / 2 al 1 öde ile 94 TL` → 94 (aynı satır, birim),
`189 TL / 2 al 1 öde ile toplam 94 TL` → 189 (açık `toplam`),
`519 TL` + `(2 Adet Alımda) 1 adet 369 TL` → 369 (açık `adet`),
Pella/Everest/Lenovo dökümleri değişmedi.

---

## 2) DeFacto şort — ad ve link aynı satırda

```
DeFacto Standart Fıt Nefes Alan Çabuk Kuruyan Kumaş Esnek Belli Cepli Şort H4144AX26AU

👉 Ürün Linki 👈

⚽ DeFacto Standart … (bu satırda gizli hyperlink var!)
```

### Kök neden

1. **Ad iki kez yazılı.** Kaynak şablonu ürün adını hem üst satıra hem alıntıya
   (`⚽ …`) koyuyor. `title_source_line` "hedef TEK olmalı" kuralı yüzünden iki
   hedef görüp `None` dönüyordu; `quotes` da hiçbir satırı silmiyordu.
2. **Link satırı kesin silinemez sayılıyordu.** `quoted_detected_line_spans`
   satırda tıklanabilir bağlantı varsa "alıntının taşıyıcısıdır" diyerek
   atlıyordu. Kullanıcı kuralı: ad **ve** link güvenle tespit edildiyse satır
   çıkarılmalı (adres zaten `👉 Ürün Linki 👈` ekine gömülüyor).
3. **Tarih satırı yanlış hedef sayılıyordu.** `⏰ Amazon'a göre fırsat bitişi:
   27.11.2026 23:55` satırı, "satırın kendi başlığı" ile birebir eşleştiği için
   `_line_is_strict_product` testini geçiyordu (etiket + ilk değer).

### Düzeltme

* `price_filter.title_source_lines(...)`: aynı adın **birebir kelime kopyası**
  satırları birlikte döner (`_title_word_identical`). Farklı iki ad satırı
  (`Pamuk Havlu` / `Cam Bardak`) hâlâ belirsizdir; hiçbiri silinmez.
  `title_source_line` geriye dönük uyumlu ince sarmalayıcı olarak kaldı.
* `_line_is_strict_product`: etiket/değer zaman satırları
  (`bitişi:`, `başlangıç:`, `itibarıyla`) ürün adı sayılmaz.
* `quotes.quoted_detected_line_spans`: linkli ad satırı yalnız adres
  **başka yerde taşınıyorsa** silinir (`_link_is_carried`). Tek taşıyıcıysa eski
  garanti sürer (`test_linked_title_line_stays_when_it_is_the_only_carrier`).

---

## 3) Kärcher şampuanı — ad bulundu ama silinmedi

```
Kärcher Araç Şampuanı 5 l

👉 Ürün Linki 👈

📦 Kärcher Araç Şampuanı 5 l
…
📌 2 kere paylaşıldı: Amazon Platinum - Amazon İndirimleri - Depo Fırsatları | Fırsatlar (Sadece Paylaşım)
```

### Kök neden

`_META_WORDS_RE` içindeki `puan` sözcüğü **"şampuanı"** içinde eşleşiyordu
(`şam` + **`puan`** + `ı`). `_line_is_strict_product` "metadata sözü var" diyerek
satırı reddediyor, dolayısıyla hiçbir satır silinmiyordu. Rozet satırı
(`📌 2 kere paylaşıldı: …`) bu hatanın nedeni değildi; yalnız görünürde eşlik
ediyordu (rozet zaten `paylaşıldı` kuralıyla korunuyor).

### Düzeltme

`puan` artık **sözcük başında** aranır (`(?<!\w)puan`). `"Clear Şampuan"` ve
`"Kärcher Araç Şampuanı 5 l"` yeniden ürün adı sayılır; `"Ürün 5 puan aldı"`
gibi gerçek metadata satırları hâlâ elenir.

---

## 4) Yeni istek — tespit edilen link/CTA satırları alıntıda kalmasın

Kullanıcı: "link tespiti mükemmel; tespit ettiğimiz linkleri kendi mesajımıza
zaten yazıyoruz, alıntıdan çıkaralım — hem yer kazanırız hem ürün adı
kısaltmalarımız azalır."

Eklenen (her biri **tek taşıyıcı** güvencesiyle):

* `_browse_cta_line`: `👉 Amazon'da incele`, `🛒 Ürüne git`, `Hepsiburada'da gör`
  — satırın tüm sözleri CTA/mağaza sözü olmalı (`Tapo C200 Ürün İnceleme Kılıfı`
  gibi adlar korunur),
* `_url_line`: yalnız adres taşıyan satır (`🔗 https://onu.al/fizd`),
* linkli ürün adı satırı (bkz. 2. vaka).

Hepsi `_link_is_carried(text, start, end, entities, carried_urls)` ile korunur:
satırdaki bir adres ekte/klavyede taşınmıyorsa satır silinmez.

---

## Doğrulama

* Tam test paketi: 1346 test OK.
* Altın referans (`tests/test_golden_reference.py --review`): `price` katmanı
  **değişmedi** (563/563 aynı). 563 kaydın 522'si birebir aynı; 41'inde **yalnız
  satır silindi** (başlık/fiyat/ek değişmedi, 0 başlık farkı).
* Adres denetimi: silinen satırların hiçbirinde kaybolan adres yok
  (0 adres kaybı).
* `tests/link_reach_audit.py --base cc2ddf9`: 17 senaryo + 3000 rastgele +
  1500 sorgu ekli = **54.000 ileti**, 0 yeni kayıp / 0 kayıp buton /
  0 adres kaybı / 0 sınırı aşan.
