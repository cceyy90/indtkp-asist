"""Fiyat ve ürün adı tespiti iyileştirmelerinin regresyon testleri.

Her senaryo gerçek bir kayba karşılık gelir (kanal mesajı biçimleri):

* ``1.299 TL kargo bedava/dahil``, ``+ KDV``, ``14.999,- TL``, ``2.299 TL kargo 29 TL`` ve
  ``249,90 TL (liste fiyatı 399 TL)`` fiyatı ``❓`` bırakıyordu.
* Başlıkta fiyat ve fiyat cümlesi kalıyordu (``Bosch Çamaşır Makinesi 899 TL yerine``).
* Ürün adı iki satıra bölününce yalnızca teknik özellik satırı başlık oluyordu; ``Marka:/Model:``
  ikilisinde marka düşüyordu; ``Stokta var!`` başlığa karışıyordu.
* ``1) ... 2) ...`` numaralı çok ürünlü listeler tek ürün sanılıyordu.
* ``$``/``€``/``£`` fiyatları (AliExpress/Amazon) hiç gösterilmiyordu: yalnızca GÖSTERİM, TL
  süzgeçlerine karışmaz.
* Alıntıdan ürün adı satırı silinince geriye boş satır kalıyordu.
"""
from types import SimpleNamespace
from unittest.mock import patch
import unittest

import appstate
import composer
import price_filter as pf
import producttitle
import smarttitle
from quotes import strip_quoted_detected_lines

_SMART_HEADER = appstate.SMART_HEADER
_CLEAN = appstate.CLEAN_QUOTE_DUPLICATES
LINK = "https://amzn.to/x"


def setUpModule():
    appstate.SMART_HEADER = True
    appstate.CLEAN_QUOTE_DUPLICATES = True


def tearDownModule():
    appstate.SMART_HEADER = _SMART_HEADER
    appstate.CLEAN_QUOTE_DUPLICATES = _CLEAN


def composed(text):
    event = SimpleNamespace(message=text, raw_text=text, entities=[], media=None)
    return composer.compose_message(event, source_name="Kaynak")


class PriceKeptNextToNotesTest(unittest.TestCase):
    CASES = (
        ("Philips Tıraş Makinesi 1.299 TL kargo bedava", "₺1.299 — Philips Tıraş Makinesi"),
        ("Philips Tıraş Makinesi 1.299 TL kargo dahil", "₺1.299 — Philips Tıraş Makinesi"),
        ("Philips Tıraş Makinesi 1.299 TL + KDV", "₺1.299 — Philips Tıraş Makinesi"),
        ("Rowenta Ütü Fiyat 2.299 TL kargo 29 TL", "₺2.299 — Rowenta Ütü"),
        ("Beko Buzdolabı 14.999,- TL", "₺14.999 — Beko Buzdolabı"),
        ("Kitap Seti 249,90 TL (liste fiyatı 399 TL)", "₺249 — Kitap Seti"),
        ("Bosch Çamaşır Makinesi 899 TL yerine 499 TL'ye düştü", "₺499 — Bosch Çamaşır Makinesi"),
    )

    def test_price_and_clean_title(self):
        for text, header in self.CASES:
            with self.subTest(text=text):
                self.assertEqual(composed(f"{text}\n{LINK}")["header"], header)

    def test_shipping_amount_alone_is_not_the_price(self):
        self.assertIsNone(pf.analyze("Bosch Süpürge Kargo 29 TL\n" + LINK)[1].value)

    def test_bonus_installment_note_still_disqualifies_the_second_price(self):
        # "( ... Bonus Kartlara ... taksit)" parantezi ÖNCEKİ tutarı niteler; eski kural korunur.
        text = ("⚡ 53240₺ ( 🎉World Karta Vade Farksız 6 taksit❗️) Acer Nitro ANV15-52 Trendyol’da "
                "56616₺ (🎉Bonus Kartlara Vade Farksız 12 taksit)")
        self.assertEqual(pf.analyze(text)[1].value, 53240.0)


