"""Kasım 2026 (4. parti) kullanıcı bildirimleri: alıntıdaki ad satırı + birleşme.

Kaynak metinler kullanıcının ilettiği gerçek iletilerdir (7 ayrı gönderi;
DJI ve Koorui arasındaki ``VE`` sadece ayırıcıdır, çift birleştirilmemiştir).
Ortak belirti 3. partiyle aynı görünse de **kök nedenler farklıdır**; bu
dosya her birini ayrı sınıfta kilitler.

1. **Koorui** — adın kaynağı FİYAT ÖNEKLİ satırdır
   (``⚡ 2.997 TL - Koorui …``). ``_strip_price_prefix`` olmadan hiçbir aday
   "ad" sayılmıyordu; iki fiyatlı aday arasında mükerrer olan (üst satır
   OLMAYAN) seçilir. Fiyat satırları ``quotes.py`` tarafından korunur.

2. **Jacobs** — üst satır tavanda KESİLİYOR (``… Kapsül Kahve 18``); alıntıdaki
   tam ad 18'den sonra ``Adet`` taşır. Toleranslı önek eşleşmesi + fiyat
   önekli kaynak satırı (idx 0) bunu bulur.

3. **USPA** — üst satır ``₺519 — indirimi USPA500 koduyla`` kupon başlığıdır;
   gerçek ad alıntıdaki uzun satırdır. Kupon başlığı kuralı ``kod…`` ile
   BAŞLAYAN koşul satırlarını elemez (onlar tekrar anahtarıdır).

4. **ASUS** — neden alıntıdaki ad kaldırılamıyordu: kaynak satırı uzun ad
   taşıyor ve başlık tavanda KESİLMİYOR (``… Anakart`` vs ``… Anakart | Intel
   H810 …``) → ``_line_tokens_match_title`` tam kelime öneki eşleşmesi
   gerektiriyordu, ``|`` sonrası farklı sözler nedeniyle tutmuyordu. Toleranslı
   önek + ``_title_pick_sources`` havuzu bunu çözer.

5. **Thrustmaster / Philips / DJI** — ``🛒 FIRSATI YAKALA`` / ``Fırsatlar
   (Sadece Paylaşım)`` kanal imzası başlık olmamalı; CTA sözleri (yakala) bu
   yüzden ``DEAL_WORDS`` içindedir, bare ``fırsat`` DEĞİL (``🔥 FIRSAT 🔥``
   korunur).

6. **Birleşme hatası (kök neden: başlık çöküşü)** — başlık kanal imzasına
   düşünce FARKLI ürünler ``dedup_offer_key`` = ``yakala`` altında aynı anahtara
   gelip tek bildirime birleşiyordu. Başlık düzeltildiği için artık 2 ayrı
   bildirim. ``dedupmatch.py`` DEĞİŞTİRİLMEDİ.
"""
from __future__ import annotations

import asyncio
import os
import re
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
import test_integration as ti  # noqa: E402

# ---------------------------------------------------------------------------
# Vaka metinleri (kullanıcının ilettiği biçim)
# ---------------------------------------------------------------------------

KOORUI = (
    '₺2.997 — Koorui E1512A 15.6" 60Hz Full HD IPS Type-C Mini HDMI Taşınabilir Monitör\n\n'
    '👉 Ürün Linki 👈\n\n'
    '⚡ 2.997 TL - Koorui E1512A 15.6" 60Hz Full HD IPS Type-C Mini HDMI Taşınabilir Monitör\n\n'
    '🚀 Fiyat her an değişebilir, kaçırma!\n\n'
    'İNDİRİM &amp; FIRSAT TR 🛍| Kampanya &amp; Sıcak Fırsatlar'
)
KOORUI_TITLE = 'Koorui E1512A 15.6" 60Hz Full HD IPS Type-C Mini HDMI Taşınabilir Monitör'

JACOBS = (
    "₺244 — Jacobs Origins Guatemala Intensity 7 Nespresso Uyumlu Kapsül Kahve 18\n\n"
    "👉 Ürün Linki 👈\n\n"
    "Jacobs Origins Guatemala Intensity 7 Nespresso Uyumlu Kapsül Kahve 18 Adet\n\n"
    "💰 ₺244,01\n\n"
    "🎁 4 al 3 öde ile (4 adet alımda)\n\n"
    "Fırsatlar (Sadece Paylaşım)"
)
JACOBS_TITLE = "Jacobs Origins Guatemala Intensity 7 Nespresso Uyumlu Kapsül Kahve 18 Adet"

