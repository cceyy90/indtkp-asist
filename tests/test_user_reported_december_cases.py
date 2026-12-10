"""Regression tests for the product/title/price cases reported on 2026-12-10."""
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from telethon.tl import types

import appstate
import composer
import dedupbadge
import dedupmatch
import price_filter as pf
import producttitle
import sanitize
import smarttitle


def event(text, entities=()):
    return SimpleNamespace(message=text, raw_text=text, entities=list(entities), media=None)


class ReportedProductTitleCases(unittest.TestCase):
    def test_catalogue_title_beats_short_price_teaser(self):
        text = (
            "₺1.627 — Gürültü Önleyici Mikrofon, PC, PS5, PS4, Switch, Xbox\n"
            "👉 Ürün Linki 👈\n"
            "📦 SteelSeries Arctis Nova 1 – Multi-Platform Gaming Kulaklık – Hi-Fi Sürücü – "
            "360° Surround Ses – AirWeave Memory Foam Kulak Yastıkları – Gürültü Önleyici "
            "Mikrofon, PC, PS5, PS4, Switch, Xbox – Beyaz\n"
            "💰 1.627,67 TL"
        )
        title = producttitle._search_query(event(text))
        self.assertTrue(title.startswith("SteelSeries Arctis Nova 1"), title)

    def test_linked_product_name_without_model_code_is_accepted(self):
        name = "Sony Pulse Elite Midnight Black Wireless Headset (Bilkom Garantili)"
        text = "₺5.459 — Ürün orijinal ambalajında gönderilir.\n👉 Ürün Linki 👈\n" + name
        entity = types.MessageEntityTextUrl(
            offset=sanitize.utf16_length(text[:text.index(name)]),
            length=sanitize.utf16_length(name),
            url="https://www.amazon.com.tr/dp/B0EXAMPLE",
        )
        self.assertEqual(producttitle.linked_product_title(event(text, [entity])), name)

    def test_packaging_status_is_not_a_product_title(self):
        self.assertEqual(pf.extract_title("📦 Ürün orijinal ambalajında gönderilir."), "")

    def test_duplicate_plain_product_title_is_removed_from_quote_when_enabled(self):
        name = "Kodak Pixpro 4Kvr360 Aksiyon Kamerası"
        text = (
            "₺16.872 — Kodak Pixpro 4Kvr360 Aksiyon Kamerası\n"
            "👉 Ürün Linki 👈\n"
            + name + "\n🏷 16872.08 TL\n| 🛍 Amazon"
        )
        with patch.object(appstate, "SMART_HEADER", True), \
             patch.object(appstate, "CLEAN_QUOTE_DUPLICATES", True):
            result = composer.compose_message(event(text), source_name="Fırsatlar")
        self.assertNotIn(name, result["body"])


class ReportedPriceCases(unittest.TestCase):
    def test_explicit_multi_buy_prices_are_selected_from_message_not_calculated(self):
        cases = [
            ("MAMAAURA Yatıştırıcı Bebek Masaj Yağı - Baby Sweet Dreams Oil 100 Ml",
             "381,47", "2 Al 1 Öde İle: 190,74", 190.74),
            ("MAMAAURA Pişik Önleyici Krem - Baby Diaper Cream 100 Ml",
             "341,78", "2 Al 1 Öde İle: 170,89", 170.89),
            ("Uni Baby Newborn & Premature Islak Mendil 3x40",
             "261,05", "3 Al 2 Öde İle: 174,03", 174.03),
        ]
        for title, base, offer, expected in cases:
            with self.subTest(title=title):
                info = pf.extract_price(f"{title}\n💰 Fiyat: {base} TL\n🎁 {offer} TL")
                self.assertEqual(info.value, expected)
                self.assertEqual(info.reason, "multi_unit")

    def test_adilette_explicit_basket_price_with_quantity_is_selected(self):
        text = (
            "adidas ADILETTE PLATFORM Sandalet Kadın\n"
            "💰 Fiyat: 1.781 TL\n"
            "🎁 Sepette %25 İndirim İle: 1.335,75 TL (2 Adet Alımda)\n"
            "🛍 Amazon"
        )
        info = pf.extract_price(text)
        self.assertEqual(info.value, 1335.75)
        self.assertEqual(info.reason, "discounted")


class ReportedCouponDedupCase(unittest.TestCase):
    def test_isolated_coupon_code_is_part_of_coupon_identity(self):
        first = (
            "Alışverişe başla\n"
            "Hepsiburada'da 300 TL'ye 50 TL indirim kodu\n"
            "🎟 GÜNO50\n"
            "Tüm aktif kodlar: tazefirsat.com/indirim-kodlari"
        )
        second = first.replace("GÜNO50", "GÜNO51")
        self.assertEqual(producttitle._coupon_codes(first), ["GÜNO50"])
        first_identity = smarttitle.smart_dedup_title(event(first))
        second_identity = smarttitle.smart_dedup_title(event(second))
        self.assertNotEqual(dedupbadge.dedup_key(first_identity),
                            dedupbadge.dedup_key(second_identity))
        self.assertFalse(dedupmatch.titles_match_product(
            first_identity, "Hepsiburada Kablosuz Kulaklık Model X200"
        ))


if __name__ == "__main__":
    unittest.main()
