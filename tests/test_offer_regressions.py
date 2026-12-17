"""Yeni kanal kalıpları: fiyat rolleri dedup'tan bağımsız sınanır."""
import unittest
import urllib.parse
from types import SimpleNamespace
from unittest.mock import patch

import composer
import appstate
import commandtext
import dedupbadge
import dedupmatch
import header
import producttitle
import searchbuttons
import smarttitle
import price_filter as pf


CASES = [
    ('OGX Biotin & Kolajen Dolgunlaştırıcı Sülfatsız Şampuan 385 ml + Saç Bakım Kremi 385 ml',
     '519 TL\nTakip Kuponu + GUZELLIK200 kodu ile (2 Adet Alımda) 1 adet 369 TL', 369, 'medium'),
    ('Bargello No.122 Kadın 210 ml Body Mist + No.384 Kadın 210 ml Body Mist',
     'GUZELLIK200 koduyla 3 adet alımda 250 TL', 250, 'low'),
    ('Uni Baby Uni Wipes Comfort Zeytinyağlı Islak Mendil 12X90 1080 Yaprak',
     '2 Adet Alımda 100₺ Kuponla Adedi 373₺', 373, 'medium'),
    ('Fropie Proteinli Granola - Yer Fıstıklı & Kinoa Patlaklı 240gr',
     'Fiyat : 189 TL / 2 al 1 öde ile 94 TL', 94, 'medium'),
    ('Busstier 25 Parça Tornavida Tamir Seti, Deri Cüzdan Kılıflı, Bilgisayar, Telefon ve Saat Tamir Kiti',
     'Fiyat: 179,00 TL\nKampanyalar 450TL seçili ürün satın aldığınızda %5 tasarruf edin\n'
     'KAMPANYA: 170,05 TL (3 adet) // 450TL seçili ürün satın aldığınızda %5 tasarruf edin', 179, 'high'),
    ('E-Garaj Tesla Model Y ile Uyumlu Bagaj Yazısı (TESLA) Gümüş',
     'Fiyat: 560,28 TL\nÖdeme esnasında %15 tutarında tasarruf edin\nKAMPANYA: 504,25 TL (2 adet)\n'
     '1000 TL seçili ürün satın aldığınızda %10 tasarruf edin', 560.28, 'high'),
]


