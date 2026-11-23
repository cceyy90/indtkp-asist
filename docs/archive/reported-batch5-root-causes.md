# Kasım 2026 — 5. parti bildirimlerin kök nedenleri

Kullanıcı 15 ileti verdi. **Ortak belirti yok**: her vaka ayrı bir kök nedendir.
Aşağıda vaka → kök neden → minimal düzeltme → regresyon güvencesi.

---

## 1. Paylaşım rozeti ad kaynağı sanılıyordu — Sleepy, Bingo, Molfix6, Tommy

**Belirti.** Alıntıdaki ad satırı (`🛍️ Sleepy …`, `🛒 Bingo …`) silinmiyor.

**Kök neden.** `📌 N kere paylaşıldı: A | B | C` satırı `_segments_are_product_text`
içinde `|` ile bölünüyor; **ilk parça** (`📌 3 kere paylaşıldı: İndirim Varsa …`)
`line_title` ile tutturulup satır "ad" sayılıyordu. Böylece **iki** hedef (gerçek ad
+ rozet) oluşuyor, `_title_pick_sources` belirsizlik görüp **hiçbirini** seçmiyordu.

**Düzeltme.** `segments[0]` `_line_is_strict_product` kapısından geçmeli. `📌`/`🗑️`/
`🚨` önekli toplama satırı artık **asla** ad kaynağı olamaz (kullanıcı şartı:
"fiyat taşıyan ve farklı ürün satırları hiçbir koşulda silinmesin" bununla korunur).

**Güvence.** Rozet satırı hiçbir vakada `title_source_lines`'a girmiyor.

---

## 2. Alıntıdaki ad, kaynakta EKLENMİŞ oran taşıyor — Veet

**Belirti.** Üst satır `… Doğal İçerik Ve Ginseng Özlü …`, alıntı
`… Koltuk Altı,%88 Doğal İçerik …`. Ad doğru bulunuyor, adres doğru bulunuyor,
ama alıntıdaki satır **silinmiyor**.

