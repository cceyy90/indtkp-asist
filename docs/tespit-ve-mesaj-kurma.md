# Fiyat/ürün adı tespiti ve mesaj kurma sırası

Bir kaynak mesajı bildirime şu sırayla dönüşür (`composer.compose_message`):

1. **Temizle** (`sanitize`): reklam/ref bağlantıları ve boş yanıtlar ayıklanır, gizli bağlantılar toplanır.
2. **Fiyat** (`price_filter.find_candidates` → `extract_price`): metindeki TL tutarları bulunur ve rollerine
   ayrılır: normal, indirimli, kupon, eski fiyat, kargo, taksit, birim, kampanya eşiği. Seçilen tutarın
   güveni `high/medium/low` olur; yalnızca `high/medium` üst satırda gösterilir, belirsizse `❓`.
3. **Ürün adı** (`price_filter.extract_title`): satırlar puanlanır, en iyi satır seçilir; fiyat ifadesi,
   `Fiyat:`/`Şimdi` gibi etiketler, `Stokta var!`, liste işareti (`1)`) ve komşu satırlardaki teknik özellik/
   `Marka:`–`Model:` devamı işlenir.
4. **Üst satır** (`header`): `₺fiyat — ürün adı`. TL fiyatı yoksa ve metinde TL tutarı hiç geçmiyorsa
   `$12,99 — ad` (yalnızca gösterim); hâlâ yoksa `ad ❓`.
5. **Alıntı** (`quotes`): üst satıra yazılan adın **kaynak satırı** (`price_filter.title_source_lines`,
   `title=`/`source_name=` ile; emoji, üst satıra sığdırma için kırpılmış ad ve kaynağın yazdığı
   **birebir kopya** — `⚽ DeFacto …` + `📦 DeFacto …` — tolere edilir), doğrulanmış kupon kodu
   satırları, ürün linki/CTA satırları (`👉 Ürün Linki 👈`, `FIRSATA GİT`, `👉 Amazon'da incele`),
   yalnızca adres taşıyan satır (`🔗 https://…`) ve ürün adının parçası olmayan tanıtım satırları
   (`tanıtım`, `#reklam`, `sağlandı … içerebilir`) alıntıdan silinir (satır sonuyla birlikte: arkada
   boş satır kalmaz). Bağlantı taşıyan bir satır ancak adresi **başka yerde de** taşınıyorsa
   (ürün linki eki ya da bot klavyesi) çıkarılır; tek taşıyıcıysa satır ve adres yerinde kalır. Fiyat
   satırı ve yalnız tanıtım satırları çıkarıldığında boşalan **tek satırlık** alıntı korunur;
   tanıtım/CTA çıkarıldıktan sonra alıntı boş kalıyorsa alıntı (blok alıntı) hiç kurulmaz.
   Emin olunmayan satır olduğu gibi kalır.
6. **Ek bölümü** (`composer`): hangi gruptan kaç kez geldiyse grup adları altına mesaj bağlantıları gömülür.
7. **Sığdırma**: Telegram sınırı (UTF-16) için fiyat korunarak ad kuyruğu kısaltılır.

## Neden bu sıra?

* **Fiyat, ad'dan önce.** Ad satırına karışan fiyat ifadeleri (`899 TL yerine`, `Fiyat:1299TL`) ancak fiyat
  kalıpları biliniyorsa ayıklanır; bu yüzden başlık çıkarımı fiyat kalıplarını kullanır.
* **Alıntı temizliği, ad ve fiyat kararından sonra.** Hangi satırın silineceği başlığa bağlıdır; entity
  konumları ancak silme kesinleşince taşınır.
* **Ek bölümü en sonda.** Kaynak/grup bilgisi başlık ve alıntıdan bağımsızdır; sığdırma bütçesini en son
  hesaplamak gerekir.

## Güvenlik ilkeleri

* **Yanlış fiyat yazmaktansa `❓`.** Belirsiz durumda tahmin edilmez (iki farklı güçlü tutar, yalnızca taksit
  tutarı vb.).
* **Yabancı para birimi TL süzgeçlerine karışmaz.** `$/€/£` tutarları `PriceInfo` üretmez; alt/üst sınır,
  fiyat düşüşü ve tekrar karşılaştırması yalnızca TL ile çalışır.
* **Kampanya/kupon cümleleri başlıkta aynen kalır** (başlığın kendisi koşuldur); emin olunmayan başlığa
  dokunulmaz.
* **Etiketli fiyat, ayrı satırdaki çoklu alım tutarına yenilmez.** `💰 Fiyat: 118.19 TL` gibi güçlü
  işaretli tutar varken alt satırdaki `🎁 3 Al 2 Öde İle: 78.79 TL` "daha ucuz" diye seçilmez: ayrı
  satırdaki çoklu alım tutarı başka bir ürüne/kampanya duyurusuna da ait olabilir. Aynı satırdaki
  dökümde (`Fiyat: 189 TL / 2 al 1 öde ile 94 TL`) bağlam kesindir ve birim fiyat seçilir; açık
  "tanesi/adedi" işareti ayrı satırda da toplamı gölgeler.
* **Maliyet sıfır:** tüm tespit kural tabanlıdır; dış servis/API kullanılmaz.

Regresyon korumaları: `tests/test_detection_improvements.py` (yeni davranışlar) ve
`tests/test_golden_reference.py` (563 iletilik donmuş referans; kasıtlı değişiklik `--review` ile incelenip
onay koduyla yenilenir).