class NewPricePatterns(unittest.TestCase):
    def test_new_examples_and_production_consumers(self):
        for title, offer, value, confidence in CASES:
            for currency in ['TL', '₺']:
                text = title + '\n\n' + offer.replace('TL', currency)
                with self.subTest(title=title, currency=currency):
                    info = pf.extract_price(text)
                    self.assertEqual((info.value, info.confidence), (value, confidence))
                    event = SimpleNamespace(message=text, raw_text=text, entities=[], media=None)
                    reliable = confidence in {'high', 'medium'}
                    with patch.object(appstate, 'SMART_HEADER', True):
                        composed = composer.compose_message(event)
                    output = composed['text']
                    first_line = output.splitlines()[0]
                    if reliable:
                        # Fiyat en başta, " - " ayracıyla ürün adına bağlanır; emoji yok.
                        self.assertEqual(
                            first_line,
                            header.build_header_line(header.header_price_text(value), composed['title']),
                        )
                        self.assertNotIn('💰', first_line)
                    else:
                        self.assertIn('❓', first_line)
                        self.assertNotIn('Fiyat tespit', first_line)
                    # Üst satıra yazılan fiyat arama sorgusuna karışmaz:
                    # Google/Akakçe/Cimri salt fiyatsız ürün adını arar.
                    markup = searchbuttons.build_inline_keyboard(event) or {'inline_keyboard': []}
                    search_urls = [button['url'] for row in markup['inline_keyboard'] for button in row]
                    self.assertEqual(len(search_urls), 3, search_urls)
                    expected_query = producttitle._search_query(event)
                    for url in search_urls:
                        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get('q', [''])[0]
                        self.assertEqual(query, expected_query, url)
                        self.assertNotIn('💰', query)
                        self.assertNotIn('₺', query)
                        self.assertNotIn('❓', query)
                        if reliable:
                            self.assertNotIn(pf.format_price(value), query)
                    self.assertEqual(dedupmatch.offer_terms(event)[0], value if reliable else None)
                    for threshold, hit in [(value, reliable), (value - 1, False)]:
                        self.assertEqual(pf.price_matches(text, threshold)[0], hit)
                        self.assertEqual(commandtext.dm_should_send({'dm_price_max': [str(threshold)]}, text), hit)
                    self.assertIn(title.split()[0], smarttitle.smart_dedup_title(event))

    def test_explicit_units_not_hidden_by_coupon(self):
        for phrase in ['1 adet', 'adedi', 'tanesi', 'adet başı']:
            for space in [' ', '\u00a0', '\u202f']:
                text = ('2 adet alımda 100 TL kuponla ' + phrase + ' 373 TL').replace(' ', space)
                with self.subTest(phrase=phrase, space=space):
                    cs = pf.find_candidates(text)
                    self.assertEqual([c.role for c in cs], ['discount_amount', 'multi_unit'])
                    self.assertEqual(pf.extract_price(text).value, 373)
                    self.assertEqual(pf.extract_price(text).confidence, 'medium')

    def test_ambiguous_quantity_and_campaigns_remain_untrusted(self):
        for text in ['3 adet alımda 250 TL', 'KOD200 koduyla 3 adet alımda 250 TL',
                     'KAMPANYA: 170,05 TL (3 adet)', 'KAMPANYA: 504,25 TL (2 adet)',
                     '2 al 1 öde ile 94 TL',
                     'KAMPANYA: 170,05 TL (3 adet)\nKAMPANYA: 160 TL (4 adet)']:
            with self.subTest(text=text):
                self.assertEqual(pf.extract_price(text).confidence, 'low')
                self.assertFalse(pf.price_matches(text, 10000)[0])
                self.assertIsNone(dedupmatch.offer_terms(text)[0])

    def test_threshold_and_campaign_roles(self):
        cs = pf.find_candidates(CASES[4][1])
        self.assertEqual([c.role for c in cs], ['normal', 'threshold', 'campaign_quantity', 'threshold'])
        self.assertEqual([c.role for c in pf.find_candidates(CASES[5][1])],
                         ['normal', 'campaign_quantity', 'threshold'])
        # Fiyat etiketi olmaması kampanyayı genel fiyata dönüştürmemeli.
        self.assertEqual(pf.extract_price(CASES[4][1].replace('Fiyat: ', '')).value, 179)
        self.assertEqual(pf.extract_price(CASES[5][1].replace('Fiyat: ', '')).value, 560.28)

    def test_generic_buy_pay_rule_and_non_unit_totals(self):
        for count, pay, normal, effective in [(2, 1, 189, 94), (3, 2, 120, 80), (4, 3, 200, 150)]:
            text = f'Fiyat: {normal} TL / {count} al {pay} öde ile {effective} TL'
            self.assertEqual(pf.extract_price(text).value, effective)
            self.assertEqual(pf.extract_price(text).confidence, 'medium')
        self.assertEqual(pf.extract_price('519 TL / 2 adet alımda toplam 369 TL').value, 519)
        for text in ['189 TL / 2 al 1 öde ile toplam 94 TL', '189 TL / 2 al 1 öde ile 94 TL toplam']:
            self.assertEqual(pf.extract_price(text).value, 189)
            self.assertEqual(pf.find_candidates(text)[-1].role, 'multi_total')

    def test_old_shipping_and_discount_are_not_promoted(self):
        for text in ['Eski adedi 373 TL', 'Kargo adedi 373 TL', '100 TL kuponla adedi 373 TL kupon',
                     'Taksit adedi 373 TL', 'Kargo tanesi 373 TL', 'Taksit 1 adet 373 TL',
                     '100 TL kuponla kargo adedi 373 TL']:
            with self.subTest(text=text):
                self.assertFalse(pf.price_matches(text, 1000)[0])
        text = 'Eski 80 TL\nKargo: 10 TL\n519 TL\n2 adet alımda 100 TL kuponla adedi 369 TL'
        self.assertEqual(pf.extract_price(text).value, 369)