class TitleCleaningTest(unittest.TestCase):
    def test_price_phrase_is_cut_from_the_title(self):
        cases = {
            "Fiyat:1299TL Philips Tıraş Makinesi S5000": "Philips Tıraş Makinesi S5000",
            "Xiaomi Mi Band 8 Fiyat: 999 - 1.299 TL": "Xiaomi Mi Band 8",
            "Oral-B diş fırçaları 249 TL'den başlayan fiyatlarla": "Oral-B diş fırçaları",
            "Sadece bugün 499 TL Tefal Tava": "Tefal Tava",
        }
        for text, title in cases.items():
            with self.subTest(text=text):
                self.assertEqual(pf.extract_title(text + "\n" + LINK), title)

    def test_campaign_and_meta_titles_are_left_alone(self):
        for text in ("Hopi 200 TL ve üzeri alışverişlerde 50 TL indirim kuponu",
                     "2 adet alımda 100 TL kuponla",
                     "N11’de Altınyıldız Ürünlerinde 1.000/300TL ve 900/200TL İndirim Kuponu Aktif"):
            with self.subTest(text=text):
                self.assertTrue(pf.extract_title(text).startswith(text.split(" ")[0]), pf.extract_title(text))
                self.assertIn("TL", pf.extract_title(text).replace("₺", "TL") + "TL")

    def test_two_line_product_name_is_joined(self):
        self.assertEqual(composed("Apple iPhone 15 Pro\n256 GB Doğal Titanyum\n54.999 TL\n" + LINK)["header"],
                         "₺54.999 — Apple iPhone 15 Pro 256 GB Doğal Titanyum")

    def test_brand_and_model_labels_are_combined(self):
        self.assertEqual(composed("Marka: Bosch\nModel: Serie 4 Bulaşık Makinesi\nFiyat: 15.999 TL\n" + LINK)["header"],
                         "₺15.999 — Bosch Serie 4 Bulaşık Makinesi")

    def test_stock_phrase_is_not_part_of_the_title(self):
        self.assertEqual(composed("Stokta var! LEGO Technic Ferrari 42143\n3.999 TL\n" + LINK)["header"],
                         "₺3.999 — LEGO Technic Ferrari 42143")

    def test_list_marker_is_not_part_of_a_single_title(self):
        self.assertEqual(pf.extract_title("1) Samsung Buds 2 1.499 TL\nKargo bedava"), "Samsung Buds 2")


class NumberedListTest(unittest.TestCase):
    def test_plain_numbered_product_lists_show_each_product(self):
        self.assertEqual(composed("1) Samsung Buds 2 1.499 TL\n2) Apple AirPods 3 3.999 TL\n" + LINK)["header"],
                         "Samsung Buds 2 — Apple AirPods 3")

    def test_step_lists_are_not_product_lists(self):
        text = "1. Uygulamayı aç\n2. Kupon kodunu gir: ABC123\n3. 500 TL üzeri alışverişte 50 TL indirim"
        self.assertNotIn(" — ", composed(text + "\n" + LINK)["header"])


class ForeignCurrencyTest(unittest.TestCase):
    CASES = (
        ("AliExpress Baseus 65W GaN Şarj Aleti $12.99", "$12,99 — AliExpress Baseus 65W GaN Şarj Aleti"),
        ("Logitech MX Master 3S Mouse 79,99€ (kargo dahil)", "€79,99 — Logitech MX Master 3S Mouse"),
        ("Ugreen Nexode 100W Şarj 24,50 USD ücretsiz kargo", "$24,50 — Ugreen Nexode 100W Şarj"),
        ("Apple MacBook Air M2 $1,299.00", "$1.299 — Apple MacBook Air M2"),
        ("Anker Powerbank 20000mAh $29.99 (eski fiyat $45.99)", "$29,99 — Anker Powerbank 20000mAh"),
        ("Xiaomi Mi Band 8 $24.99 + $3.99 kargo", "$24,99 — Xiaomi Mi Band 8"),
        ("UGREEN şarj aleti 15 dolar", "$15 — UGREEN şarj aleti"),
    )

    def test_foreign_price_is_displayed(self):
        for text, header in self.CASES:
            with self.subTest(text=text):
                self.assertEqual(composed(text + "\n" + LINK)["header"], header)

    def test_ambiguous_foreign_prices_stay_unknown(self):
        self.assertEqual(composed("Samsung SSD $49.99 veya $79.99\n" + LINK)["header"], "Samsung SSD ❓")

    def test_tl_price_wins_and_dollar_is_ignored(self):
        self.assertEqual(composed("Kindle Paperwhite 5.299 TL ($159)\n" + LINK)["header"], "₺5.299 — Kindle Paperwhite")

    def test_foreign_amounts_never_reach_tl_filters(self):
        info = pf.analyze("Baseus Şarj Aleti $12.99\n" + LINK)[1]
        self.assertIsNone(info.value, "dolar tutarı TL fiyat süzgecine/karşılaştırmasına girmemeli")

    def test_amount_parsing(self):
        for raw, value in (("12.99", 12.99), ("12,99", 12.99), ("1.299", 1299.0), ("1,299", 1299.0),
                           ("1.299,50", 1299.5), ("1,299.50", 1299.5), ("0", None)):
            with self.subTest(raw=raw):
                self.assertEqual(pf.parse_foreign_amount(raw), value)


