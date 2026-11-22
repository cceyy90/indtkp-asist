"""Kasım 2026 (3. parti) kullanıcı bildirimleri: alıntı temizliği + başlık + kapı.

Kaynak metinler kullanıcının ilettiği gerçek iletilerdir. Ortak belirti: üst
başlık satırındaki ürün adı ile alıntıdaki ad satırı AYNIYKEN o satır gövdede
kalıyor (mükerrer), ve fiyat üst satırda ``❓`` olarak çıkıyordu. Bu dosya
her kök nedeni ayrı bir sınıfta kilitler.

1. **Çiftçi / Philips / Razer / Einhell** — üst satır zaten fiyat + ad
   taşıyor (``₺138 — Çiftçi Nohut 1 Kg``); alıntıdaki aynı ad satırı
   kaldırılmalı, fiyat satırı KALMALI.

2. **Altınmarka kakao (S9 ve natürel)** — kaynak adı üst satırda eksik
   yazıyor (``S 20-22`` / ``Natürel -12``), ileti içindeki tam ad
   ``S9 %20-22`` / ``Natürel %10-12``. ``_title_looks_unstable`` + hoşgörülü
   ``_line_is_strict_product`` bu satırı bulur; fiyat ``multi_unit`` (2 adet
   alımda tanesi) olarak 294/228 seçilir.

3. **Koroplast / Cook çöp torbası, streç film** — üst satır tavanda kesilmiş
   (``… (1 x 40``); tam ad ile onarılır. ``Streci%100`` yapışık yüzde işareti
   yüzünden eski katı kural satırı reddediyordu.

4. **Rampage** — ``✅ Siyah Renk seçeneği var`` satırı ✅ bonusu (+4) aldığı
   için gerçek ürün adını geçiyordu. Varyant notu artık genel başlık sayılır.

5. **Ürün linki yoksa iletme** — ``ia ❓ / /ia / <kaynak adı>`` gibi yalnız
   kanal imzasından ibaret (link YOK, güvenli fiyat YOK, medya YOK) iletiler
   teslim edilmez; fiyatlı/başlıklı ya da görselli linksiz gönderiler eskisi
   gibi iletilir.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio  # noqa: E402
import os  # noqa: E402
from unittest import mock  # noqa: E402

import appstate  # noqa: E402
import composer  # noqa: E402
import listener  # noqa: E402
import price_filter  # noqa: E402
import test_integration as ti  # noqa: E402

# ---------------------------------------------------------------------------
# Vaka metinleri (kullanıcının ilettiği biçim)
# ---------------------------------------------------------------------------

CIFTCI = (
    "₺138 — Çiftçi Nohut 1 Kg\n\n👉 Ürün Linki 👈\n\n🏷️ 138.10 TL\n\n"
    "🛒 FIRSATI YAKALA\n\n| 🛍️ Amazon\n\n"
    "📌 2 kere paylaşıldı: Fırsatlar (Sadece Paylaşım) · tek grup"
)
PHILIPS = (
    "₺2.689 — Philips Baristina Süt Köpürtücü - Sütü Mükemmel Bir Şekilde Köpürtür. "
    "Sıcak ve Soğuk. Süt ve Süt Alternatifleri. Temizlemesi Kolay. Philips Baristina "
    "Espresso Makineleri İçin. Süt Beyazı (BAR311/00)\n\n👉 Ürün Linki 👈\n\n"
    "🏷️ 2689.99 TL\n\n🛒 FIRSATI YAKALA\n\n| 🛍️ Amazon\n\nFırsatlar (Sadece Paylaşım)"
)
ALTIN_KAKAO = (
    "₺294 — Altınmarka Teneke Kakao Tozu S 20-22 Yağ 250 gr Gluten İçermeyen Lezzetli "
    "Unlu Mamül\n\n👉 Ürün Linki 👈\n\n"
    "🛒 Altınmarka Teneke Kakao Tozu S9 %20-22 Yağ 250 gr Gluten İçermeyen Lezzetli Unlu Mamül\n\n"
    "🎯 344 TL / TADINDA100 koduyla 2 adet alımda tanesi 294 TL\n\n🏪 Satıcı Altınmarka\n\n"
    "⬆️ TADINDA100 kodu (400/100 TL) linkteki diğer ürünlerde de geçerli\n\n"
    "indirimalarmi Sıcak Fırsatlar"
)
KAKAO_NATUREL = (
    "₺228 — Altınmarka Teneke Kakao Tozu Natürel -12 Yağ 250 gr\n\n👉 Ürün Linki 👈\n\n"
    "🛒 Altınmarka Teneke Kakao Tozu Natürel %10-12 Yağ 250 gr\n\n"
    "🎯 278 TL / TADINDA100 koduyla 2 adet alımda tanesi 228 TL\n\n🏪 Satıcı Altınmarka\n\n"
    "⬆️ TADINDA100 kodu (400/100 TL) linkteki diğer ürünlerde de geçerli\n\n"
    "indirimalarmi Sıcak Fırsatlar"
)
RAMPAGE = (
    "₺999 — Siyah Renk seçeneği var\n\n👉 Ürün Linki 👈\n\n"
    "🚨 Rampage KM-RX7 FORTUNA V2 Gökkuşağı Aydınlatmalı USB Beyaz Gaming Combo Q "
    "Gaming Klavye + 12800 dpi Mouse\n\n🔻 999,00 TL\n\n✅ Siyah Renk seçeneği var\n\n"
    "🛒 Hepsiburada Link !\n\nFırsatlar (Sadece Paylaşım)"
)
KOROPLAST_COP = (
    "₺92 — Koroplast Orta Boy 40'lı Çöp Torbası 55x57 cm (1 x 40\n\n👉 Ürün Linki 👈\n\n"
    "Koroplast Orta Boy 40'lı Çöp Torbası 55x57 cm (1 x 40 Adet)\n\n💰 ₺92,44\n\n"
    "🎁 3 al 2 öde ile (3 adet alımda)\n\nFırsatlar (Sadece Paylaşım)"
)
KOROPLAST_STREC = (
    "₺102 — Koroplast Streç Film 30 cm x 25 mt, Şeffaf Gıda Saklama Streci Polietilen "
    "BPA İçermez, Koku Hapsi, Pratik Kullanım, Taze Kahvaltılık, Yemek, Meyve ve Sebze…\n\n"
    "👉 Ürün Linki 👈\n\n"
    "Koroplast Streç Film 30 cm x 25 mt, Şeffaf Gıda Saklama Streci%100 Polietilen BPA "
    "İçermez, Koku Hapsi, Pratik Kullanım, Taze Kahvaltılık, Yemek, Meyve ve Sebze "
    "Saklama, Kullan At Streç Film 25 mt\n\n💰 ₺102,88\n\n🎁 3 al 2 öde ile (3 adet alımda)\n\n"
    "Fırsatlar (Sadece Paylaşım)"
)
RAZER = (
    "₺4.160 — Razer BlackShark V3 X HyperSpeed - Kablosuz E-Spor Kulaklık - Ultra hafif "
    "270g - TriForce 50mm sürücü - Çıkarılabilir Mikrofon - Surround ses - HyperSpeed…\n\n"
    "👉 Ürün Linki 👈\n\n"
    "🛍️ Razer BlackShark V3 X HyperSpeed - Kablosuz E-Spor Kulaklık - Ultra hafif 270g - "
    "TriForce 50mm sürücü - Çıkarılabilir Mikrofon - Surround ses - HyperSpeed 2,4Ghz &amp; "
    "Bluetooth - PC/Mac | Siyah\n\n💰 Fiyat : 4379 TL\n\n🗓️ 30 Günün En Düşük Fiyatı\n\n"
    "♻️ İkinci El - Yeni Gibi : 4160 TL\n\n🏪 Satıcı : Nethouse\n\n"
    "📌 3 kere paylaşıldı: indirimalarmi Sıcak Fırsatlar | İNDİRİM &amp; FIRSAT TR 🛍| "
    "Kampanya &amp; Sıcak Fırsatlar | İndirim Fırsatları"
)
NO_LINK = "ia ❓\n\n/ia\n\nindirimalarmi Sıcak Fırsatlar"


def _message(text: str, *, media=None) -> SimpleNamespace:
    return SimpleNamespace(id=101, message=text, raw_text=text, entities=[],
                           media=media, reply_markup=None)


class HeaderPriceAndDuplicateNameLineTest(unittest.TestCase):
    """1) Üst satır fiyat+ad taşıyorsa alıntıdaki aynı ad satırı çıkar."""

    def test_ciftci_title_and_price(self):
        self.assertEqual(price_filter.extract_title(CIFTCI), "Çiftçi Nohut 1 Kg")
        self.assertEqual(price_filter.extract_price(CIFTCI).value, 138.1)
        self.assertEqual(
            price_filter.title_source_lines(CIFTCI, title="Çiftçi Nohut 1 Kg")[0][0], 0,
            "üst satır (fiyat — ad) kaynak olarak bulunmalı",
        )

    def test_philips_full_name_is_not_truncated(self):
        title = price_filter.extract_title(PHILIPS)
        self.assertTrue(title.startswith("Philips Baristina Süt Köpürtücü"))
        self.assertTrue(title.endswith("(BAR311/00)"), title)
        self.assertEqual(price_filter.extract_price(PHILIPS).value, 2689.99)

    def test_razer_condition_price_wins_over_list_price(self):
        # "İkinci El - Yeni Gibi : 4160 TL" ürünün gerçek (durum belirtilmiş) fiyatıdır.
        info = price_filter.extract_price(RAZER)
        self.assertEqual(info.value, 4160.0)
        self.assertEqual(price_filter.extract_title(RAZER).split(" - ")[0],
                         "Razer BlackShark V3 X HyperSpeed")

    def test_name_line_is_not_reported_as_source_satellite(self):
        # "🛒 FIRSATI YAKALA" CTA satırı tam adı taşımaz; kaynak yalnız üst satırdır.
        lines = price_filter.title_source_lines(CIFTCI, title="Çiftçi Nohut 1 Kg")
        self.assertEqual(len(lines), 1, lines)


class TruncatedHeaderNameRepairTest(unittest.TestCase):
    """3) Tavanda kesilen üst satır, ileti içindeki tam adla onarılır."""

    def test_closing_parenthesis_is_restored(self):
        title = price_filter.extract_title(KOROPLAST_COP)
        self.assertTrue(title.endswith("(1 x 40 Adet)"), title)

    def test_glued_percent_sign_is_tolerated(self):
        # Üst satır tavanda kesiliyor (``… Meyve ve Sebze…``) ama alıntıdaki
        # tam ad satırı — yapışık ``Streci%100`` sözüne rağmen — kaynak olarak
        # bulunuyor ve gövdeden çıkarılıyor.
        title = price_filter.extract_title(KOROPLAST_STREC)
        self.assertTrue(title.startswith("Koroplast Streç Film 30 cm x 25 mt"), title)
        picked = price_filter.title_source_lines(KOROPLAST_STREC, title=title)
        self.assertEqual([item[0] for item in picked], [4], picked)
        self.assertIn("Streci%100", picked[0][1])
        self.assertEqual(price_filter.extract_price(KOROPLAST_STREC).value, 102.88)

    def test_percent_is_kept_in_product_name_but_not_in_discount_banner(self):
        self.assertIn("%20-22", price_filter.extract_title(ALTIN_KAKAO))
        self.assertEqual(price_filter.extract_title("🔥 %50 indirim\nKalem Seti\n50 TL"),
                         "Kalem Seti")


class UnstableHeaderNameTest(unittest.TestCase):
    """2) Üst satır eksik/kararsızsa ileti içindeki tam ad başlık olur."""

    def test_streс_ceiling_and_open_parenthesis_signals_are_recognised(self):
        limit = 160
        ceiling = "Ürün " + "x" * (limit - 4)
        self.assertTrue(price_filter._title_looks_unstable(ceiling, ceiling, limit))
        self.assertTrue(price_filter._title_looks_unstable(
            "… (1 x 40 Adet)", "Koroplast 55x57 cm (1 x 40 Adet", limit),
            "kapanmamış parantez imzası")

    def test_short_ordinary_titles_are_not_unstable(self):
        for title in ("Ürün X", "iPhone 15", "Kalem Set 2. ürün", "Çiftçi Nohut 1 Kg"):
            with self.subTest(title=title):
                self.assertFalse(price_filter._title_looks_unstable(title, title, 160))

    def test_kakao_titles_come_from_the_full_name_line(self):
        self.assertIn("S9 %20-22", price_filter.extract_title(ALTIN_KAKAO))
        self.assertIn("%10-12", price_filter.extract_title(KAKAO_NATUREL))

    def test_kakao_multi_buy_unit_price_is_selected(self):
        self.assertEqual(price_filter.extract_price(ALTIN_KAKAO).value, 294.0)
        self.assertEqual(price_filter.extract_price(KAKAO_NATUREL).value, 228.0)


class VariantNoteIsNotATitleTest(unittest.TestCase):
    """4) "✅ Siyah Renk seçeneği var" ürün adı değildir."""

    def test_variant_note_is_generic(self):
        for line in ("Siyah Renk seçeneği var", "✅ Siyah Renk seçeneği var",
                     "Renk seçenekleri mevcut", "Diğer renkler için bakınız"):
            with self.subTest(line=line):
                self.assertTrue(price_filter.is_generic_title(line))

    def test_real_product_names_are_not_variant_notes(self):
        for line in ("Kapüşonlu Uzun Kollu Sweatshirt", "iPhone 15 128 GB Siyah",
                     "Renkli Kalem Seti 24 Adet"):
            with self.subTest(line=line):
                self.assertFalse(price_filter.is_generic_title(line))

    def test_rampage_title_is_the_real_product(self):
        title = price_filter.extract_title(RAMPAGE)
        self.assertTrue(title.startswith("Rampage KM-RX7 FORTUNA V2"), title)
        self.assertNotIn("seçeneği", title)

    def test_rampage_price_is_the_discounted_one(self):
        self.assertEqual(price_filter.extract_price(RAMPAGE).value, 999.0)


class NoProductLinkGateTest(unittest.TestCase):
    """5) Ürün linki + fiyatı olmayan içeriksiz ileti teslim edilmez."""

    def test_only_channel_signature_detects_the_empty_teaser(self):
        self.assertTrue(listener._only_channel_signature(NO_LINK))

    def test_messages_with_any_content_are_not_blocked(self):
        for text in ("Çay 5 TL", "çay 5 TL fırsat", "🔥", "", PHILIPS):
            with self.subTest(text=text[:20]):
                self.assertFalse(listener._only_channel_signature(text))

    def test_product_link_detection_ignores_search_and_image_urls(self):
        self.assertFalse(composer.has_product_link(_message(NO_LINK)))
        self.assertFalse(composer.has_product_link(
            _message("Ürün\nhttps://www.google.com/search?q=x")))
        self.assertFalse(composer.has_product_link(_message("Ürün\nhttps://x.com/a.jpg")))
        self.assertTrue(composer.has_product_link(
            _message("Ürün\nhttps://www.amazon.com.tr/dp/B0X")))


class NoProductLinkDeliveryEndToEndTest(ti.MainHarness, unittest.TestCase):
    """5b) Aynı kapı GERÇEK dinleyici yolunda da devrede (teslim yok)."""

    def setUp(self):
        ti.reset_state()
        ti.FakeClient.default_history = []
        path = self._write_config(source_chats=["@firsatz"], include_keywords=[],
                                 exclude_keywords=[])
        self.addCleanup(os.unlink, path)
        self.client = self._run_main(path)
        self.source_id = next(iter(appstate.SOURCE_IDS))

    def tearDown(self):
        ti.FakeClient.default_history = []
        ti.reset_state()

    def test_signature_only_message_is_not_delivered(self):
        asyncio.run(self.client.handlers[1][1](
            ti.FakeEvent(self.source_id, 7, NO_LINK, media=False)))
        self.assertEqual(self.client.delivered, [], "link/fiyat/medya yok → teslim yok")
        self.assertEqual(appstate.STATS["forwarded"], 0)
        self.assertEqual(appstate.STATS.get("no_product_link"), 1)

    def test_same_message_with_a_product_link_is_delivered(self):
        with_link = NO_LINK + "\n\nhttps://www.amazon.com.tr/dp/B0GOLDEN01"
        asyncio.run(self.client.handlers[1][1](
            ti.FakeEvent(self.source_id, 7, with_link, media=False)))
        self.assertEqual(len(self.client.delivered), 1, "link varsa eski davranış korunur")

    def test_message_with_a_price_is_delivered_even_without_a_link(self):
        asyncio.run(self.client.handlers[1][1](
            ti.FakeEvent(self.source_id, 7, "Çay 5 TL", media=False)))
        self.assertEqual(len(self.client.delivered), 1, "fiyatlı linksiz gönderi iletilir")

    def test_media_only_message_is_delivered(self):
        asyncio.run(self.client.handlers[1][1](
            ti.FakeEvent(self.source_id, 7, "", media=True)))
        self.assertEqual(len(self.client.delivered), 1, "afiş de bir fırsat olabilir")


if __name__ == "__main__":
    unittest.main()