USPA = (
    "₺519 — indirimi USPA500 koduyla\n\n"
    "👉 Ürün Linki 👈\n\n"
    "U.S. Polo Assn. Erkek Siyah Dik Yaka Regular Fit Fermuarlı Cepli Polar Hırka(Renkler Mevcut)\n\n"
    "🛍️Sepet indirimi➕USPA500 koduyla\n\n"
    "519 TL ye düşüyor\n\n"
    "🚀🚀Düştüğü en dip fiyat\n\n"
    "Fırsatlar (Sadece Önemli)"
)
USPA_TITLE = ("U.S. Polo Assn. Erkek Siyah Dik Yaka Regular Fit Fermuarlı Cepli Polar Hırka"
              "(Renkler Mevcut)")

ASUS = (
    "₺7.857 — ASUS PRO H810T-CSM Intel LGA1851 ITX Anakart\n\n"
    "👉 Ürün Linki 👈\n\n"
    "ASUS PRO H810T-CSM Intel LGA1851 ITX Anakart | Intel H810 LGA1851 DDR5 6400 DP HDMI "
    "M.2 USB3.2 Thin Mini ITX 1xGen5 M.2, LVDS Bağlantı, Control Center Express Lisansı!\n\n"
    "🏷️ 7857.29 TL\n\n"
    "| 🛍️ Amazon\n\n"
    "Fırsatlar (Sadece Paylaşım)"
)
ASUS_TITLE = "ASUS PRO H810T-CSM Intel LGA1851 ITX Anakart"

THRUSTMASTER = (
    "₺6.171 — YAKALA\n\n"
    "👉 Ürün Linki 👈\n\n"
    "Thrustmaster T.Flight Hotas One Microsoft Flight Simulator Edition - Xbox Series X|S "
    "ve PC İçin Resmi Lisanslı Uçuş Seti - En Çok Satan Başlangıç Seviyesi Joystick ve Gaz Kolu\n\n"
    "🏷️ 6171.54 TL\n\n"
    "| 🛍️ Amazon\n\n"
    "Fırsatlar (Sadece Paylaşım)"
)
THRUSTMASTER_TITLE = (
    "Thrustmaster T.Flight Hotas One Microsoft Flight Simulator Edition - Xbox Series X|S "
    "ve PC İçin Resmi Lisanslı Uçuş Seti - En Çok Satan Başlangıç Seviyesi Joystick ve Gaz Kolu"
)

PHILIPS = (
    "₺4.748 — Philips PerfectCare 6000 Serisi Buhar Kazanlı Ütü – Güçlü Buhar, Sıfır Yanık "
    "Garantisi, Kompakt Tasarım, SteamGlide Taban, 1,8 Lt Çıkarılabilir Su Haznesi, Mavi, "
    "PSG6042/20\n\n"
    "👉 Ürün Linki 👈\n\n"
    "📦 Philips PerfectCare 6000 Serisi Buhar Kazanlı Ütü | Güçlü Buhar, Sıfır Yanık "
    "Garantisi, Kompakt Tasarım, SteamGlide Taban, 1,8 Lt Çıkarılabilir Su Haznesi, Mavi, "
    "PSG6042/20\n\n"
    "💰 4.748,95 TL\n\n"
    "🔻 %52.00\n\n"
    "🔎 Google\n\n"
    "Amazon Platinum - Amazon İndirimleri - Depo Fırsatları"
)

DJI = (
    "₺17.499 — DJI Osmo Action 5 Pro Pack Standart: Spor Kamerası, Sensör 1/1.3 inç, Video "
    "4K/120 fps, Lens Takip, Stabilizasyon, 2 OLED Dokunmatik Ekran, Spor ve Vlog'lar…\n\n"
    "👉 Ürün Linki 👈\n\n"
    "⚡ DJI Osmo Action 5 Pro Pack Standart: Spor Kamerası, Sensör 1/1.3 inç, Video 4K/120 fps, "
    "Lens Takip, Stabilizasyon, 2 OLED Dokunmatik Ekran, Spor ve Vlog'lar için 4K Aksiyon Kamerası\n\n"
    "✅ 17.499 ₺\n\n"
    "📌 (30 günün en düşük fiyatı)\n\n"
    "🎯 %12 anlık indirim\n\n"
    "💥 Bu fiyat uzun sürmez!\n\n"
    "İNDİRİM &amp; FIRSAT TR 🛍| Kampanya &amp; Sıcak Fırsatlar"
)