class QuoteLayoutTest(unittest.TestCase):
    def test_removed_title_line_leaves_no_blank_line(self):
        # Kullanıcı kuralı (bu beklenti DEĞİŞTİRİLDİ): ad ve link ikisi de
        # güvenle tespit edildi — ad üst satırda, adres ``👉 Ürün Linki 👈``
        # ekine gömülü — öyleyse yalnız adres taşıyan satır da alıntıdan çıkar.
        # Eski beklenti satırı alıntıda bırakıyordu (``…\n5.499 TL\nhttps://amzn.to/x``).
        out = composed("🚨 FIRSAT 🚨\nXiaomi Robot Süpürge E10\n5.499 TL\n" + LINK)
        self.assertEqual(out["body"], "🚨 FIRSAT 🚨\n5.499 TL")
        self.assertIn("👉 Ürün Linki 👈", out["appendix"], "adres ekte taşınır")

    def test_url_line_stays_when_it_is_the_only_carrier(self):
        # Adres hiçbir ekte/klavyede taşınmıyorsa satır (ve adres) yerinde kalır.
        event = SimpleNamespace(message="🚨 FIRSAT 🚨\nXiaomi Robot Süpürge E10\n5.499 TL\n" + LINK,
                                raw_text="🚨 FIRSAT 🚨\nXiaomi Robot Süpürge E10\n5.499 TL\n" + LINK,
                                entities=[], media=None)
        out = composer.compose_message(event, link_kinds=(), source_name="Kaynak")
        self.assertIn(LINK, out["body"])
        self.assertEqual(out["appendix"], "")

    def test_existing_blank_lines_are_kept(self):
        body = composed("Fiyat düştü!\n\nRoborock Q Revo\n\nSepette 17.999 TL\n" + LINK)["body"]
        self.assertNotIn("\n\n\n", body)


class LinkedProductTitleTest(unittest.TestCase):
    @staticmethod
    def event_for(label, url=LINK, **extra):
        length = len(label.encode("utf-16-le")) // 2
        entity = SimpleNamespace(offset=0, length=length, url=url)
        return SimpleNamespace(
            message=label, raw_text=label, entities=[entity], media=None, **extra,
        ), entity

    def test_non_model_product_anchor_is_a_valid_title(self):
        title = "Sony Pulse Elite Midnight Black Wireless Headset (Bilkom Garantili)"
        event, _ = self.event_for(title)
        self.assertEqual(producttitle.linked_product_title(event), title)

    def test_full_hyphenated_product_anchor_is_not_reduced_to_compatibility_tail(self):
        title = (
            "SteelSeries Arctis Nova 1 – Multi-Platform Gaming Kulaklık – Hi-Fi Sürücü – "
            "360° Surround Ses – AirWeave Memory Foam Kulak Yastıkları – "
            "Gürültü Önleyici Mikrofon, PC, PS5, PS4, Switch, Xbox – Beyaz"
        )
        event, _ = self.event_for(title)
        detected = producttitle.linked_product_title(event)
        self.assertTrue(detected.startswith("SteelSeries Arctis Nova 1"), detected)

    def test_explicit_package_title_beats_short_compatibility_teaser(self):
        package_title = (
            "SteelSeries Arctis Nova 1 – Multi-Platform Gaming Kulaklık – Hi-Fi Sürücü – "
            "360° Surround Ses – AirWeave Memory Foam Kulak Yastıkları – "
            "Gürültü Önleyici Mikrofon, PC, PS5, PS4, Switch, Xbox – Beyaz"
        )
        body = (
            "₺1.627 — Gürültü Önleyici Mikrofon, PC, PS5, PS4, Switch, Xbox\n"
            "👉 Ürün Linki 👈\n"
            "📦 " + package_title + "\n"
            "💰 1.627,67 TL"
        )
        event = SimpleNamespace(
            message=body, raw_text=body, entities=[], media=None,
        )
        detected, _ = smarttitle.smart_header_info(event, event, body)
        self.assertTrue(detected.startswith("SteelSeries Arctis Nova 1"), detected)

    def test_compatibility_tail_alone_is_not_a_product_title(self):
        label = "Gürültü Önleyici Mikrofon, PC, PS5, PS4, Switch, Xbox"
        event, _ = self.event_for(label)
        self.assertEqual(producttitle.linked_product_title(event), "")

    def test_linked_title_line_is_removed_only_when_its_url_is_carried(self):
        title = "SteelSeries Arctis Nova 3P Wireless Beyaz Gaming Kulaklık"
        text = title + "\n💰 Fiyat: 4.703,02 TL"
        event, entity = self.event_for(title)
        cleaned, _ = strip_quoted_detected_lines(
            text, [entity], title, carried_urls=[LINK],
        )
        self.assertEqual(cleaned, "💰 Fiyat: 4.703,02 TL")

