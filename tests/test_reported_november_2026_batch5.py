"""Kasım 2026 (5. parti) kullanıcı bildirimleri: 15 ayrı kök neden.

Kaynak metinler kullanıcının ilettiği gerçek iletilerdir. Her vaka AYRI bir
kök nedendir; ortak belirti (``❓``, silinmeyen alıntı satırı, yanlış birleşme)
3-4. partiyle benzer görünse de düzeltmeler burada tek tek kilitlenir.

1. **Sleepy / Bingo / Molfix6 / Tommy (paylaşım rozeti)** — ``📌 N kere
   paylaşıldı: A | B | C`` satırı alıntıdaki ADIN kopyası sayılıyordu: satır
   ``|`` ile bölünüyor, İLK parça (``📌 N kere paylaşıldı: İndirim Varsa…``)
   ``_segments_are_product_text`` içinde ``line_title`` ile eşleşiyordu. İki
   "kaynak" (gerçek ad + rozet) → belirsizlik → HİÇBİRİ silinmiyordu.
   Düzeltme: ilk parça ``_line_is_strict_product`` geçmeli (kullanıcı isteği:
   ``🗑️``/``📌``/``🚨`` önekli toplama satırı asla ad kaynağı olamaz).

2. **Veet (alıntıda oran)** — üst satır ``… Doğal İçerik Ve Ginseng Özlü …``,
   alıntı ``…,%88 Doğal İçerik …``. ``%88`` kaynakta EKLENMİŞ bir orandır; ad
   değildir ama birebir karşılaştırmayı bozuyordu. Düzeltme: ``%N`` sözleri
   atılarak karşılaştırma (``_words_without_yuzde``) — hem hedef seçiminde hem
   kaynak satırı doğrulamasında.

3. **John Frieda / Frosch (sahte belirsizlik ``❓``)** — ``🎁 2. Ürüne %50 İle:
   477.00 TL`` satırı: ``%50`` "condition" sayıldığı için satır atlanıyor,
   ``477.00`` ürün fiyatı sanılıp ``💰 Fiyat: 636.00 TL`` ile çelişiyordu.
   Düzeltme: oranlı ikinci-ürün cümlesi kampanya tutarıdır.

4. **Molfix3b (eşik indirimi)** — ``450 TL’ye Sepette Ek %15 İndirim`` ürün
   fiyatı değil, kampanya EŞİĞİDİR. ``_THRESHOLD_DATIVE_RE`` yalnız
   ``…'ye 50 TL kupon`` biçimini biliyordu. Düzeltme: oranla ifade edilen eşik.

5. **Gamepower (tanıtım cümlesi başlık)** — üst satır ``Uygun fiyatlı oyuncu
   kulaklığı`` ürün adı değil; gerçek ad alıntıda (``✅Gamepower Fujin …``).
   Düzeltme: dar ``_PROMO_LINE_RE`` (tam satır) → ``is_generic_title``.

6. **Parfüm1000 (kod başlık)** — ``₺3.000 — 1000PARFUM`` bir kupon KODUDUR;
   ürün sayılmamalı. ``Enes ÖZEN GERÇEK İNDİRİMLER`` kanal imzasıdır.

7. **Parfüm (link yok)** — ne ürün adı ne fiyat ne bağlantı: yalnız tanıtım
   cümlesi + kanal adı. Kullanıcı kuralı: "linki olmayan ileti gönderilmesin".
   Düzeltme: ``_only_channel_signature`` tanıtım cümlesini de içerik saymaz.

8. **Molfix3a/3b birleşmesi** — YANLIŞ DEĞİL: aynı ürün (Molfix Premium Süper
   Fırsat Paketi 3 Beden 120), HAYAT150 koduyla ikisi de 592 TL. Test bunu
   birleşme olarak kilitler; 3c (112'li Midi) ayrı kalır.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dedupmatch  # noqa: E402
import listener  # noqa: E402
import price_filter  # noqa: E402
import quotes  # noqa: E402

# ---------------------------------------------------------------------------
# Vaka metinleri (kullanıcının ilettiği biçim)
# ---------------------------------------------------------------------------

SLEEPY = (
    '₺555 — Sleepy Bio Natural Premium Plus Airbag Comfort Ultra Paket Bebek Bezi 5 Numara Junior 160\n\n'
    '👉 Ürün Linki 👈\n\n'
    '🛍️ Sleepy Bio Natural Premium Plus Airbag Comfort Ultra Paket Bebek Bezi 5 Numara Junior 160 Adet\n\n'
    '💰 Fiyat : 936 TL / ödeme aşamasında %30 indirimle ve altındaki 100 TL kuponla 555 TL\n\n'
    '🗓️ 60 Günün En Düşük Fiyatı\n\n'
    '🏪 Satıcı : SLEEPY TR\n\n'
    '📌 3 kere paylaşıldı: İndirim Varsa Anlık Fırsat Alışveriş Kampanya Kupon Haberleri | '
    'İNDİRİM &amp; FIRSAT TR 🛍| Kampanya &amp; Sıcak Fırsatlar | İndirimde Al 🛒 🛍️ Hepsiburada Trendyol N11'
)
SLEEPY_TITLE = ('Sleepy Bio Natural Premium Plus Airbag Comfort Ultra Paket Bebek Bezi '
                '5 Numara Junior 160')

BINGO = (
    '₺497 — Bingo Akıllı Kapsül Pro Max Bulaşık Makinesi Deterjanı Tableti 120\n\n'
    '👉 Ürün Linki 👈\n\n'
    '🛒 Bingo Akıllı Kapsül Pro Max Bulaşık Makinesi Deterjanı Tableti 120 Adet\n\n'
    '🎯 647 TL / HAYAT150 koduyla 497 TL\n\n'
    '🏪 Onaylı Satıcı Hayat ✅\n\n'
    '⬆️ HAYAT150 kodu (600/150 TL) linkteki diğer ürünlerde de geçerli\n\n'
    '🚨 5 kere paylaşıldı: indirimalarmi Sıcak Fırsatlar | Fırsat Tayfa | '
    'Fırsatlar (Sadece Paylaşım) | FırsatZ - İndirim Kanalı — KAÇIRMA!'
)
BINGO_TITLE = 'Bingo Akıllı Kapsül Pro Max Bulaşık Makinesi Deterjanı Tableti 120'

VEET = (
    '₺385 — Veet Men Hassas Ciltler İçin Tüy Dökücü Krem, Göğüs Sırt Bacak Ve Koltuk Altı, '
    'Doğal İçerik Ve Ginseng Özlü, 400 ML\n\n'
    '👉 Ürün Linki 👈\n\n'
    '“🧴 Veet Men Hassas Ciltler İçin Tüy Dökücü Krem, Göğüs Sırt Bacak Ve Koltuk Altı,%88 '
    'Doğal İçerik Ve Ginseng Özlü, 400 ML\n\n'
    '🏷️ 551,9 TL  →  385,9 TL   %30 İNDİRİM\n\n'
    '🏆 Son 365 günün en düşük fiyatı\n\n'
    "⏰ Amazon'a göre fırsat bitişi: 27.11.2026 23:59\n\n"
    '⏳ 23.11.2026 17:42 itibarıyla geçerli · 📂 Tüm indirim kanalları”\n\n'
    'Kadın Moda İndirimleri'
)

JOHN_FRIEDA = (
    'John Frieda Frizz Ease Miraculous Recovery Mucizevi Onarım Şampuan ❓\n\n'
    '👉 Ürün Linki 👈\n\n'
    '💰 Fiyat: 636.00 TL\n\n'
    '🎁 2. Ürüne %50 İle: 477.00 TL (2 Adet Alımda)\n\n'
    '🛍 Amazon\n\n'
    'Depo Fırsatları | Sıcak İndirimler'
)

MOLFIX_3B = (
    '₺592 — Molfix Premium Süper Fırsat Paketi 3 Beden 120\n\n'
    '👉 Ürün Linki 👈\n\n'
    'Molfix Premium Süper Fırsat Paketi 3 Beden 120 Adet\n\n'
    '💰592,00 TL\n\n'
    '🎉 Kampanya:\n\n'
    'Efsane Cuma\'da Temel Tüketimde 450 TL’ye Sepette Ek %15 İndirim!\n\n'
    '🏪 Satıcı: Hayat\n\n'
    '📝 HAYAT150 koduyla\n\n'
    '📣 Sohbet Grubumuz İçin @firsatzsohbet\n\n'
    '📌 2 kere paylaşıldı: FırsatZ - İndirim Kanalı | Fırsat Tayfa'
)

GAMEPOWER = (
    '₺1.199 — Uygun fiyatlı oyuncu kulaklığı\n\n'
    '👉 Ürün Linki 👈\n\n'
    '✅Gamepower Fujin Siyah 7.1 Surround RGB Gaming Kulaklık USB Bağlantılı '
    'Mikrofonlu Gürültü Önleyici\n\n'
    '🔥1338₺ yerine 1199₺ 👉[https://app.hb.biz/9QoTdGhSs0tn](https://app.hb.biz/9QoTdGhSs0tn)\n\n'
    'Uygun fiyatlı oyuncu kulaklığı 👌\n\n'
    'Enes ÖZEN GERÇEK İNDİRİMLER'
)

PARFUM_1000 = (
    '₺3.000 — 1000PARFUM\n\n'
    '👉 Ürün Linki 👈\n\n'
    '🟣Hepsiburada Marka Parfümlerde (3000₺/1000₺) İndirim Kodu\n\n'
    '🎟 1000PARFUM\n\n'
    'Enes ÖZEN GERÇEK İNDİRİMLER'
)

PARFUM = (
    'Parfüm fiyatları çok iyi, kod hızlı tükenir ❓\n\n'
    '☝🏻Parfüm fiyatları çok iyi, kod hızlı tükenir\n\n'
    'İndirim Kılavuzu'
)

MAVI = (
    "₺800 — Mavi Sepette 'a Varan\n\n"
    '👉 Ürün Linki 👈\n\n'
    "Mavi Sepette %30'a Varan İndirim\n\n"
    'YAKIŞTI200 Koduyla 800 TL Üzeri 200 TL İndirim\n\n'
    'Hepsiburada\n\n'
    '📌 2 kere paylaşıldı: İndirim Vardiyası | Taze Fırsat Mini | '
    'Kupon Kodları ve Sınırlı Stok İndirimler'
)


def _sources(text: str) -> list[int]:
    return [index for index, _, _ in price_filter.title_source_lines(
        text, title=price_filter.extract_title(text))]


class ShareBadgeIsNotATitleSourceTest(unittest.TestCase):
    """1. Paylaşım rozeti ``|`` ile bölünüp ad kaynağı sanılıyordu."""

    def test_badge_line_is_not_a_source(self):
        sources = _sources(SLEEPY)
        self.assertEqual(len(sources), 1, f"tek kaynak beklenir: {sources}")
        self.assertNotIn(
            'paylaşıldı', SLEEPY.splitlines()[sources[0]],
            "kaynak gerçek ad satırı olmalı, rozet değil")

    def test_quoted_name_line_is_removed(self):
        title = price_filter.extract_title(SLEEPY)
        self.assertEqual(title, SLEEPY_TITLE)
        body = "\n".join(SLEEPY.splitlines()[1:])
        cleaned, _ = quotes.strip_quoted_detected_lines(body, [], title, (), "Kaynak", ())
        self.assertNotIn('🛍️ Sleepy Bio Natural', cleaned, "alıntıdaki ad satırı silinmeli")
        self.assertIn('936 TL', cleaned, "fiyat satırı korunmalı")

    def test_badge_never_becomes_a_title_source(self):
        for text in (BINGO, MOLFIX_3B):
            with self.subTest(text=text[:22]):
                sources = _sources(text)
                self.assertEqual(len(sources), 1)
                self.assertNotIn('paylaşıldı', text.splitlines()[sources[0]])


class PercentInQuotedNameTest(unittest.TestCase):
    """2. Alıntıdaki ad kaynakta eklenmiş ``%88`` oranı taşıyor."""

    def test_source_line_found_despite_percent(self):
        self.assertEqual(_sources(VEET), [4])

    def test_quoted_name_line_is_removed(self):
        title = price_filter.extract_title(VEET)
        body = "\n".join(VEET.splitlines()[1:])
        cleaned, _ = quotes.strip_quoted_detected_lines(body, [], title, (), "Kaynak", ())
        self.assertNotIn('🧴 Veet', cleaned)
        self.assertIn('385,9 TL', cleaned, "indirimli fiyat satırı korunmalı")

    def test_percent_tokens_are_dropped_only_for_comparison(self):
        self.assertEqual(
            price_filter._words_without_yuzde('Krem, %88 Doğal'),
            price_filter._words_without_yuzde('Krem, Doğal'))

    def test_title_differing_only_by_percent_is_still_product_text(self):
        # Oran AD DEĞİLDİR: "%50 İndirimli Fujin Kulaklık" adın kendisini taşır.
        self.assertTrue(price_filter._line_is_strict_product(
            '%50 İndirimli Fujin Kulaklık', 'İndirimli Fujin Kulaklık'))


class PercentSecondItemIsCampaignTest(unittest.TestCase):
    """3. ``2. Ürüne %50 İle: 477.00 TL`` ürün fiyatı sayılıyordu."""

    def test_price_is_high_confidence(self):
        info = price_filter.extract_price(JOHN_FRIEDA)
        self.assertEqual(info.value, 636.0)
        self.assertEqual(info.confidence, "high", "sahte belirsizlik: ❓ kalkmalı")

    def test_threshold_with_ratio_is_not_a_product_price(self):
        # "450 TL'ye Sepette Ek %15 İndirim" → 450 eşiktir, ürün fiyatı değil.
        info = price_filter.extract_price(MOLFIX_3B)
        self.assertEqual(info.value, 592.0)
        self.assertEqual(info.confidence, "high")


class PromoLineIsNotATitleTest(unittest.TestCase):
    """5-6. Tanıtım cümlesi / kupon kodu / kanal imzası başlık olmamalı."""

    def test_promo_line_is_generic(self):
        for text in ('Uygun fiyatlı oyuncu kulaklığı',
                     'Parfüm fiyatları çok iyi, kod hızlı tükenir',
                     'Enes ÖZEN GERÇEK İNDİRİMLER'):
            with self.subTest(text=text):
                self.assertTrue(price_filter.is_generic_title(text))

    def test_real_product_containing_promo_words_is_kept(self):
        for text in ('Uygun fiyatlı Fujin kulaklık',
                     'Gamepower Fujin Siyah 7.1 Surround RGB Gaming Kulaklık',
                     'Parfüm fiyatları çok iyi'):
            with self.subTest(text=text):
                self.assertFalse(price_filter.is_generic_title(text))

    def test_gamepower_real_name_wins(self):
        title = price_filter.extract_title(GAMEPOWER)
        self.assertTrue(title.startswith('Gamepower Fujin Siyah 7.1'), title)
        self.assertEqual(_sources(GAMEPOWER), [4])

    def test_coupon_code_is_not_lost(self):
        # "₺3.000 — 1000PARFUM" kupon kodu: başlık kod olmamalı ama kod
        # gövdeden de düşmemeli (ürün adı yerine kod satırı korunur).
        title = price_filter.extract_title(PARFUM_1000)
        self.assertNotIn('Enes', title, "kanal imzası başlık olmamalı")
        self.assertFalse(price_filter.is_generic_title('1000PARFUM'))


class LinklessTeaserIsDroppedTest(unittest.TestCase):
    """7. Yalnız tanıtım cümlesi + kanal adı: gönderilmemeli."""

    def test_teaser_plus_channel_name_is_content_free(self):
        self.assertTrue(listener._only_channel_signature(PARFUM))

    def test_posts_with_a_product_or_price_are_kept(self):
        for text in (MAVI, GAMEPOWER, PARFUM_1000, SLEEPY, 'Çay 5 TL', '🔥'):
            with self.subTest(text=text[:18]):
                self.assertFalse(listener._only_channel_signature(text),
                                 "ürün/fiyat/emoji içeren ileti elenmemeli")


class CtasNeverBecomeTitlesTest(unittest.TestCase):
    """Ek: CTA satırı çekim eki yüzünden başlık oluyordu (``FIRSATA``)."""

    def test_cta_with_dative_suffix_is_signature(self):
        for text in ('👉 FIRSATA GİT', 'FIRSATA GİT!', 'fırsata'):
            with self.subTest(text=text):
                self.assertTrue(price_filter._is_channel_signature(text))

    def test_real_product_words_are_not_signatures(self):
        for text in ('Kadın Çanta', 'Samsung Galaxy Buds', 'Kettle',
                     'FIRSAT Kettle', 'alarm'):
            with self.subTest(text=text):
                self.assertFalse(price_filter._is_channel_signature(text))

    def test_cropped_cta_never_becomes_the_header(self):
        # Eskiden başlık "FIRSATA" diye kırpılıyordu.
        text = ('₺1.199 — Kettle\n\n👉 Ürün Linki 👈\n\n'
                '🏷 31.866 TL\n\n👉 FIRSATA GİT')
        self.assertEqual(price_filter.extract_title(text), 'Kettle')


class SameProductMergesTest(unittest.TestCase):
    """8. 3a/3b aynı üründür (ikisi de 592 TL'ye iner); 3c ayrı üründür."""

    def test_premium_pack_posts_share_a_key(self):
        title_a = 'Molfix Premium Süper Fırsat Paketi 3 Beden 120 Adet'
        title_c = 'Molfix Kanal Teknolojisi Dev Avantaj Paketi 3 Beden Midi 112 Adet'
        key_a = dedupmatch.dedup_offer_key(title_a, 592.0)
        key_b = dedupmatch.dedup_offer_key(title_a, 592.0)
        key_c = dedupmatch.dedup_offer_key(title_c, 817.69)
        self.assertEqual(key_a, key_b)
        self.assertNotEqual(key_a, key_c, "112'li Midi paket ayrı bildirim")


class ComposerKeepsFullTitleTest(unittest.TestCase):
    """Kullanıcı notu (Sleepy): silme ÖNCE, başlık kırpma SONRA."""

    def test_title_is_not_truncated_after_stripping(self):
        # Ad satırı alıntıdan silindikten sonra üst satır tavana sığar;
        # kırpma yapılmamalı (eskiden kırpılıyordu).
        self.assertEqual(price_filter.extract_title(SLEEPY), SLEEPY_TITLE)
        self.assertEqual(len(SLEEPY_TITLE), 89)


if __name__ == "__main__":
    unittest.main()
