"""Kasım 2026 (2. parti) kullanıcı bildirimleri: üç vaka, üç AYRI kök neden.

Kaynak metinler kullanıcının ilettiği gerçek iletilerdir. Her vaka kendi dar
kuralıyla çözülür; komşu davranışlar (etiketli fiyat, çoklu alım, alıntıdaki
fiyat satırı, tek taşıyıcı link) ayrı testlerle "bozulmadı" diye kilitlenir.

1. **TeresonGümüş deodorant** — ``💰 Fiyat: 118.19 TL`` apaçıkken üst satır
   ``❓`` kalıyordu. Kök nedenler:

   * ``3 Al 2 Öde İle: 78.79 TL`` satırında kampanya ifadesinden sonra iki
     nokta var; eski ``\\d+\\s+al\\s+\\d+\\s+öde(?:\\s+ile)?\\s*$`` kalıbı iki
     noktayı görmediği için 78.79 "güçlü ürün fiyatı" sayılıyordu,
   * iki farklı güçlü tutar → ``ambiguous`` → ``low`` (``❓``),
   * ayrıca ayrı satırdaki ``multi_unit`` tutar toplamı gölgeleyebiliyordu.

   Çözüm: ``_BUY_PAY_BEFORE_RE`` ayraç toleransı + ayrı satırdaki etiketsiz
   çoklu alım tutarının toplamı gölgelememesi (``_extract_select_best``).

2. **DeFacto şort** — ad ve link doğru tespit edildi ama link satırın
   ÜZERİNDE (gizli hyperlink) olduğu için satır hiç silinmiyordu; üstelik
   ``⚽ DeFacto …`` kopyası yüzünden ``title_source_line`` belirsizlik
   görüyordu. Çözüm: ``title_source_lines`` (aynı adın birebir kopyalarını
   birlikte kabul eder) + "ad VE link kesinse satır çıkar" kuralı
   (``quoted_detected_line_spans``).

3. **Kärcher şampuanı** — ``📦 Kärcher Araç Şampuanı 5 l`` satırı ürün adı
   olarak bulunuyor ama silinmiyordu. Kök neden: ``_META_WORDS_RE`` içindeki
   ``puan`` sözcüğü **şampuanı** içinde eşleşiyordu (``şam-puan-ı``);
   ``_line_is_strict_product`` satırı metadata sanıp reddediyordu. Çözüm:
   sözcük sınırı (``(?<!\\w)puan``).

Ayrıca yeni istek: tespit edilen link/CTA satırları (``👉 Amazon'da incele``,
yalnız adres satırı) alıntıda kalmasın — adres ekte/klavyede taşınıyorsa.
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
import constants  # noqa: E402
import price_filter  # noqa: E402
import quotes  # noqa: E402
import sanitize  # noqa: E402
from telethon.tl import types  # noqa: E402

# ---------------------------------------------------------------------------
# 1) TeresonGümüş — fiyat satırı ve kampanya satırı
# ---------------------------------------------------------------------------

TERESON_NAME = "TeresonGümüş İyon Korumalı Krem Deodorant (40 ml)"
TERESON = (
    f"{TERESON_NAME}\n\n"
    "💰 Fiyat: 118.19 TL\n\n"
    "🎁 3 Al 2 Öde İle: 78.79 TL"
)

# ---------------------------------------------------------------------------
# 2) DeFacto — ad ve link AYNI satırda (gizli hyperlink)
# ---------------------------------------------------------------------------

DEFACTO_NAME = (
    "DeFacto Standart Fıt Nefes Alan Çabuk Kuruyan Kumaş Esnek Belli Cepli Şort H4144AX26AU"
)
DEFACTO_URL = "https://www.amazon.com.tr/dp/B0H4144AX26AU"
DEFACTO = (
    f"{DEFACTO_NAME}\n\n"
    "👉 Ürün Linki 👈\n\n"
    f"⚽ {DEFACTO_NAME}\n\n"
    "🏷️ 499,99 TL  →  389,99 TL   %22 İNDİRİM\n\n"
    "🏆 Son 365 günün en düşük fiyatı\n\n"
    "⏰ Amazon'a göre fırsat bitişi: 27.11.2026 23:55\n\n"
    "👉 Amazon'da incele\n\n"
    "⏳ 22.11.2026 13:14 itibarıyla geçerli · 📂 Tüm indirim kanalları"
)

# ---------------------------------------------------------------------------
# 3) Kärcher — çoklu paylaşım rozeti + ``📦`` ad satırı
# ---------------------------------------------------------------------------

KARCHER_NAME = "Kärcher Araç Şampuanı 5 l"
KARCHER = (
    f"{KARCHER_NAME}\n\n"
    "👉 Ürün Linki 👈\n\n"
    f"📦 {KARCHER_NAME}\n\n"
    "💰 454,30 TL\n\n"
    "🔻 %51.10 - Son 7 günün en düşük fiyatı\n\n"
    "🔎 Google\n\n"
    "📌 2 kere paylaşıldı: Amazon Platinum - Amazon İndirimleri - Depo Fırsatları | "
    "Fırsatlar (Sadece Paylaşım)"
)
PLATINUM = "Amazon Platinum - Amazon İndirimleri - Depo Fırsatları | Fırsatlar (Sadece Paylaşım)"


def _message(text: str, entities=None) -> SimpleNamespace:
    return SimpleNamespace(id=101, message=text, raw_text=text,
                           entities=list(entities or []), media=None, reply_markup=None)


def _compose(text_or_obj, *, clean: bool = True, entities=None,
             source_name: str = "Kaynak", has_keyboard: bool = True,
             link_kinds=None) -> dict:
    obj = text_or_obj if isinstance(text_or_obj, SimpleNamespace) else _message(text_or_obj, entities)
    with mock.patch.object(appstate, "SMART_HEADER", True), \
         mock.patch.object(appstate, "CLEAN_QUOTE_DUPLICATES", clean):
        return composer.compose_message(
            obj,
            link_kinds=(confutil.link_kinds_for("smart", bot=has_keyboard)
                        if link_kinds is None else link_kinds),
            message_link="https://t.me/kaynak/101",
            source_name=source_name,
            has_keyboard=has_keyboard,
        )


def _text_link(text: str, needle: str, url: str) -> types.MessageEntityTextUrl:
    start = text.index(needle)
    return types.MessageEntityTextUrl(
        offset=sanitize.utf16_length(text[:start]),
        length=sanitize.utf16_length(needle),
        url=url,
    )


class TeresonCampaignPriceTest(unittest.TestCase):
    """1) ``3 Al 2 Öde İle:`` iki noktası kampanya tutarını gizlemesin."""

    def test_campaign_amount_is_recognised_despite_the_colon(self):
        candidates = price_filter.find_candidates(TERESON)
        by_value = {c.value: c for c in candidates}
        self.assertEqual(by_value[78.79].role, "multi_unit")
        self.assertEqual(by_value[78.79].cls, "cond")
        self.assertFalse(by_value[78.79].strong)
        # Etiketli fiyat dokunulmadan kalır.
        self.assertEqual(by_value[118.19].role, "normal")
        self.assertEqual(by_value[118.19].cls, "price")
        self.assertTrue(by_value[118.19].strong)

    def test_colon_variants_are_all_recognised(self):
        for line in ("🎁 3 Al 2 Öde İle: 78.79 TL", "🎁 3 Al 2 Öde İle 78.79 TL",
                     "🎁 3 Al 2 Öde: 78.79 TL", "🎁 3 Al 2 Öde ile — 78.79 TL"):
            with self.subTest(line=line):
                cand = price_filter.find_candidates(line)[0]
                self.assertEqual(cand.role, "multi_unit", line)
                self.assertFalse(cand.strong, line)

    def test_explicitly_labelled_price_wins(self):
        info = price_filter.extract_price(TERESON)
        self.assertEqual((info.value, info.confidence, info.reason),
                         (118.19, "high", "normal"))

    def test_header_shows_the_price_not_a_question_mark(self):
        composed = _compose(TERESON, clean=False)
        self.assertEqual(composed["header"], f"₺118 — {TERESON_NAME}")
        self.assertNotIn("❓", composed["header"])
        self.assertEqual(composed["product_title"], TERESON_NAME)

    def test_locked_multi_buy_behaviours_are_unchanged(self):
        # Aynı satırdaki "toplam + birim" dökümü eskisi gibi birimi seçer.
        self.assertEqual(price_filter.extract_price("Fiyat : 189 TL / 2 al 1 öde ile 94 TL").value, 94)
        # "toplam" işaretli dökümde toplam kazanır.
        self.assertEqual(
            price_filter.extract_price("189 TL / 2 al 1 öde ile toplam 94 TL").value, 189)
        # Açık "tanesi/adedi" işareti ayrı satırda da toplamı gölgeler.
        ogx = "519 TL\nTakip Kuponu + GUZELLIK200 kodu ile (2 Adet Alımda) 1 adet 369 TL"
        self.assertEqual(price_filter.extract_price(ogx).value, 369)


class DefactoLinkedTitleTest(unittest.TestCase):
    """2) Ad + link kesinse alıntıdaki ad satırı VE link satırı çıkar."""

    def test_title_source_lines_accepts_identical_copies(self):
        title = price_filter.extract_title(DEFACTO)
        self.assertEqual(title, DEFACTO_NAME)
        picked = price_filter.title_source_lines(DEFACTO, title=title)
        self.assertEqual([item[1] for item in picked],
                         [DEFACTO_NAME, f"⚽ {DEFACTO_NAME}"],
                         "aynı adın iki birebir kopyası birlikte döner")
        # Tek-satır API'si belirsizlikte eskisi gibi None der (geriye dönük).
        self.assertIsNone(price_filter.title_source_line(DEFACTO, title=title))

    def test_distinct_product_lines_stay_ambiguous(self):
        two = "Pamuk Havlu\n100 TL\nCam Bardak\n200 TL"
        self.assertEqual(price_filter.title_source_lines(two, title="Pamuk Havlu"), [])

    def test_name_and_link_lines_are_removed_from_the_quote(self):
        entities = [
            _text_link(DEFACTO, "👉 Ürün Linki 👈", DEFACTO_URL),
            _text_link(DEFACTO, f"⚽ {DEFACTO_NAME}", DEFACTO_URL),
        ]
        composed = _compose(DEFACTO, entities=entities)
        body = composed["body"]
        self.assertNotIn(DEFACTO_NAME, body, "ad üst satırda zaten yazıyor")
        self.assertNotIn("👉 Ürün Linki 👈", body)
        self.assertNotIn("👉 Amazon'da incele", body, "tespit edilen CTA satırı çıkar")
        # Ürün adı/fiyat kararı ORİJİNAL metinden: hiçbir şey değişmedi.
        self.assertEqual(composed["header"], f"₺389 — {DEFACTO_NAME}")
        self.assertEqual(composed["price"], "₺389")
        # Adres yeni evinde: ``👉 Ürün Linki 👈`` satırı.
        self.assertIn(constants.PRODUCT_LINK_TEXT, composed["appendix"])
        # Fiyat satırı alıntıda kalır (doküman: "alıntıda fiyat kalır").
        self.assertIn("🏷️ 499,99 TL", body)

    def test_linked_title_line_stays_when_the_address_is_not_carried(self):
        entities = [_text_link(DEFACTO, f"⚽ {DEFACTO_NAME}", DEFACTO_URL)]
        composed = _compose(DEFACTO, entities=entities, link_kinds=(), has_keyboard=False)
        self.assertIn(f"⚽ {DEFACTO_NAME}", composed["body"],
                      "adresin tek taşıyıcısı olan satır silinmez")


class KarcherTitleWordBoundaryTest(unittest.TestCase):
    """3) ``şampuanı`` içindeki ``puan`` metadata sanılmasın."""

    def test_shampoo_lines_are_strict_products_again(self):
        self.assertTrue(price_filter._line_is_strict_product(
            f"📦 {KARCHER_NAME}", KARCHER_NAME))
        self.assertTrue(price_filter._line_is_strict_product(
            "Clear Şampuan 350 ml", "Clear Şampuan 350 ml"))

    def test_real_metadata_word_still_blocks(self):
        self.assertFalse(price_filter._line_is_strict_product(
            "Ürün 5 puan aldı", "Ürün 5 puan aldı"))
        self.assertFalse(price_filter._line_is_strict_product(
            "🏷️ 454 TL 4,8 puan", "454 TL 4,8 puan"))

    def test_badge_line_does_not_block_the_removal(self):
        title = price_filter.extract_title(KARCHER, (PLATINUM,))
        self.assertEqual(title, KARCHER_NAME)
        composed = _compose(KARCHER, source_name=PLATINUM)
        body = composed["body"]
        self.assertNotIn(f"📦 {KARCHER_NAME}", body, "ad satırı çıkar")
        self.assertNotIn(KARCHER_NAME, body)
        self.assertIn("💰 454,30 TL", body, "fiyat satırı alıntıda kalır")
        self.assertIn("📌 2 kere paylaşıldı", body,
                      "çoklu paylaşım rozeti alıntıda kalır (kullanıcı kuralı)")
        self.assertIn("🔎 Google", body, "kanalın arama/mağaza satırı korunur")

        before = _compose(KARCHER, clean=False, source_name=PLATINUM)
        self.assertEqual(composed["header"], before["header"])
        self.assertEqual(composed["header"], f"₺454 — {KARCHER_NAME}")
        self.assertEqual(composed["price"], before["price"])


class DetectedLinkLineTest(unittest.TestCase):
    """Yeni istek: tespit edilen link/CTA satırı alıntıda kalmasın."""

    def test_bare_url_line_is_removed_when_the_address_is_carried(self):
        text = "TCL 65C7K 4K Google TV\n\n🏷 29.999 TL\n\nhttps://www.amazon.com.tr/dp/B0X"
        composed = _compose(text)
        self.assertNotIn("https://www.amazon.com.tr/dp/B0X", composed["body"])
        self.assertIn(constants.PRODUCT_LINK_TEXT, composed["appendix"])

    def test_bare_url_line_stays_when_it_is_the_only_carrier(self):
        text = "Pamuk Havlu 30x40\n\n5.499 TL\n\nhttps://amzn.to/x"
        composed = _compose(text, link_kinds=(), has_keyboard=False)
        self.assertIn("https://amzn.to/x", composed["body"])

    def test_browse_cta_line_is_removed(self):
        for line in ("👉 Amazon'da incele", "🛒 Hepsiburada'da gör", "👉 Ürüne git"):
            with self.subTest(line=line):
                text = f"Philips Airfryer XXL 6.2L\n\n{line}\n\n💰 12.299 TL"
                composed = _compose(text, link_kinds=(), has_keyboard=False)
                self.assertNotIn(line, composed["body"])
                self.assertIn("💰 12.299 TL", composed["body"])

    def test_product_names_with_browse_words_are_kept(self):
        text = "Tapo C200 Ürün İnceleme Kılıfı Su Geçirmez\n\n💰 249 TL"
        composed = _compose(text)
        self.assertIn("Tapo C200 Ürün İnceleme Kılıfı Su Geçirmez", composed["body"])

    def test_price_line_with_a_cta_word_is_kept(self):
        text = "Philips Airfryer XXL 6.2L\n\n👉 İncele 12.299 TL"
        composed = _compose(text, link_kinds=(), has_keyboard=False)
        self.assertIn("12.299 TL", composed["body"])


class QuoteGuaranteesTest(unittest.TestCase):
    """Ortak güvenceler: boşalan alıntı, kimlik ve arama sorgusu değişmez."""

    def test_single_line_title_quote_is_not_emptied(self):
        text = "Kärcher Araç Şampuanı 5 l"
        composed = _compose(text)
        self.assertEqual(composed["body"], text)

    def test_header_and_price_do_not_depend_on_cleanup(self):
        for text, name in ((TERESON, TERESON_NAME), (DEFACTO, DEFACTO_NAME),
                           (KARCHER, KARCHER_NAME)):
            with self.subTest(name=name):
                before = _compose(text, clean=False, source_name=PLATINUM)
                after = _compose(text, clean=True, source_name=PLATINUM)
                self.assertEqual(after["header"], before["header"])
                self.assertEqual(after["price"], before["price"])
                self.assertEqual(after["product_title"], before["product_title"])

    def test_cleanup_can_be_disabled(self):
        composed = _compose(DEFACTO, clean=False)
        self.assertEqual(composed["body"], DEFACTO)

    def test_spans_are_stable_for_entities(self):
        """Silinen aralıklar karakter indeksidir; gizli link kendi etiketinde kalır."""
        text = "Ürün Adı Test 500 ml\n\n👉 Ürün Linki 👈\n\n💰 99 TL"
        entity = _text_link(text, "👉 Ürün Linki 👈", "https://amzn.to/x")
        cleaned, entities = quotes.strip_quoted_detected_lines(
            text, [entity], "Ürün Adı Test 500 ml", carried_urls=["https://amzn.to/x"])
        self.assertNotIn("👉 Ürün Linki 👈", cleaned)
        self.assertEqual([e.url for e in entities], [])


if __name__ == "__main__":
    unittest.main()