def _message(text: str) -> SimpleNamespace:
    return SimpleNamespace(id=101, message=text, raw_text=text, entities=[],
                           media=None, reply_markup=None)


def _compose(text: str) -> str:
    with mock.patch.object(appstate, "SMART_HEADER", True), \
         mock.patch.object(appstate, "CLEAN_QUOTE_DUPLICATES", True):
        out = composer.compose_message(
            _message(text), link_kinds=confutil.link_kinds_for("smart", bot=True),
            message_link="https://t.me/k/1", source_name="Kaynak", has_keyboard=False)
    return out["body"]


# ---------------------------------------------------------------------------
# 1) Koorui — adın kaynağı fiyat önekli satırdır
# ---------------------------------------------------------------------------

class PricePrefixedNameLineTest(unittest.TestCase):
    def test_title_is_the_product_name(self):
        self.assertEqual(price_filter.extract_title(KOORUI), KOORUI_TITLE)

    def test_price_is_from_the_header(self):
        self.assertEqual(price_filter.extract_price(KOORUI).value, 2997.0)

    def test_price_prefixed_duplicate_line_is_the_source(self):
        # İki aday da (₺2.997 — … ve ⚡ 2.997 TL - …) fiyat önekini atınca addır.
        # Mükerrer olan üst satır OLMAYAN satırdır (idx 4).
        picked = price_filter.title_source_lines(KOORUI, title=KOORUI_TITLE)
        self.assertEqual([item[0] for item in picked], [4], picked)

    def test_duplicate_line_is_removed_from_the_body(self):
        body = _compose(KOORUI)
        self.assertNotIn("⚡", body, body)
        self.assertEqual(body.count(KOORUI_TITLE), 1, body)

    def test_price_line_with_a_different_amount_is_preserved(self):
        # Fiyat satırı yalnız TAŞIDIĞI tutar başka satırda da yazılıysa silinir.
        # ``💰 12.999 TL`` gibi tek taşıyıcı fiyat satırı korunur.
        text = "Telefon 12.999 TL\n\nTelefon\n\n💰 11.499 TL"
        out, _ = quotes.strip_quoted_detected_lines(text, [], "Telefon", (), "", ())
        self.assertIn("11.499", out, out)


# ---------------------------------------------------------------------------
# 2) Jacobs — üst satır kesik, tam ad "Adet" ile bitiyor
# ---------------------------------------------------------------------------

class TruncatedHeaderWithoutEllipsisTest(unittest.TestCase):
    def test_full_name_is_used_as_title(self):
        self.assertEqual(price_filter.extract_title(JACOBS), JACOBS_TITLE)

    def test_price_is_the_unit_price(self):
        self.assertEqual(price_filter.extract_price(JACOBS).value, 244.01)

    def test_full_name_line_is_the_source(self):
        # Üst satır kesik olduğu için TAM ad satırı (idx 4) kaynaktır; fiyat
        # önekli satır (idx 0) alıntıdan zaten silinmez.
        picked = price_filter.title_source_lines(JACOBS, title=JACOBS_TITLE)
        self.assertEqual([item[0] for item in picked], [4], picked)

    def test_body_keeps_one_copy_of_the_name(self):
        body = _compose(JACOBS)
        self.assertEqual(body.count("Jacobs Origins Guatemala"), 1, body)
        self.assertNotIn("Adet\n\n💰", body, "alıntıdaki tam ad satırı silinmeli")


# ---------------------------------------------------------------------------
# 3) USPA — kupon başlığı ürün adı değildir
# ---------------------------------------------------------------------------

