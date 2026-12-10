"""Regressions for weak exact-key collisions in cross-source deduplication."""

import asyncio
from types import SimpleNamespace
import unittest

import appstate
from dedupflow import dedup_before_send
from dedupmatch import (
    _find_matching_dedup_key,
    dedup_cache_target_key,
    dedup_offer_key,
    remember_dedup_product_ids,
    titles_match_product,
)


class DedupIdentityGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.old_cache = appstate.DEDUP_CACHE
        self.old_lock = appstate.DEDUP_LOCK
        appstate.DEDUP_CACHE = {}
        appstate.DEDUP_LOCK = asyncio.Lock()

    async def asyncTearDown(self):
        appstate.DEDUP_CACHE = self.old_cache
        appstate.DEDUP_LOCK = self.old_lock

    @staticmethod
    def event(chat_id, message_id, text, product_url):
        entity = SimpleNamespace(
            offset=0,
            length=len(text.encode("utf-16-le")) // 2,
            url=product_url,
        )
        return SimpleNamespace(
            chat_id=chat_id,
            id=message_id,
            message=text,
            raw_text=text,
            entities=[entity],
            media=None,
            reply_markup=None,
        )

    async def test_same_weak_title_from_different_sources_is_not_merged(self):
        # A title extractor can occasionally return only a shared brand/category
        # fragment. Its exact sorted-token key must not bypass the strong-title
        # guard used by fuzzy matching.
        title = "MAMAAURA Baby"
        key = dedup_offer_key(title)
        self.assertIsNotNone(key)

        first = await dedup_before_send(
            None, key, title,
            event=self.event(
                -1001000000001, 101, title,
                "https://www.amazon.com.tr/dp/B0AAAAAAA1",
            ),
        )
        second = await dedup_before_send(
            None, key, title,
            event=self.event(
                -1001000000002, 202, title,
                "https://www.amazon.com.tr/dp/B0BBBBBBB2",
            ),
        )

        self.assertEqual(first[0], "send")
        self.assertEqual(second[0], "send")
        self.assertNotEqual(first[2], second[2])

    def test_distinct_mamaaura_products_do_not_merge_by_shared_brand(self):
        massage_oil = (
            "MAMAAURA Yatıştırıcı Bebek Masaj Yağı Baby Sweet Dreams Oil 100 Ml"
        )
        diaper_cream = (
            "MAMAAURA Pişik Önleyici Krem Baby Diaper Cream 100 Ml"
        )
        self.assertFalse(titles_match_product(massage_oil, diaper_cream))

    def test_weak_exact_key_isolated_only_when_product_ids_conflict(self):
        title = "MAMAAURA Baby"
        key = dedup_offer_key(title)
        entry = {
            "title": title,
            "failed": False,
            "pending": False,
            "last_seen": 1.0,
        }
        cache = {key: entry}
        remember_dedup_product_ids(cache, key, entry, {"B012345678"})
        no_id = dedup_cache_target_key(cache, key, title, weak_suffix="chat-a:1")
        self.assertEqual(no_id, key)  # preserve old behavior without evidence
        other_product = dedup_cache_target_key(
            cache, key, title, asins={"B098765432"}, weak_suffix="chat-b:2",
        )
        self.assertNotEqual(other_product, key)
        same_product = dedup_cache_target_key(
            cache, key, title, asins={"B012345678"}, weak_suffix="chat-c:3",
        )
        self.assertEqual(same_product, key)

    def test_weak_current_title_does_not_use_fuzzy_match(self):
        weak_cache = {
            "weak": {
                "title": "MAMAAURA Baby",
                "failed": False,
                "pending": False,
                "last_seen": 1.0,
            },
        }
        self.assertIsNone(_find_matching_dedup_key(weak_cache, "MAMAAURA Baby"))

        strong_cache = {
            "strong": {
                "title": "Sony Pulse Elite Wireless Headset",
                "failed": False,
                "pending": False,
                "last_seen": 1.0,
            },
        }
        self.assertEqual(
            _find_matching_dedup_key(strong_cache, "Sony Pulse Elite Wireless Headset"),
            "strong",
        )


if __name__ == "__main__":
    unittest.main()