class DedupIdentityRegressions(unittest.TestCase):
    TITLE = 'Next YE-55GFSG8-4K 55" 140 Ekran UHD 4K Google TV'

    def test_rounding_not_a_new_offer_but_meaningful_drop_is(self):
        for a, b in [(13485.92, 13485), (13485, 13485.92)]:
            self.assertFalse(dedupmatch.better_or_different_offer((a, ''), (b, '')))
        # NOT (P1 kuruş politikası): (13485.92, 13485.5) artık yeni fırsat
        # DEĞİL; aynı tam TL (13485) içindeki kuruş farkı tek başına
        # birleştirilir. Tam TL'si de düşen fiyat yeni fırsat olmayı sürdürür.
        for a, b in [(13485, 13400), (10, 9.1), (200, 199), (13485.92, 13484.5)]:
            self.assertTrue(dedupmatch.better_or_different_offer((a, ''), (b, '')))
        self.assertFalse(dedupmatch.better_or_different_offer((13485, ''), (13485, 'prime')))  # non-price metadata ignored

    def test_metadata_and_punctuation_do_not_change_title(self):
        base = self.TITLE + '\nFiyat: 13.485,92 TL'
        for extra in ['\nSatıcı: Amazon', '\nSatıcı: Amazon Depo', '\nKargo Bedava']:
            self.assertEqual(dedupbadge.dedup_key(smarttitle.smart_dedup_title(base)),
                             dedupbadge.dedup_key(smarttitle.smart_dedup_title(base + extra)))
        self.assertEqual(dedupbadge.dedup_key(self.TITLE), dedupbadge.dedup_key(self.TITLE.replace('-', ' ')))

    def test_title_variants_remain_distinct_but_offer_conditions_do_not(self):
        for title in [self.TITLE.replace('55GFSG8', '55GFSG9'), self.TITLE.replace('55" 140', '65" 165'),
                      self.TITLE + ' Beyaz', self.TITLE + ' Siyah', self.TITLE + ' 128 GB', self.TITLE + ' 256 GB']:
            self.assertNotEqual(dedupbadge.dedup_key(self.TITLE), dedupbadge.dedup_key(title))
        base = self.TITLE + '\nFiyat: 13.485 TL'
        keys = [dedupmatch.dedup_offer_key(self.TITLE, dedupmatch.offer_terms(base + extra)) for extra in
                ['', '\nÜrün durumu: İkinci el', '\nÜrün durumu: İkinci el yeni gibi', '\nÜrün durumu: Yenilenmiş']]
        self.assertEqual(len(set(keys)), 1)

    def test_history_source_name_is_not_product_condition(self):
        title = self.TITLE
        raw = title + '\nFiyat: 13.485 TL'
        notice = composer.compose_message(raw, message_link='https://t.me/c/1/2', source_name='Amazon Depo - İkinci El Fırsatlar')['text']
        self.assertEqual(dedupmatch.offer_terms(raw), dedupmatch.offer_terms(notice))
        badge_notice = notice.rsplit('\n\n', 1)[0] + '\n\n📌 4 kere paylaşıldı: Amazon Depo - İkinci El Fırsatlar'
        self.assertEqual(dedupmatch.offer_terms(raw), dedupmatch.offer_terms(badge_notice))

    def test_exact_rounding_limits_and_dm_are_independent(self):
        cases = [
            (13485.92, 13485, False),
            (13485.92, 13484, True),
            (13486, 13485, False),  # tam 1 TL: sınır dahil
            (13486.01, 13485, True),
            (1000.09, 1000, False),  # %0,01 daha dar üst sınır
            # P1: aynı tam TL içindeki kuruş farkı artık yeni fırsat değil
            # (önceki beklenti: True). Bkz. test_kurus_only_difference_*.
            (1000.11, 1000, False),
            (1000.09, 1000.01, False),
            (200, 199, True),
        ]
        for old, new, different in cases:
            with self.subTest(old=old, new=new):
                self.assertEqual(dedupmatch.better_or_different_offer((old, ''), (new, '')), different)
        # Dedup toleransı fiyat değerini ve DM fiyat eşiğini yuvarlamaz.
        text = self.TITLE + '\nFiyat: 13.485,92 TL'
        self.assertEqual(pf.extract_price(text).value, 13485.92)
        self.assertFalse(pf.price_matches(text, 13485)[0])
        self.assertFalse(commandtext.dm_should_send({'dm_price_max': ['13485']}, text))
        self.assertTrue(commandtext.dm_should_send({'dm_price_max': ['13485,92']}, text))

    def test_kurus_only_difference_merges_in_both_orders(self):
        # P1: aynı tam TL, farklı kuruş — geliş sırasından bağımsız birleşir.
        # 10.000 TL altı özellikle seçildi: eski %0,01 toleransı orada 1 TL'nin
        # altında kaldığı için eski davranış sıraya bağlı olarak yeni bildirim
        # üretiyordu (örn. 1299.90 -> 1299).
        pairs = [
            (1299.90, 1299), (1299.40, 1299.90),
            (0.90, 0), (0.90, 0.40), (12.00, 12.99), (56.90, 56),
        ]
        for a, b in pairs:
            with self.subTest(old=a, new=b):
                self.assertFalse(dedupmatch.better_or_different_offer((a, ''), (b, '')))
                self.assertFalse(dedupmatch.better_or_different_offer((b, ''), (a, '')))

    def test_whole_tl_boundary_unknown_and_condition_rules(self):
        # Kesme sınırı: 12,00 -> 11,99 tam kısmı değiştirir ama 0,01 TL'lik
        # gerçek fark mevcut tolerans içinde kalır; 56 -> 49 gerçek düşüştür.
        self.assertFalse(dedupmatch.better_or_different_offer((12.00, ''), (11.99, '')))
        self.assertTrue(dedupmatch.better_or_different_offer((56, ''), (49, '')))
        self.assertFalse(dedupmatch.better_or_different_offer((49, ''), (56, '')))
        # Bilinmeyen fiyat: yeni bilinmiyorsa birleşir, eski bilinmiyor ve
        # yeni biliniyorsa yeni fırsattır; None asla 0 sayılmaz.
        self.assertFalse(dedupmatch.better_or_different_offer((1299.90, ''), (None, '')))
        self.assertTrue(dedupmatch.better_or_different_offer((None, ''), (1299.90, '')))
        self.assertFalse(dedupmatch.better_or_different_offer((None, ''), (None, '')))
        self.assertIsNone(dedupmatch._dedup_whole_tl(None))
        self.assertIsNone(dedupmatch._dedup_whole_tl(float('nan')))
        self.assertIsNone(dedupmatch._dedup_whole_tl(-5))
        self.assertEqual(dedupmatch._dedup_whole_tl(0.90), 0)
        self.assertEqual(dedupmatch._dedup_whole_tl(1299.90), 1299)
        # Koşul değişimi kuruş normalleştirmesini aşar: yine yeni fırsattır.
        self.assertFalse(dedupmatch.better_or_different_offer((1299.90, ''), (1299, 'prime')))

    def test_real_price_survives_kurus_comparison_policy(self):
        # Karşılaştırma değeri yalnızca dedup katmanında yaşar: çıkarım ve
        # format gerçek kuruşu aynen korur. Üst satır GÖSTERİMİ kuruşu atar
        # (kullanıcı isteği) ama bu, gerçek değeri değiştirmez.
        text = self.TITLE + '\nFiyat: 1.299,90 TL'
        self.assertEqual(pf.extract_price(text).value, 1299.90)
        self.assertEqual(pf.format_price(1299.90), '1.299,90 TL')
        self.assertEqual(header.header_price_text(1299.90), '₺1.299')
        event = SimpleNamespace(message=text, raw_text=text, entities=[], media=None)
        self.assertEqual(dedupmatch.offer_terms(event)[0], 1299.90)

    def test_offer_conditions_do_not_change_dedup_identity(self):
        base = self.TITLE + '\nFiyat: 13.485 TL'
        variants = [base, base + '\nİkinci El: Yeni Gibi', base + '\nÜrün durumu: Yenilenmiş',
                    base + '\nKargo ücretsiz\nKupon: KOD10', base + '\nPrime']
        keys = [dedupmatch.dedup_offer_key(self.TITLE, dedupmatch.offer_terms(text)) for text in variants]
        self.assertEqual(len(set(keys)), 1)
        for terms in map(dedupmatch.offer_terms, variants):
            self.assertEqual(terms, (13485, ''))

    def test_seller_metadata_policy_and_state_match(self):
        base = self.TITLE + '\nFiyat: 13.485 TL'
        a = dedupmatch.offer_terms(base + '\nSatıcı: Mağaza A\nİkinci El: Yeni Gibi')
        b = dedupmatch.offer_terms(base + '\nSatıcı: Mağaza B\nİkinci El: Yeni Gibi')
        self.assertEqual(a, b)  # mevcut politika: satıcı adı bağımsız teklif anahtarı değil
        self.assertFalse(dedupmatch.better_or_different_offer(a, b))
        self.assertNotEqual(dedupmatch.dedup_offer_key(self.TITLE, a),
                            dedupmatch.dedup_offer_key(self.TITLE.replace('55GFSG8', '55GFSG9'), b))