class CouponHeadingIsNotATitleTest(unittest.TestCase):
    def test_title_is_the_real_product_line(self):
        self.assertEqual(price_filter.extract_title(USPA), USPA_TITLE)

    def test_coupon_condition_line_keeps_its_identity(self):
        # "KOD200 koduyla 3 adet alımda 250 TL" bir KOŞUL satırıdır; tekrar
        # anahtarı olarak işe yarar. Kupon BAŞLIĞI ise ("indirimi USPA500
        # koduyla") ürün adı değildir.
        self.assertFalse(price_filter.is_generic_title("KOD200 koduyla 3 adet alımda 250 TL"))
        self.assertTrue(price_filter.is_generic_title("indirimi USPA500 koduyla"))
        self.assertTrue(price_filter.is_generic_title("Sepet indirimi ➕ USPA500 koduyla"))

    def test_body_keeps_the_coupon_condition_and_the_price(self):
        # ``🛍️Sepet indirimi➕USPA500 koduyla`` kodu TAŞIYAN satırdır; kod
        # doğrulanmadıkça silinmez (kullanıcı şartı: tespit edilemeyen kod
        # silinmesin). Fiyat satırı (519 TL) de korunur.
        body = _compose(USPA)
        self.assertIn("USPA500", body, body)
        self.assertIn("519 TL", body, body)


# ---------------------------------------------------------------------------
# 4) ASUS — uzun ad satırı toleranslı önekle eşleşir
# ---------------------------------------------------------------------------

class LongNameLineIsNotACopyTest(unittest.TestCase):
    def test_title_is_not_truncated(self):
        self.assertEqual(price_filter.extract_title(ASUS), ASUS_TITLE)

    def test_pipe_suffix_does_not_hide_the_copy(self):
        picked = price_filter.title_source_lines(ASUS, title=ASUS_TITLE)
        self.assertEqual([item[0] for item in picked], [4], picked)

    def test_line_gate_rejects_another_product(self):
        # Tolerans tam kelime önekiyle sınırlı: başka ürünün satırı eşleşmez.
        line = ASUS.split("\n")[4]
        self.assertTrue(price_filter._line_tokens_match_title(
            line, ASUS_TITLE, prefix_only=True))
        self.assertFalse(price_filter._line_tokens_match_title(
            "Logitech G Pro Flight Yoke System", ASUS_TITLE, prefix_only=True))

    def test_body_keeps_one_copy_of_the_name(self):
        body = _compose(ASUS)
        self.assertEqual(body.count(ASUS_TITLE), 1, body)


# ---------------------------------------------------------------------------
# 5) Kanal imzası / CTA başlık olmamalı
# ---------------------------------------------------------------------------

class ChannelSignatureIsNotATitleTest(unittest.TestCase):
    def test_cta_headers_lose_but_real_names_win(self):
        # Uzun ad tavanda kısaltılır (``… Seviyesi…``); imza (``YAKALA``)
        # başlık OLMAMALI.
        title = price_filter.extract_title(THRUSTMASTER)
        self.assertTrue(title.startswith("Thrustmaster T.Flight Hotas One"), title)
        self.assertNotEqual(title.lower(), "yakala")
        self.assertTrue(price_filter.extract_title(PHILIPS).startswith(
            "Philips PerfectCare 6000 Serisi Buhar Kazanlı Ütü"))
        self.assertTrue(price_filter.extract_title(DJI).startswith("DJI Osmo Action 5 Pro Pack"))

    def test_bare_deal_word_is_not_banned_as_a_price_word(self):
        # ``fırsat`` FİYAT sözü değildir: yalnız ``yakala`` CTA'dır. (Başlık
        # seçimi ayrı bir konu; burada kural çöküşünü kilitliyoruz.)
        self.assertNotIn("FIRSAT", price_filter.DEAL_WORDS)
        self.assertIn("YAKALA", {word.upper() for word in price_filter.DEAL_WORDS})

    def test_signature_priced_posts_are_not_merged(self):
        # İki farklı ürün, aynı kanal imzasını taşısa da farklı anahtar üretir.
        a = price_filter.extract_title(THRUSTMASTER)
        b = price_filter.extract_title(THRUSTMASTER.replace(
            THRUSTMASTER_TITLE, "Logitech G Pro Flight Yoke System PC Uçuş Simülatörü"))
        self.assertNotEqual(a, b)
        self.assertNotIn("yakala", a.lower())


