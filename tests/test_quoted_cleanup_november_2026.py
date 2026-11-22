"""Kasım 2026 — kullanıcının bildirdiği ALINTI temizliği hataları (4 vaka).

Her vaka AYRI kök nedene sahiptir ve yalnız kendi dar kuralıyla çözülür;
mevcut doğru tespitler bozulmaz (``test_reported_november_2026_regressions``
dosyasındaki alıntı temizliği testleri aynen geçer).

1. **Tapo C200 (Amazon)** — ürün adı DOĞRU tespit edildi ama alıntıdan
   silinmedi. Kök neden: kaynak, adı üst satıra sığdırmak için kırpar
   (``… Bebek Ağlaması…``) ve alıntıdaki TAM ad satırını ``⚡`` emojisiyle
   başlatır. Eski kural birebir eşitlik aradığı için ne uzun satırı ne de
   kırpılmış hâlini tanıyordu. Çözüm: ``title_source_line(..., title=...)``
   artık üst satırdaki adın kaynağını (emoji/kırpma farkını tolere ederek)
   bulur; ``quoted_detected_line_spans`` o satırı siler.
2. **Ürün linki satırı** — ``👉 Ürün Linki 👈`` gibi CTA/placeholder satırı
   ürün adı taşımaz; adres bildirimin ``👉 Ürün Linki 👈`` satırına gömülü
   olarak ya da bot klavyesinde taşınıyorsa alıntıdan silinir. Tek taşıyıcı
   ise korunur.
3. **Selpak Extra Kağıt Havlu (Amazon Platinum)** — ad TAM tespit edildiği
   hâlde alıntıda kalıyordu. Kök neden: ``📦`` emojisi + kanalın kendi imza
   satırı (``Amazon Platinum - …``) ikinci bir "ürün adı" gibi görünüp hedefi
   belirsizleştiriyordu. Çözüm: ``source_name`` geçirilir (kanal imzası hedef
   sayılmaz) ve emoji/kırpma toleransı uygulanır.
4. **Genel kural** — ürün adında OLMADIĞI sürece ``tanıtım``/``reklam``/
   ``işbirliği``/``sağlandı … içerebilir`` satırı alıntıda kalmaz. Alıntıda
   mesaj kalmazsa alıntı (Blockquote) hiç kurulmaz; yalnız ürün adı satırı
   çıkıp alıntı boşalıyorsa eski güvence korunur (hiçbir satır silinmez).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import appstate  # noqa: E402
import composer  # noqa: E402
import confutil  # noqa: E402
import price_filter  # noqa: E402
import quotes  # noqa: E402
import sanitize  # noqa: E402
from telethon.tl import types  # noqa: E402

DWARF = "Tapo C200, 1080P Full HD, Hareket Tespit ve Takibi"  # başlık kısaltması
FULL_NAME = (
    "Tapo C200, 1080P Full HD, Hareket Tespit ve Takibi, 360°, 9m Gece Görüşü, "
    "Çift Yönlü Sesli İletişim, Sesli Alarm, Bulut/Yerel Depolama, "
    "Bebek Ağlaması Tespiti, İç Mekan Wi-Fi Güvenlik Kamerası"
)
CLIPPED = FULL_NAME[:159].rsplit(" ", 1)[0] + "…"
TAPO = (
    f"₺899 — {CLIPPED}\n\n"
    "👉 Ürün Linki 👈\n\n"
    f"⚡ {FULL_NAME}\n\n"
    "💰 Fiyat : 899 TL\n\n"
    "🗓️ 365 Günün En Düşük Fiyatı\n\n"
    "🏪 Onaylı satıcı Amazon ✅\n\n"
    "💥 Bu fiyat uzun sürmez!\n\n"
    "👇👇 Aşağıdaki butona tıkla, fırsatı kaçırma! 👇👇"
)
SELPAK = (
    "₺117 — Selpak Extra Kağıt Havlu Yağ Emici 8'li\n\n"
    "👉 Ürün Linki 👈\n\n"
    "📦 Selpak Extra Kağıt Havlu Yağ Emici 8'li\n\n"
    "💰 117,22 TL\n\n"
    "🔻 %41.10\n\n"
    "🔎 Google\n\n"
    "📢 @amazonplatinum #tanıtım\n\n"
    "ℹ️ Amazon tarafından sağlandı içerik / içerebilir\n\n"
    "Amazon Platinum - Amazon İndirimleri - Depo Fırsatları"
)
PLATINUM = "Amazon Platinum - Amazon İndirimleri - Depo Fırsatları"


def _message(text: str, entities=None) -> SimpleNamespace:
    return SimpleNamespace(id=101, message=text, raw_text=text, entities=list(entities or []),
                           media=None, reply_markup=None)


def _compose(text: str, *, clean: bool = True, entities=None,
             source_name: str = "Kaynak", has_keyboard: bool = True) -> dict:
    with mock.patch.object(appstate, "SMART_HEADER", True), \
         mock.patch.object(appstate, "CLEAN_QUOTE_DUPLICATES", clean):
        return composer.compose_message(
            _message(text, entities),
            link_kinds=confutil.link_kinds_for("smart", bot=has_keyboard),
            message_link="https://t.me/kaynak/101",
            source_name=source_name,
            has_keyboard=has_keyboard,
        )


def _text_link(offset: int, length: int, url: str) -> types.MessageEntityTextUrl:
    return types.MessageEntityTextUrl(offset=offset, length=length, url=url)


class TapoTruncatedTitleTest(unittest.TestCase):
    """1) Üst satır kırpılmış olsa da alıntıdaki TAM ad satırı silinir."""

    def test_title_source_line_tolerates_emoji_and_clipping(self):
        title = price_filter.extract_title(TAPO)
        self.assertTrue(title)
        picked = price_filter.title_source_line(TAPO, title=title, source_name=PLATINUM)
        self.assertIsNotNone(picked)
        self.assertIn("İç Mekan Wi-Fi Güvenlik Kamerası", picked[1],
                      "alıntıdaki TAM ad satırı hedef olmalı")

    def test_full_name_line_is_removed_from_the_quote(self):
        composed = _compose(TAPO, source_name=PLATINUM)
        self.assertNotIn(FULL_NAME, composed["body"],
                         "üst satırda zaten yazan ürün adı alıntıda tekrar etmemeli")
        self.assertIn("💰 Fiyat : 899 TL", composed["body"], "fiyat satırı korunur")

    def test_headers_and_other_detections_do_not_change(self):
        """Silme YALNIZ görünen alıntıyı kısar: üst satır, fiyat ve link eki aynı kalır."""
        before = _compose(TAPO, clean=False, source_name=PLATINUM)
        after = _compose(TAPO, source_name=PLATINUM)
        self.assertEqual(after["header"], before["header"])
        self.assertTrue(after["header"].startswith("₺899 — Tapo C200"), repr(after["header"]))
        self.assertEqual(after["price"], before["price"])
        self.assertIn("899", after["text"].split("\n", 1)[0], "fiyat üst satırda kalır")
        kinds = [type(entity).__name__ for entity in after["entities"]]
        self.assertIn("MessageEntityBlockquote", kinds,
                      "alıntı boşalmadığı için blok alıntı sürer")

    def test_shortened_header_title_is_never_lost(self):
        """Üst satırdaki KIRPILMIŞ ad alıntıdan silinmez: tek taşıyıcısı o satır."""
        composed = _compose(TAPO, source_name=PLATINUM)
        self.assertIn(CLIPPED, composed["body"],
                      "fiyat/preamble taşıyan kırpılmış satır olduğu gibi kalır")


class ProductLinkLineTest(unittest.TestCase):
    """2) ``👉 Ürün Linki 👈`` satırı linkli olsa da alıntıdan çıkar."""

    def test_placeholder_line_is_removed_when_the_link_is_carried(self):
        text = f"Philips Airfryer XXL 6.2L\n\n👉 Ürün Linki 👈\n\n💰 12.299 TL"
        start = sanitize.utf16_length(text[:text.index("👉 Ürün Linki 👈")])
        entity = _text_link(start, sanitize.utf16_length("👉 Ürün Linki 👈"),
                            "https://www.amazon.com.tr/dp/B0X")
        composed = _compose(text, entities=[entity])
        self.assertNotIn("👉 Ürün Linki 👈", composed["body"])
        self.assertIn("👉 Ürün Linki 👈", composed["appendix"],
                      "adres ekin ürün satırında taşınmaya devam eder")

    def test_placeholder_line_stays_when_it_is_the_only_carrier(self):
        text = "Philips Airfryer XXL 6.2L\n\n👉 Ürün Linki 👈"
        start = sanitize.utf16_length(text[:text.index("👉 Ürün Linki 👈")])
        entity = _text_link(start, sanitize.utf16_length("👉 Ürün Linki 👈"),
                            "https://www.amazon.com.tr/dp/B0X")
        with mock.patch.object(appstate, "SMART_HEADER", True), \
             mock.patch.object(appstate, "CLEAN_QUOTE_DUPLICATES", True):
            composed = composer.compose_message(
                _message(text, [entity]), link_kinds=(), source_name="Kaynak",
            )
        self.assertIn("👉 Ürün Linki 👈", composed["body"],
                      "adres başka yerde taşınmıyorsa alıntıdaki satır silinmez")

    def test_cta_line_without_link_is_removed(self):
        text = "Philips Airfryer XXL 6.2L\n\n🔗 FIRSATA GİT!\n\n💰 12.299 TL"
        composed = _compose(text)
        self.assertNotIn("FIRSATA GİT", composed["body"])

    def test_product_names_containing_cta_words_are_kept(self):
        text = "Tapo C200 Ürün Kılıfı Su Geçirmez\n\n💰 249 TL"
        composed = _compose(text)
        self.assertIn("Tapo C200 Ürün Kılıfı Su Geçirmez", composed["body"],
                      "ürün adı CTA sözü taşıyorsa satır CTA sanılıp silinmez")


class SelpakChannelSignatureTest(unittest.TestCase):
    """3) Selpak: ``📦`` emojisi ve kanal imzası doğru satırı silmeyi engellemez."""

    def test_title_source_ignores_the_channel_signature(self):
        title = price_filter.extract_title(SELPAK)
        self.assertEqual(title, "Selpak Extra Kağıt Havlu Yağ Emici 8'li")
        picked = price_filter.title_source_line(SELPAK, title=title, source_name=PLATINUM)
        self.assertIsNotNone(picked)
        self.assertEqual(picked[1], "📦 Selpak Extra Kağıt Havlu Yağ Emici 8'li")

    def test_product_line_is_removed_and_signature_stays(self):
        composed = _compose(SELPAK, source_name=PLATINUM)
        self.assertNotIn("📦 Selpak Extra Kağıt Havlu Yağ Emici 8'li", composed["body"])
        self.assertIn(PLATINUM, composed["body"],
                      "kanal imzası satırı silinmez (ürün adı/CTA/tanıtım değil)")

    def test_promotional_template_lines_are_removed(self):
        composed = _compose(SELPAK, source_name=PLATINUM)
        self.assertNotIn("#tanıtım", composed["body"])
        self.assertNotIn("sağlandı", composed["body"])
        self.assertNotIn("👉 Ürün Linki 👈", composed["body"])
        self.assertIn("💰 117,22 TL", composed["body"], "fiyat korunur")

    def test_price_line_and_header_stay(self):
        before = _compose(SELPAK, clean=False, source_name=PLATINUM)
        after = _compose(SELPAK, source_name=PLATINUM)
        self.assertEqual(after["header"], before["header"])
        self.assertEqual(after["header"], "₺117 — Selpak Extra Kağıt Havlu Yağ Emici 8'li")


class PromotionalLineTest(unittest.TestCase):
    """4) ``tanıtım`` ürün adının parçası değilse alıntıdan çıkar."""

    def test_promo_word_line_is_removed(self):
        text = "Yastık Kılıfı 2'li Set\n\n💰 149 TL\n\n#tanıtım #reklam"
        composed = _compose(text)
        self.assertNotIn("#tanıtım", composed["body"])
        self.assertIn("💰 149 TL", composed["body"])

    def test_promo_word_inside_the_product_name_stays(self):
        text = "Tanıtım Standı Ahşap Kaide\n\n💰 149 TL\n\n#tanıtım"
        composed = _compose(text)
        self.assertIn("Tanıtım Standı Ahşap Kaide", composed["body"],
                      "tanıtım ürün adının parçasıysa alıntıdan silinmez")

    def test_tanitim_word_line_is_removed_without_a_hash(self):
        text = "Yastık Kılıfı 2'li Set\n\n💰 149 TL\n\nTanıtım"
        composed = _compose(text)
        self.assertNotIn("\nTanıtım\n", "\n" + composed["body"] + "\n")

    def test_empty_quote_is_dropped_entirely(self):
        # "#tanıtım" zaten güvenlik temizliğinde düşer; "Tanıtım" sözü gövdede
        # kalır ve alıntıyı boşaltan satır odur.
        text = "Yastık Kılıfı 2'li Set\n\n🛍️ Amazon Tanıtım"
        composed = _compose(text)
        self.assertEqual(composed["body"], "")
        self.assertNotIn("Blockquote",
                         [type(entity).__name__ for entity in composed["entities"]])
        self.assertIn("Yastık Kılıfı 2'li Set", composed["text"],
                      "üst satır yine de yazılır")

    def test_single_title_line_quote_is_never_emptied(self):
        """Eski güvence: yalnız adı taşıyan tek satırlık alıntı silinmez."""
        text = "Dyson V8 Origin Kablosuz Süpürge"
        composed = _compose(text)
        self.assertEqual(composed["body"], text)


class NoRegressionOnUnrelatedLinesTest(unittest.TestCase):
    """Bu kurallar ürün anlatan/metadata olmayan satırlara dokunmaz."""

    def test_plain_body_without_promo_is_unchanged(self):
        text = "Roborock Q Revo\n\nSepette 17.999 TL\n\nKargo bedava"
        composed = _compose(text)
        # Ürün adı satırı zaten eskiden de üst satıra taşınıp alıntıdan çıkıyordu;
        # bu değişiklikle başka HİÇBİR satır kaybolmamalı.
        self.assertEqual(composed["body"], "Sepette 17.999 TL\n\nKargo bedava")

    def test_links_inside_the_body_are_untouched(self):
        text = "Philips Airfryer XXL 6.2L\n\n🛒 https://amazon.com.tr/dp/B0X"
        composed = _compose(text)
        self.assertIn("https://amazon.com.tr/dp/B0X", composed["body"])

    def test_coupon_code_detection_still_narrow(self):
        kozmoda = (
            "Hepsiburada Kozmetik kategorilerinde, 600 TL ve üzeri alışverişleriniz için "
            "150 TL indirim kodu:\n\nKOZMODA150\n\nKodu kullanmak için hemen tıklayın:\n"
            "👉 https://app.hb.biz/hlwb6jgdTQ2y\n\nTanıtım"
        )
        self.assertEqual(quotes.quoted_code_lines(kozmoda), {"KOZMODA150"})
        self.assertEqual(quotes.quoted_code_lines("TERTEMİZ75"), set())


if __name__ == "__main__":
    unittest.main()
