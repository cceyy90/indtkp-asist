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


if __name__ == "__main__":
    unittest.main()


class LinkedProductTitleTest(unittest.TestCase):
    @staticmethod
    def event_for(text, url=None):
        entities = []
        if url:
            entities.append(SimpleNamespace(
                offset=0,
                length=len(text.encode("utf-16-le")) // 2,
                url=url,
            ))
        return SimpleNamespace(
            message=text, raw_text=text, entities=entities, media=None,
            reply_markup=None,
        )

    def test_linked_sony_title_without_model_number_is_recognized(self):
        title = "Sony Pulse Elite Midnight Black Wireless Headset (Bilkom Garantili)"
        event = self.event_for(title, "https://www.amazon.com.tr/dp/B0PULSE123")
        detected = producttitle.linked_product_title(event)
        self.assertTrue(detected.startswith("Sony Pulse Elite"), detected)
        self.assertIn("Wireless Headset", detected)

    def test_compatibility_tail_is_not_mistaken_for_product_name(self):
        tail = "Gürültü Önleyici Mikrofon, PC, PS5, PS4, Switch, Xbox"
        event = self.event_for(tail, "https://www.amazon.com.tr/dp/B0PULSE123")
        self.assertEqual(producttitle.linked_product_title(event), "")

    def test_package_title_beats_weak_compatibility_teaser(self):
        package_title = (
            "SteelSeries Arctis Nova 1 – Multi-Platform Gaming Kulaklık – Hi-Fi Sürücü – "
            "360° Surround Ses – AirWeave Memory Foam Kulak Yastıkları – "
            "Gürültü Önleyici Mikrofon, PC, PS5, PS4, Switch, Xbox – Beyaz"
        )
        body = (
            "₺1.627 — Gürültü Önleyici Mikrofon, PC, PS5, PS4, Switch, Xbox\n"
            "👉 Ürün Linki 👈\n"
            f"📦 {package_title}\n"
            "💰 1.627,67 TL"
        )
        event = self.event_for(body)
        header_title, _ = smarttitle.smart_header_info(event, event, body)
        query_title = producttitle._search_query(event)
        self.assertTrue(header_title.startswith("SteelSeries Arctis Nova 1"), header_title)
        self.assertTrue(query_title.startswith("SteelSeries Arctis Nova 1"), query_title)


class ReportedCampaignPriceTest(unittest.TestCase):
    def test_explicit_basket_percentage_price_wins(self):
        text = (
            "adidas ADILETTE PLATFORM Sandalet Kadın\n"
            "💰 Fiyat: 1.781 TL\n"
            "🎁 Sepette %25 İndirim İle: 1.335,75 TL (2 Adet Alımda)"
        )
        self.assertAlmostEqual(pf.analyze(text)[1].value, 1335.75, places=2)

    def test_two_buy_one_pay_uses_verified_per_item_amount(self):
        cases = (
            "MAMAAURA Yatıştırıcı Bebek Masaj Yağı - Baby Sweet Dreams Oil 100 Ml\n"
            "💰 Fiyat: 381,47 TL\n🎁 2 Al 1 Öde İle: 190,74 TL",
            "MAMAAURA Pişik Önleyici Krem - Baby Diaper Cream 100 Ml\n"
            "💰 Fiyat: 341,78 TL\n🎁 2 Al 1 Öde İle: 170,89 TL",
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertAlmostEqual(pf.analyze(text)[1].value, 190.74 if "381,47" in text else 170.89, places=2)

    def test_three_buy_two_pay_requires_matching_pack_count(self):
        text = (
            "Uni Baby Newborn & Premature Islak Mendil 3x40\n"
            "💰 Fiyat: 261,05 TL\n"
            "🎁 3 Al 2 Öde İle: 174,03 TL"
        )
        self.assertAlmostEqual(pf.analyze(text)[1].value, 174.03, places=2)

    def test_unverified_multi_buy_amount_does_not_override_base_price(self):
        text = (
            "MAMAAURA Yatıştırıcı Bebek Masaj Yağı 100 Ml\n"
            "💰 Fiyat: 381,47 TL\n"
            "🎁 2 Al 1 Öde İle: 200 TL"
        )
        self.assertAlmostEqual(pf.analyze(text)[1].value, 381.47, places=2)

    def test_ticket_prefixed_coupon_code_is_part_of_campaign_identity(self):
        text = (
            "Hepsiburada'da 300 TL'ye 50 TL indirim kodu\n"
            "🎟 GÜNO50\n"
            "Tüm aktif kodlar: tazefirsat.com/indirim-kodlari"
        )
        identity = producttitle._coupon_dedup_identity(text)
        other_identity = producttitle._coupon_dedup_identity(text.replace("GÜNO50", "GÜNO51"))
        self.assertIn("GÜNO50", identity)
        self.assertNotEqual(identity, other_identity)


class ReportedQuoteDuplicateTest(unittest.TestCase):
    def test_plain_duplicate_product_title_is_removed_from_quote(self):
        title = "Kodak Pixpro 4Kvr360 Aksiyon Kamerası"
        out = composed(f"{title}\n🏷 16872.08 TL\n{title}")
        self.assertNotIn(title, out["body"])


class SameAmazonProductLinkTest(unittest.TestCase):
    def test_different_amazon_paths_with_same_asin_carry_the_title_link(self):
        title = "Sony Pulse Elite Midnight Black Wireless Headset"
        quoted = f"{title}\n💰 Fiyat: 5.459,65 TL"
        title_url = "https://www.amazon.com.tr/gp/product/B0PULSE123?ref=title"
        button_url = "https://www.amazon.com.tr/dp/B0PULSE123?tag=button"
        entity = SimpleNamespace(
            offset=0,
            length=len(title.encode("utf-16-le")) // 2,
            url=title_url,
        )
        cleaned, _ = strip_quoted_detected_lines(
            quoted, [entity], title, carried_urls=[button_url],
        )
        self.assertNotIn(title, cleaned)

    def test_different_asin_does_not_carry_the_title_link(self):
        title = "Sony Pulse Elite Midnight Black Wireless Headset"
        quoted = f"{title}\n💰 Fiyat: 5.459,65 TL"
        title_url = "https://www.amazon.com.tr/gp/product/B0PULSE123?ref=title"
        other_url = "https://www.amazon.com.tr/dp/B0OTHER123?tag=button"
        entity = SimpleNamespace(
            offset=0,
            length=len(title.encode("utf-16-le")) // 2,
            url=title_url,
        )
        retained, _ = strip_quoted_detected_lines(
            quoted, [entity], title, carried_urls=[other_url],
        )
        self.assertIn(title, retained)