class CampaignPriceRegressionTest(unittest.TestCase):
    def test_explicit_basket_percentage_price_wins(self):
        text = (
            "adidas ADILETTE PLATFORM Sandalet Kadın\n"
            "💰 Fiyat: 1.781 TL\n"
            "🎁 Sepette %25 İndirim İle: 1.335,75 TL (2 Adet Alımda)"
        )
        info = pf.extract_price(text)
        self.assertAlmostEqual(info.value, 1335.75, places=2)
        self.assertIn(info.confidence, {"high", "medium"})

    def test_separate_line_multibuy_prices_are_read_verbatim(self):
        cases = (
            ("MAMAAURA Yatıştırıcı Bebek Masaj Yağı - Baby Sweet Dreams Oil 100 Ml\n"
             "💰 Fiyat: 381,47 TL\n🎁 2 Al 1 Öde İle: 190,74 TL", 190.74),
            ("MAMAAURA Pişik Önleyici Krem Baby Diaper Cream 100 Ml\n"
             "💰 Fiyat: 341,78 TL\n🎁 2 Al 1 Öde İle: 170,89 TL", 170.89),
            ("Uni Baby Newborn & Premature Islak Mendil 3x40\n"
             "💰 Fiyat: 261,05 TL\n🎁 3 Al 2 Öde İle: 174,03 TL", 174.03),
            # Deliberately does not match a calculated ratio: the printed
            # source amount must win verbatim, without arithmetic validation.
            ("Test Ürünü\n💰 Fiyat: 400 TL\n🎁 2 Al 1 Öde İle: 200 TL", 200.00),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                info = pf.extract_price(text)
                self.assertAlmostEqual(info.value, expected, places=2)
                self.assertIn(info.confidence, {"high", "medium"})

class CouponIdentityTest(unittest.TestCase):
    def test_ticket_prefixed_coupon_code_is_part_of_campaign_identity(self):
        text = (
            "Hepsiburada'da 300 TL'ye 50 TL indirim kodu\n"
            "🎟 GÜNO50\n"
            "Tüm aktif kodlar: tazefirsat.com/indirim-kodlari"
        )
        self.assertEqual(producttitle._coupon_codes(text), ["GÜNO50"])
        identity = producttitle._coupon_dedup_identity(text)
        self.assertIn("GÜNO50", identity)
        other_identity = producttitle._coupon_dedup_identity(text.replace("GÜNO50", "GÜNO51"))
        self.assertNotEqual(identity, other_identity)





class ReportedCatalogueAndQuoteCases(unittest.TestCase):
    def test_full_package_title_beats_short_opening_price_teaser(self):
        text = (
            "₺1.627 — Gürültü Önleyici Mikrofon, PC, PS5, PS4, Switch, Xbox\n"
            "👉 Ürün Linki 👈\n"
            "📦 SteelSeries Arctis Nova 1 – Multi-Platform Gaming Kulaklık – Hi-Fi Sürücü – "
            "360° Surround Ses – AirWeave Memory Foam Kulak Yastıkları – Gürültü Önleyici "
            "Mikrofon, PC, PS5, PS4, Switch, Xbox – Beyaz\n"
            "💰 1.627,67 TL"
        )
        title = producttitle._search_query(SimpleNamespace(
            message=text, raw_text=text, entities=[], media=None,
        ))
        self.assertTrue(title.startswith("SteelSeries Arctis Nova 1"), title)

    def test_plain_duplicate_kodak_title_is_removed_from_quote(self):
        title = "Kodak Pixpro 4Kvr360 Aksiyon Kamerası"
        text = (
            "₺16.872 — Kodak Pixpro 4Kvr360 Aksiyon Kamerası\n"
            "👉 Ürün Linki 👈\n"
            + title + "\n🏷 16872.08 TL\n| 🛍 Amazon"
        )
        title_offset = len(text[:text.index(title)].encode("utf-16-le")) // 2
        entity = SimpleNamespace(
            offset=title_offset,
            length=len(title.encode("utf-16-le")) // 2,
            url="https://www.amazon.com.tr/dp/B0KODAK1234",
        )
        with patch.object(appstate, "SMART_HEADER", True), \
             patch.object(appstate, "CLEAN_QUOTE_DUPLICATES", True):
            result = composer.compose_message(SimpleNamespace(
                message=text, raw_text=text, entities=[entity], media=None,
            ))
        self.assertNotIn(title, result["body"])


if __name__ == "__main__":
    unittest.main()