**Kök neden.** `%88` kaynağın eklediği bir **oran**dır, adın parçası değildir; ama
birebir kelime karşılaştırmasını bozuyordu. Ayrıca `_quote_line_tokens`/`_TOKEN_RE`
`%` işaretini düşürdüğü için tokenlar `88` oluyor — "% içeren token" filtresi hiç
tutmuyordu (ilk denenen `_title_without_ratio` bu yüzden **no-op**'tu).

**Düzeltme.** Ham metinden `%N` sözlerini **önce** silen `_words_without_yuzde` /
`_tokens_without_yuzde`. Eşitlik üç yerde kullanılır: hedef toplama
(`_line_is_strict_product`), toleranslı havuz (`_title_pick_sources`) ve son
doğrulama kapısı (`title_source_lines`). Üçü de olmadan satır seçilmiyordu —
sırayla eklendi, üçüncüsü çözümü tamamladı.

**Güvence.** `%50 İndirimli Fujin Kulaklık` ↔ `İndirimli Fujin Kulaklık` hâlâ ad
sayılıyor: oran **atılır**, ad kısalır ama ürün kimliği korunur.

---

## 3. Oranlı ikinci-ürün tutarı ürün fiyatı sanılıyordu — John Frieda, Frosch

**Belirti.** Başlıkta `❓`; fiyat `636.00 TL` güveni `low`.

**Kök neden.** `🎁 2. Ürüne %50 İle: 477.00 TL (2 Adet Alımda)` satırında `%50`
`condition` sınıfına düşüyor, satır **atlanıyor**; `477.00` "ikinci fiyat" olarak
kalıyor ve `💰 Fiyat: 636.00 TL` ile çelişiyor → sahte belirsizlik.

**Düzeltme.** `_CAMPAIGN_BEFORE_RE`'e `N. Ürüne … %M İle:` kalıbı. Tutar kampanya
tutarıdır; ikinci ürünün indirimli fiyatıdır, ürünün satış fiyatı değildir.

**Güvence.** `🎁 2. Ürüne %50 İle: …` içermeyen ikinci-ürün satırları etkilenmez.

---

## 4. Oranla ifade edilen eşik indirimi — Molfix3b

**Belirti.** `💥 Sepette 742,04 TL` gibi doğru fiyat varken güven `low`.

**Kök neden.** `450 TL’ye Sepette Ek %15 İndirim` satırındaki `450` ürün fiyatı
değil **kampanya eşiğidir**. `_THRESHOLD_DATIVE_RE` yalnız `…'ye 50 TL kupon`
biçimini tanıyordu; oranla yazılan eşik tanınmıyordu.

**Düzeltme.** Aynı kalıba `…'ye [Sepette] [Ek] %N İndirim` dalı.

**Güvence.** `300 TL'ye 50 TL kupon` davranışı değişmedi (taban çizgide de `None`).

---

## 5. Tanıtım cümlesi başlık oluyordu — Gamepower, Parfüm

**Belirti.** Gamepower: başlık `Uygun fiyatlı oyuncu kulaklığı`, gerçek ad
(`✅Gamepower Fujin …`) alıntıda kalıyor. Parfüm: başlık teaser cümlesi.

**Kök neden.** `is_generic_title` kategori anlatımını/teaser'ı tanımıyordu.
Kalıbı `_GENERIC_TITLE_RE`'e eklemek **yanlış** olurdu: o kalıp `^…` ile başlar ve
ortadaki `$`'lar deseni keser. Bu yüzden **ayrı**, `fullmatch` tabanlı
`_PROMO_LINE_RE` eklendi.

**Düzeltme.** `uygun fiyatlı oyuncu kulaklığı`, `X fiyatları çok iyi, kod …`,
`… GERÇEK İNDİRİMLER` → satırın **tamamı** eşleşirse generic.

**Güvence.** `Uygun fiyatlı Fujin kulaklık` (marka geçiyor) generic **değil**;
`Uygun fiyatlı bebek bezi` de değil (dar kategori listesi).

---

## 6. Kupon kodu / kanal imzası başlık oluyordu — Parfüm1000

**Kök neden.** `₺3.000 — 1000PARFUM` bir **kupon kodudur**; `Enes ÖZEN GERÇEK
İNDİRİMLER` kanal imzasıdır. İkisi de ad değil.

**Düzeltme.** 5'teki `_PROMO_LINE_RE` + mevcut `_is_channel_signature` yolu.
Kod satırı gövdeden **düşmez** (kullanıcı kodu görmeli), yalnız başlık olmaz.

---

## 7. Linksiz/cılız ileti — Parfüm (kullanıcı notu)

**Kullanıcı direktifi.** "Linki olmayan ileti gönderilmesin; kaçak olmaz."

**Kök neden.** `_only_channel_signature` yalnız *kanal imzası* başlığını içeriksiz
sayıyordu. Parfüm'de başlık teaser cümlesi olunca kapı açık kalıyor, geriye
`Kılavuzu` gibi çöp bir başlık kalıyordu.

**Düzeltme.** Kapı artık **tüm satırlar** tanıtım cümlesi / kanal imzası /
"indirim kılavuzu" sözcüklerinden oluşuyorsa içeriksiz sayar. Tek bir ürün satırı
varsa ileti **korunur**.

**Güvence.** `🔥` (yalnız emoji), `Çay 5 TL`, Mavi, Gamepower, Parfüm1000, Sleepy
**elenmiyor**. Emoji-only satır "bilinmeyen içerik"tir → eskisi gibi iletilir
(taban çizgideki 3. parti testi bunu kilitler).

---

## 8. Molfix3a ↔ 3b birleşmesi — **doğru davranış**

Aynı ürün: *Molfix Premium Süper Fırsat Paketi 3 Beden 120*. İkisi de **592 TL**
(HAYAT150 kuponu sonrası). `dedup_offer_key` aynı → tek bildirim **beklenen**.
Molfix3c (*112'li Kanal Teknolojisi Dev Avantaj/Midi*) farklı ürün → ayrı kalır.

**`dedupmatch.py` değiştirilmedi** (kullanıcı şartı).

---

## 10. CTA çekim eki yüzünden başlık oluyordu — `FIRSATA GİT`

**Kök neden.** `_is_channel_signature` sözleri **birebir** `_CHANNEL_SIGNATURE_WORDS`
ile karşılaştırıyordu; `FIRSAT` listede, `FIRSATA` değil. Şablonun CTA'sı
`👉 FIRSATA GİT` olduğu için satır imza sayılmıyor, başlık seçicisi onu kırpıp
**`FIRSATA`** diye çöp bir başlık üretiyordu.

**Düzeltme.** `_is_signature_word`: yalnız **gerçekten görülen** Türkçe çekim
ekleri (`lar/ler/ta/te/a/e/ı/i/u/ü/sı/si`) kırpılıp kök aranır. `alarm` → `al`
gibi rastgele eşleşmeler oluşmaz. CTA fiilleri (`git bak incele tıkla al`) da
imza sözlerine eklendi.

**Güvence.** `Kadın Çanta`, `Samsung Galaxy Buds`, `Kettle`, `FIRSAT Kettle`,
`alarm` imza **değil**; `Kettle` başlığı korunuyor.

---

## 9. Sleepy notu — silme ÖNCE, kırpma SONRA

Kullanıcı: *"önce olduğu gibi çıkar → silinmesi gerekenleri sil → sığıyor mu bak;
sığmıyorsa başlıktaki ürün adını kırp"*. Composer sırası zaten böyle
(`strip_quoted_detected_lines` → `_compose_truncate_header`). Ad satırı artık
gerçekten silindiği için Sleepy başlığı **89 karakterde tam** kalıyor; kırpma
devreye girmiyor. Test bunu kilitler.

---

## Doğrulama

| Kontrol | Sonuç |
|---|---|
| Tam süit | **1420 test, 0 hata** (1400 + 20 yeni) |
| Golden | yalnız 1 kayıt: `Kaçırılmayacak` → `Sıcak ÇAY` (çöp kırpma → gerçek ad) |
| Golden sha | `c2205fefbf3fda7c` (onay `409ef8192c71`) |
| A/B fiyat farkı | **0** (563 kayıt) |
| A/B başlık farkı | **1** (aynı çöp→gerçek vakası) |
| A/B kaynak satır | **3**, hepsi `[] → [gerçek ad]` (iyileşme) |
| `dedupmatch.py` | dokunulmadı |
| `git diff --check` | temiz |