# ---------------------------------------------------------------------------
# 5b) Varyant notu kuralı gerçek ürün adlarını ELEMEZ
# ---------------------------------------------------------------------------

class VariantRuleKeepsRealProductNamesTest(unittest.TestCase):
    """``_VARIANT_NOTE_RE`` yalnız TÜMÜYLE bildirim olan kısa satırı eler.

    Risk: ``renk … seçenek`` alternatifi satırın herhangi bir yerinde
    eşleşirse, renk/varyant bilgisini adında taşıyan gerçek ürünler ve "var"
    ile biten kısa ürün adları yanlışlıkla generic sayılır.

    Bildirim satırlarının elenmesi ``test_reported_november_2026_batch3``
    içinde zaten kilitli; burada yalnız YENİ korunan ürün adları var.
    """

    def test_real_names_with_colour_variant_words_survive(self):
        for line in ("Kulaklık Siyah Renk Seçenekleri",
                     "Bluetooth Kulaklık Renk Seçenekli",
                     "RGB Renk Seçenekli Mekanik Klavye",
                     "Tüm Renkler Mevcut Baskı"):
            with self.subTest(line=line):
                self.assertFalse(price_filter.is_generic_title(line))

    def test_short_names_ending_with_var_survive(self):
        for line in ("Şarj Kablosu Var", "Kargo Ücretsiz Var",
                     "Araç İçin Telefon Tutucu Var"):
            with self.subTest(line=line):
                self.assertFalse(price_filter.is_generic_title(line))


# ---------------------------------------------------------------------------
# 5c) Fiyatlı satır ancak ÜRÜN KİMLİĞİ aynıysa silinir
# ---------------------------------------------------------------------------

class PriceIsCarriedRequiresProductIdentityTest(unittest.TestCase):
    """Aynı tutarı taşıyan BAŞKA ürün, fiyatlı satırı sildiremez.

    Risk: ``_price_is_carried`` tek ortak sözle ("xiaomi", "pro") yetinirse
    aynı fiyatlı farklı ürün satırı mükerrer sanılıp alıntıdan çıkarılır.
    """

    def _carried(self, text: str, title: str, index: int = 0) -> bool:
        match = list(re.finditer(r"[^\n]+", text))[index]
        return quotes._price_is_carried(
            text, match, quotes._title_words(price_filter._strip_trailing_ellipsis(title)))

    def _removed(self, text: str, title: str) -> list[str]:
        out, _ = quotes.strip_quoted_detected_lines(text, [], title, (), "", ())
        return [line for line in text.split("\n")
                if line.strip() and line.strip() not in out]

    def test_different_product_with_the_same_price_is_not_removed(self):
        removed = self._removed(
            "₺599 — Xiaomi Buds\n\nXiaomi Watch 5 599 TL", "Xiaomi Buds")
        self.assertEqual(removed, [], removed)

    def test_same_amount_alone_does_not_authorise_removal(self):
        # Tek ortak söz (marka) + aynı tutar yetmez.
        self.assertFalse(quotes._price_is_carried(
            "₺4.748 — Philips Ütü\n\nPhilips Lamba 4.748 TL",
            re.match(r"[^\n]+", "₺4.748 — Philips Ütü"),
            quotes._title_words("Philips Ütü")))

    def test_true_duplicate_is_still_recognised(self):
        self.assertTrue(quotes._price_is_carried(
            '₺2.997 — Koorui E1512A Monitör\n\n⚡ 2.997 TL - Koorui E1512A Monitör',
            re.match(r"[^\n]+", '₺2.997 — Koorui E1512A Monitör'),
            quotes._title_words('Koorui E1512A Monitör')))

    def test_single_carrier_price_line_is_never_removed(self):
        # Fiyatı BAŞKA hiçbir satırda yazmayan tutar satırı korunur.
        removed = self._removed("Telefon\n\nTelefon\n\n💰 11.499 TL", "Telefon")
        self.assertFalse(any("11.499" in line for line in removed), removed)

    # --- SINIR: tek kelimelik ürün adı -------------------------------
    def test_single_word_name_duplicate_is_recognised(self):
        self.assertTrue(self._carried("₺450 — Kettle\n\nKettle 450 TL", "Kettle"))

    def test_single_word_name_does_not_authorise_another_product(self):
        # "Kettle" tek sözü "Kettle Pro Max" / "Bosch Kettle"ı kapsıyor
        # görünür; alt küme yetmez, model/marka eki olmamalı.
        for other in ("Kettle Pro Max 450 TL", "Bosch Kettle 450 TL"):
            with self.subTest(other=other):
                self.assertFalse(self._carried(f"₺450 — Kettle\n\n{other}", "Kettle"))

    # --- SINIR: aynı marka / ortak söz, farklı ürün -------------------
    def test_same_brand_different_model_is_not_a_duplicate(self):
        cases = [
            ("₺599 — Xiaomi Buds\n\nXiaomi Buds 5 Pro 599 TL", "Xiaomi Buds"),
            ("₺599 — Xiaomi Buds\n\nXiaomi Buds 5 599 TL", "Xiaomi Buds"),
            ("₺599 — Xiaomi Buds\n\nXiaomi Buds 4 599 TL", "Xiaomi Buds"),
            ("₺4.748 — Philips Ütü\n\nPhilips Lamba 4.748 TL", "Philips Ütü"),
            ("₺12.999 — iPhone 15\n\niPhone 16 12.999 TL", "iPhone 15"),
            ("₺6.999 — TV\n\nTV Box 6.999 TL", "TV"),
        ]
        for text, title in cases:
            with self.subTest(title=title, text=text.split("\n\n")[1]):
                self.assertFalse(self._carried(text, title))

    def test_model_number_is_part_of_the_identity(self):
        # ``Buds 5``teki 5 model numarasıdır (tutar değil): kimliğe katılır.
        self.assertEqual(quotes._product_words("Xiaomi Buds 5 599 TL"),
                         {"xiaomi", "buds", "5"})
        self.assertEqual(quotes._product_words("₺599 — Xiaomi Buds 5"),
                         {"xiaomi", "buds", "5"})

    def test_different_model_line_is_not_removed_from_the_quote(self):
        for other in ("Xiaomi Buds 5 599 TL", "Xiaomi Watch 5 599 TL",
                      "Kettle Pro Max 450 TL"):
            with self.subTest(other=other):
                removed = self._removed(
                    f"Xiaomi Buds\n\n👉 Ürün Linki 👈\n\n{other}\n\n💰 599 TL",
                    "Xiaomi Buds")
                self.assertFalse(any(other in line for line in removed), removed)


