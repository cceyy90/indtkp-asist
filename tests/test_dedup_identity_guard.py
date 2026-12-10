"""Regression coverage for weak-title cross-group dedup collisions."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import appstate
from dedupflow import dedup_before_send
from dedupmatch import (
    dedup_cache_target_key,
    dedup_offer_key,
    remember_dedup_product_ids,
    titles_match_product,
)


class DedupWeakTitleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.old_cache = appstate.DEDUP_CACHE
        self.old_lock = appstate.DEDUP_LOCK
        appstate.DEDUP_CACHE = {}
        appstate.DEDUP_LOCK = asyncio.Lock()

    async def asyncTearDown(self):
        appstate.DEDUP_CACHE = self.old_cache
        appstate.DEDUP_LOCK = self.old_lock

    @staticmethod
    def event(chat_id: int, message_id: int, text: str, asin: str):
        url = f"https://www.amazon.com.tr/dp/{asin}"
        entity = SimpleNamespace(
            offset=0,
            length=len(text.encode("utf-16-le")) // 2,
            url=url,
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

    def test_same_brand_but_distinct_full_product_names_do_not_fuzzy_match(self):
        massage_oil = (
            "MAMAAURA Yatıştırıcı Bebek Masaj Yağı Baby Sweet Dreams Oil 100 Ml"
        )
        diaper_cream = (
            "MAMAAURA Pişik Önleyici Krem Baby Diaper Cream 100 Ml"
        )
        self.assertFalse(titles_match_product(massage_oil, diaper_cream))

    def test_weak_exact_title_isolated_only_when_product_ids_conflict(self):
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

        # No ID evidence retains the previous exact-key behavior.
        self.assertEqual(dedup_cache_target_key(cache, key, title), key)
        # A conflicting explicit product ID proves that this is another item.
        other = dedup_cache_target_key(
            cache, key, title, asins={"B098765432"}, weak_suffix="chat-b:2",
        )
        self.assertNotEqual(other, key)
        # The same explicit product ID remains one cross-group offer.
        same = dedup_cache_target_key(
            cache, key, title, asins={"B012345678"}, weak_suffix="chat-c:3",
        )
        self.assertEqual(same, key)

    async def test_live_messages_with_same_weak_title_and_different_asins_do_not_merge(self):
        title = "MAMAAURA Baby"
        key = dedup_offer_key(title)
        first = await dedup_before_send(
            None, key, title,
            event=self.event(-1001000000001, 101, title, "B0AAAAAAA1"),
        )
        second = await dedup_before_send(
            None, key, title,
            event=self.event(-1001000000002, 202, title, "B0BBBBBBB2"),
        )
        self.assertEqual(first[0], "send")
        self.assertEqual(second[0], "send")
        self.assertNotEqual(first[2], second[2])


if __name__ == "__main__":
    unittest.main()