# ---------------------------------------------------------------------------
# 6) Uçtan uca: birleşme YOK, 7 gönderi ayrı ayrı teslim edilir
# ---------------------------------------------------------------------------

class SameSignatureDoesNotMergeTest(ti.MainHarness, unittest.TestCase):
    """Kök neden: başlık kanal imzasına çökünce ``dedup_offer_key`` aynı oluyordu."""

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

    def _send(self, text: str, message_id: int):
        # Aynı ``sender_id`` ile arka arkaya olay: sender_id mesaj kimliği gibi
        # kullanılıyor; çakışırsa ikinci olay yok sayılır.
        asyncio.run(self.client.handlers[1][1](
            ti.FakeEvent(self.source_id, 77, text, message_id=message_id, media=False)))

    def test_two_products_with_the_same_cta_header_are_not_merged(self):
        self._send(THRUSTMASTER, 1)
        self._send(THRUSTMASTER.replace(
            THRUSTMASTER_TITLE, "Logitech G Pro Flight Yoke System PC Uçuş Simülatörü"), 2)
        self.assertEqual(len(self.client.delivered), 2, "farklı ürünler birleşmemeli")
        self.assertEqual(appstate.STATS["deduped"], 0)
        self.assertEqual(len(appstate.DEDUP_CACHE), 2)

    def test_all_seven_reported_posts_are_delivered(self):
        posts = [THRUSTMASTER, PHILIPS, JACOBS, USPA, DJI, KOORUI, ASUS]
        for index, text in enumerate(posts, start=1):
            self._send(text, index)
        self.assertEqual(len(self.client.delivered), 7, "7 gönderi = 7 bildirim")
        self.assertEqual(appstate.STATS["deduped"], 0)


if __name__ == "__main__":
    unittest.main()
