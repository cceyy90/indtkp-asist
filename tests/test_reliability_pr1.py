"""PR #1 reliability tests: pending task dedup, central Bot API scheduler,
per-chat 429 isolation, 20/min group limit, PrivateOfferQueue integration,
separate account/bot delivery states, ambiguous transport errors, /durum metrics,
and burst/load stress verification.
"""
from __future__ import annotations

import asyncio
import datetime
import io
import json
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import appstate
import botapi
import delivery
import listener
import pollcursor
import private_bot
import statusreport
import telegram_retry
from keywords import matches
from runtime import Runtime


def _reset_appstate() -> None:
    appstate.LIVE_SEEN.clear()
    appstate.POLL_DISPATCHED.clear()
    appstate.SOURCE_IN_FLIGHT.clear()
    appstate.SOURCE_PENDING_TASKS.clear()
    appstate.PENDING_TASK_TIMESTAMPS.clear()
    appstate.CURSOR_RAM.clear()
    appstate.DELIVERY_STATE.clear()
    appstate.NOTIFY_RETRY_QUEUE.clear()
    appstate.NOTIFY_RETRY_INFLIGHT.clear()
    appstate.DEDUP_CACHE.clear()
    appstate.SOURCE_TELEMETRY.clear()
    appstate.SOURCES.clear()
    appstate.SOURCE_IDS = set()
    appstate.SOURCE_FAILURES.clear()
    appstate.RESTARTING = False
    appstate.NOTIFY_BOT_TOKEN = "token-pr1-test"
    appstate.DESTINATION_ID = -5569562901
    appstate.DESTINATION_LABEL = "Test Grup [-5569562901]"
    appstate.FAST_NOTIFY = False
    appstate.SINGLE_MESSAGE = True
    appstate.DELIVERY_CHAIN = ["copy"]
    appstate.NOTIFY_MEDIA = True
    appstate.MAX_MEDIA_MB = 25
    appstate.LINK_APPENDIX_MODE = "smart"
    appstate.LINK_KINDS = ("button", "hidden", "visible")
    appstate.BOT_LINK_KINDS = ("button", "hidden", "visible")
    appstate.SOURCE_FOOTER = True
    appstate.PRODUCT_TITLE_HEADER = True
    appstate.SEARCH_BUTTONS_ENABLED = True
    appstate.POLL_QUEUE_CAPACITY = 128
    appstate.DELIVERY_ACTIVE_SLOTS = 4
    appstate.DELIVERY_TELEMETRY.update({
        "active_tasks": 0,
        "pending_tasks": 0,
        "deferred_by_capacity": 0,
        "slot_wait_count": 0,
        "slot_wait_total_seconds": 0.0,
        "slot_wait_max_seconds": 0.0,
    })
    appstate.STATS.update({
        "seen": 0,
        "blank_skipped": 0,
        "filtered_out": 0,
        "no_product_link": 0,
        "matched": 0,
        "forwarded": 0,
        "failed": 0,
        "notification_sent": 0,
        "notification_failed": 0,
        "notification_ambiguous": 0,
        "deduped": 0,
        "dedup_edits": 0,
        "cleaned": 0,
        "modes": {},
        "last_match": None,
        "last_match_source": None,
    })


def _make_runtime() -> Runtime:
    rt = Runtime()
    rt.client = SimpleNamespace()
    rt.store = object()
    rt.poll_delivery_tasks = set()
    return rt


def _fake_event(chat_id: int, msg_id: int, text: str = "Deneme çay 100 TL", *, fast_poll: bool = False):
    msg = SimpleNamespace(
        id=msg_id,
        chat_id=chat_id,
        text=text,
        message=text,
        raw_text=text,
        media=None,
        entities=[],
        reply_markup=None,
        date=datetime.datetime.now(datetime.timezone.utc),
    )
    ev = SimpleNamespace(
        chat_id=chat_id,
        id=msg_id,
        message=msg,
        raw_text=text,
        text=text,
        _fast_poll=fast_poll,
    )
    return ev


_REAL_SLEEP = asyncio.sleep


class _VirtualClock:
    """Deterministic virtual monotonic clock for pacing/429 tests without slow sleeps."""

    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float, result=None):
        d = max(0.0, float(delay))
        self.sleeps.append(d)
        self.now += d
        await _REAL_SLEEP(0)
        return result


class _FakeHTTPResponse:
    def __init__(self, body: dict):
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class PendingTaskDedupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_appstate()

    def tearDown(self):
        _reset_appstate()

    async def test_repeated_poll_rounds_create_single_pending_task(self):
        rt = _make_runtime()
        slots = asyncio.Semaphore(4)
        blocker = asyncio.Event()
        calls: list[tuple[int, int]] = []

        async def handler(_rt, ev):
            calls.append((ev.chat_id, ev.id))
            await blocker.wait()

        # Fill all 4 active slots so message 50 waits in pending state.
        fill_tasks = [
            listener.dispatch_poll_event(rt, _fake_event(-1001, i, fast_poll=True), slots, on_event=handler)
            for i in range(1, 5)
        ]
        await asyncio.sleep(0.02)

        ev50 = _fake_event(-1001, 50, fast_poll=True)
        t1 = listener.dispatch_poll_event(rt, ev50, slots, on_event=handler)
        t2 = listener.dispatch_poll_event(rt, ev50, slots, on_event=handler)
        t3 = listener.dispatch_poll_event(rt, ev50, slots, on_event=handler)
        self.assertIsNotNone(t1)
        self.assertIsNone(t2)
        self.assertIsNone(t3)
        self.assertIn((-1001, 50), appstate.SOURCE_PENDING_TASKS)
        self.assertEqual(appstate.DELIVERY_TELEMETRY["pending_tasks"], 1)
        self.assertEqual(appstate.DELIVERY_TELEMETRY["active_tasks"], 4)

        blocker.set()
        await asyncio.gather(*[t for t in fill_tasks if t], t1)
        self.assertEqual(calls.count((-1001, 50)), 1)
        self.assertEqual(len(appstate.SOURCE_PENDING_TASKS), 0)
        self.assertEqual(len(appstate.PENDING_TASK_TIMESTAMPS), 0)
        self.assertEqual(appstate.DELIVERY_TELEMETRY["pending_tasks"], 0)
        self.assertEqual(appstate.DELIVERY_TELEMETRY["active_tasks"], 0)

    async def test_live_and_poll_race_executes_once_both_orders(self):
        rt = _make_runtime()
        slots = asyncio.Semaphore(1)
        blocker = asyncio.Event()
        seen_calls: list[tuple[int, int]] = []

        async def handler(_rt, ev):
            seen_calls.append((ev.chat_id, ev.id))
            await blocker.wait()

        # Order A: poll reserves message while slot is occupied, live event arrives.
        occupier = listener.dispatch_poll_event(rt, _fake_event(-1001, 1, fast_poll=True), slots, on_event=handler)
        await asyncio.sleep(0.01)
        poll_task = listener.dispatch_poll_event(rt, _fake_event(-1001, 20, fast_poll=True), slots, on_event=handler)
        self.assertIsNotNone(poll_task)
        self.assertTrue(pollcursor.live_event_should_skip(_fake_event(-1001, 20, fast_poll=False)))

        blocker.set()
        await asyncio.gather(occupier, poll_task)
        self.assertEqual(seen_calls.count((-1001, 20)), 1)

        # Order B: live event claims first, poll cannot reserve.
        self.assertFalse(pollcursor.live_event_should_skip(_fake_event(-1001, 21, fast_poll=False)))
        self.assertIsNone(listener.dispatch_poll_event(rt, _fake_event(-1001, 21, fast_poll=True), slots, on_event=handler))

    async def test_cleanup_and_requeue_after_error_and_cancellation(self):
        rt = _make_runtime()
        slots = asyncio.Semaphore(4)
        attempts = 0

        async def failing_then_ok(_rt, ev):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("boom")

        ev = _fake_event(-1001, 77, fast_poll=True)
        t1 = listener.dispatch_poll_event(rt, ev, slots, on_event=failing_then_ok)
        await t1
        self.assertNotIn((-1001, 77), appstate.SOURCE_PENDING_TASKS)
        self.assertNotIn((-1001, 77), appstate.POLL_DISPATCHED)
        self.assertNotIn((-1001, 77), appstate.LIVE_SEEN)

        # Re-queue after error succeeds cleanly.
        t2 = listener.dispatch_poll_event(rt, ev, slots, on_event=failing_then_ok)
        self.assertIsNotNone(t2)
        await t2
        self.assertEqual(attempts, 2)
        self.assertNotIn((-1001, 77), appstate.SOURCE_PENDING_TASKS)

        # Cancel BEFORE first step: done_callback must still release everything.
        ev_cancel = _fake_event(-1001, 88, fast_poll=True)
        t_cancel = listener.dispatch_poll_event(rt, ev_cancel, slots, on_event=failing_then_ok)
        self.assertIsNotNone(t_cancel)
        t_cancel.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t_cancel
        await asyncio.sleep(0)
        self.assertNotIn((-1001, 88), appstate.SOURCE_PENDING_TASKS)
        self.assertNotIn((-1001, 88), appstate.PENDING_TASK_TIMESTAMPS)
        self.assertNotIn((-1001, 88), appstate.POLL_DISPATCHED)
        self.assertEqual(appstate.DELIVERY_TELEMETRY["pending_tasks"], 0)

        # Re-queue after pre-start cancel works.
        t_after = listener.dispatch_poll_event(rt, ev_cancel, slots, on_event=failing_then_ok)
        self.assertIsNotNone(t_after)
        await t_after
        self.assertEqual(attempts, 3)

    async def test_restarting_early_return_clears_reservation(self):
        rt = _make_runtime()
        slots = asyncio.Semaphore(4)
        called = False

        async def handler(_rt, _ev):
            nonlocal called
            called = True

        appstate.RESTARTING = True
        ev = _fake_event(-1001, 91, fast_poll=True)
        t1 = listener.dispatch_poll_event(rt, ev, slots, on_event=handler)
        await t1
        self.assertFalse(called)
        self.assertNotIn((-1001, 91), appstate.SOURCE_PENDING_TASKS)
        self.assertNotIn((-1001, 91), appstate.POLL_DISPATCHED)

        appstate.RESTARTING = False
        t2 = listener.dispatch_poll_event(rt, ev, slots, on_event=handler)
        await t2
        self.assertTrue(called)

    async def test_same_message_id_across_different_sources_kept_separate(self):
        rt = _make_runtime()
        slots = asyncio.Semaphore(4)
        handled: list[tuple[int, int]] = []

        async def handler(_rt, ev):
            handled.append((ev.chat_id, ev.id))

        t1 = listener.dispatch_poll_event(rt, _fake_event(-1001, 42, fast_poll=True), slots, on_event=handler)
        t2 = listener.dispatch_poll_event(rt, _fake_event(-1002, 42, fast_poll=True), slots, on_event=handler)
        self.assertIsNotNone(t1)
        self.assertIsNotNone(t2)
        await asyncio.gather(t1, t2)
        self.assertEqual(sorted(handled), [(-1002, 42), (-1001, 42)])

    async def test_capacity_backpressure_defers_without_dropping_and_caps_active_slots(self):
        rt = _make_runtime()
        appstate.POLL_QUEUE_CAPACITY = 10
        slots = asyncio.Semaphore(4)
        blocker = asyncio.Event()
        max_active = 0
        current_active = 0
        processed: list[int] = []

        async def handler(_rt, ev):
            nonlocal max_active, current_active
            current_active += 1
            max_active = max(max_active, current_active)
            await blocker.wait()
            processed.append(ev.id)
            current_active -= 1

        # First 4 become active; next 10 wait in pending queue; remaining 6 defer.
        tasks = []
        deferred = []
        for mid in range(1, 21):
            ev = _fake_event(-1001, mid, fast_poll=True)
            t = listener.dispatch_poll_event(rt, ev, slots, on_event=handler)
            if t is None:
                deferred.append(ev)
            else:
                tasks.append(t)
            if mid <= 4:
                await asyncio.sleep(0.005)

        self.assertEqual(max_active, 4)
        self.assertEqual(appstate.DELIVERY_TELEMETRY["pending_tasks"], 10)
        self.assertEqual(len(deferred), 6)
        self.assertEqual(appstate.DELIVERY_TELEMETRY["deferred_by_capacity"], 6)
        # Deferred messages must NOT be marked dispatched so next poll picks them up.
        for ev in deferred:
            self.assertNotIn((ev.chat_id, ev.id), appstate.POLL_DISPATCHED)

        blocker.set()
        await asyncio.gather(*tasks)

        # Next poll round dispatches deferred messages cleanly — zero loss.
        retry_tasks = [
            listener.dispatch_poll_event(rt, ev, slots, on_event=handler) for ev in deferred
        ]
        self.assertTrue(all(t is not None for t in retry_tasks))
        await asyncio.gather(*retry_tasks)
        self.assertEqual(sorted(processed), list(range(1, 21)))
        self.assertEqual(len(appstate.SOURCE_PENDING_TASKS), 0)
        self.assertEqual(appstate.DELIVERY_TELEMETRY["active_tasks"], 0)
        self.assertEqual(appstate.DELIVERY_TELEMETRY["pending_tasks"], 0)


class SchedulerAnd429Tests(unittest.IsolatedAsyncioTestCase):
    async def test_group_429_does_not_block_private_control_reply(self):
        token = f"tok-group-vs-priv-{id(self)}"
        group_id = -5569562901
        private_id = 1143378073
        events: list[str] = []
        group_calls = 0

        async def group_req():
            nonlocal group_calls
            group_calls += 1
            if group_calls == 1:
                events.append("group-429")
                return {
                    "ok": False, "error_code": 429,
                    "description": "Too Many Requests: group limit exceeded",
                    "parameters": {"retry_after": 3},
                }
            events.append("group-ok")
            return {"ok": True, "result": {"message_id": 10}}

        async def priv_req():
            events.append("priv-ok")
            return {"ok": True, "result": {"message_id": 11}}

        group_task = asyncio.create_task(
            telegram_retry.request_with_retry(
                token, "sendMessage", group_req,
                chat_id=group_id, traffic_class=telegram_retry.CLASS_NOTIFICATION,
            )
        )
        await asyncio.sleep(0.02)
        priv_res = await asyncio.wait_for(
            telegram_retry.request_with_retry(
                token, "sendMessage", priv_req,
                chat_id=private_id, traffic_class=telegram_retry.CLASS_CONTROL,
            ),
            timeout=0.5,
        )
        self.assertTrue(priv_res["ok"])
        self.assertEqual(events[:2], ["group-429", "priv-ok"])
        group_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await group_task
        self.assertEqual(telegram_retry.gate_for(token).in_flight, 0)

    async def test_private_429_does_not_block_group_send(self):
        token = f"tok-priv-vs-group-{id(self)}"
        group_id = -5569562901
        private_id = 1143378073
        events: list[str] = []
        priv_calls = 0

        async def priv_req():
            nonlocal priv_calls
            priv_calls += 1
            if priv_calls == 1:
                events.append("priv-429")
                return {
                    "ok": False, "error_code": 429,
                    "description": "Too Many Requests: too many messages in this chat",
                    "parameters": {"retry_after": 3},
                }
            events.append("priv-ok")
            return {"ok": True, "result": {"message_id": 1}}

        async def group_req():
            events.append("group-ok")
            return {"ok": True, "result": {"message_id": 2}}

        priv_task = asyncio.create_task(
            telegram_retry.request_with_retry(
                token, "sendMessage", priv_req,
                chat_id=private_id, traffic_class=telegram_retry.CLASS_DM_OFFER,
            )
        )
        await asyncio.sleep(0.02)
        group_res = await asyncio.wait_for(
            telegram_retry.request_with_retry(
                token, "sendMessage", group_req,
                chat_id=group_id, traffic_class=telegram_retry.CLASS_NOTIFICATION,
            ),
            timeout=0.5,
        )
        self.assertTrue(group_res["ok"])
        self.assertEqual(events[:2], ["priv-429", "group-ok"])
        priv_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await priv_task

    async def test_concurrent_429_never_shortens_deadline_and_global_scope_fallback(self):
        token = f"tok-max-global-{id(self)}"
        gate = telegram_retry.gate_for(token)
        chat_429 = {"error_code": 429, "description": "Too Many Requests: group limit exceeded", "parameters": {"retry_after": 10}}
        chat_429_short = {"error_code": 429, "description": "Too Many Requests: in this group", "parameters": {"retry_after": 1}}
        gate.defer(chat_429, "sendMessage", chat_id=-556)
        first = gate.chat_until[-556]
        gate.defer(chat_429_short, "sendMessage", chat_id=-556)
        self.assertGreaterEqual(gate.chat_until[-556], first)
        self.assertEqual(gate.until, 0.0)

        # Definite chat-scoped 429s stay scoped to the chat.
        self.assertEqual(
            telegram_retry.classify_429_scope("sendMessage", -556, {"description": "Too Many Requests: group limit exceeded"}),
            "chat",
        )
        self.assertEqual(
            telegram_retry.classify_429_scope("sendMessage", -556, {"description": "Too Many Requests: too many messages in this chat"}),
            "chat",
        )
        self.assertEqual(
            telegram_retry.classify_429_scope("sendMessage", -556, {"description": "Too Many Requests: slowmode wait"}),
            "chat",
        )
        self.assertEqual(
            telegram_retry.classify_429_scope("sendMessage", -5569562901, {"description": "Too Many Requests: retry after 5 for chat -5569562901"}),
            "chat",
        )

        # Global indicators and ambiguous responses (even when chat_id is present) fail safe to global.
        self.assertEqual(telegram_retry.classify_429_scope("sendMessage", None, {"description": "group limit"}), "global")
        self.assertEqual(telegram_retry.classify_429_scope("getMe", 123, {"description": "in this chat"}), "global")
        self.assertEqual(telegram_retry.classify_429_scope("sendMessage", -556, {}), "global")
        self.assertEqual(
            telegram_retry.classify_429_scope("sendMessage", -556, {"description": "Too Many Requests: retry after 5"}),
            "global",
        )
        self.assertEqual(
            telegram_retry.classify_429_scope("sendMessage", -556, {"description": "Too Many Requests"}),
            "global",
        )
        self.assertEqual(
            telegram_retry.classify_429_scope("sendMessage", -556, {"description": "Too Many Requests: retry after 5 for chat -5569562901"}),
            "global",
        )
        self.assertEqual(
            telegram_retry.classify_429_scope("sendMessage", -556, {"description": "Too Many Requests: global flood"}),
            "global",
        )
        self.assertEqual(
            telegram_retry.classify_429_scope("sendMessage", -556, {"description": "global limit for this chat"}),
            "global",
        )
        self.assertEqual(
            telegram_retry.classify_429_scope("sendMessage", -556, {"description": "all chats limited", "parameters": {"retry_after": 4}}),
            "global",
        )
        self.assertEqual(
            telegram_retry.classify_429_scope("sendMessage", -556, {"description": "in this group", "parameters": {"migrate_to_chat_id": -100999}}),
            "global",
        )

        # Concurrent global/ambiguous 429s never shorten gate.until.
        gate.defer({"error_code": 429, "description": "Too Many Requests: retry after 8", "parameters": {"retry_after": 8}}, "sendMessage", chat_id=-556)
        first_global = gate.until
        self.assertGreater(first_global, 0.0)
        gate.defer({"error_code": 429, "description": "all chats limited", "parameters": {"retry_after": 1}}, "sendMessage", chat_id=-556)
        self.assertGreaterEqual(gate.until, first_global)

    async def test_global_or_ambiguous_429_waits_all_chats_including_control(self):
        token = f"tok-global-all-{id(self)}"
        clock = _VirtualClock()
        with mock.patch.object(telegram_retry.time, "monotonic", clock.monotonic), \
             mock.patch.object(telegram_retry.asyncio, "sleep", clock.sleep):
            gate = telegram_retry.gate_for(token)
            # chat_id is present, but description carries no chat-scope evidence -> global.
            scope = gate.defer(
                {"error_code": 429, "description": "Too Many Requests: retry after 4", "parameters": {"retry_after": 4}},
                "sendMessage", chat_id=-5569562901,
            )
            self.assertEqual(scope, "global")
            self.assertEqual(gate.chat_until, {})
            self.assertGreater(gate.until, clock.now)

            called_at: dict[str, float] = {}

            async def send_group():
                called_at["group"] = clock.now
                return {"ok": True, "result": {"message_id": 1}}

            async def send_ctrl():
                called_at["ctrl"] = clock.now
                return {"ok": True, "result": {"message_id": 2}}

            await asyncio.gather(
                telegram_retry.request_with_retry(
                    token, "sendMessage", send_group,
                    chat_id=-5569562901, traffic_class=telegram_retry.CLASS_NOTIFICATION,
                ),
                telegram_retry.request_with_retry(
                    token, "sendMessage", send_ctrl,
                    chat_id=1143378073, traffic_class=telegram_retry.CLASS_CONTROL,
                ),
            )
            self.assertGreaterEqual(called_at["group"], 1004.25)
            self.assertGreaterEqual(called_at["ctrl"], 1004.25)

    async def test_different_tokens_are_independent(self):
        tok_a = f"tok-indep-a-{id(self)}"
        tok_b = f"tok-indep-b-{id(self)}"
        telegram_retry.gate_for(tok_a).defer(
            {"error_code": 429, "description": "global", "parameters": {"retry_after": 5}},
            "sendMessage", chat_id=-100,
        )
        res = await asyncio.wait_for(
            telegram_retry.request_with_retry(
                tok_b, "sendMessage",
                lambda: asyncio.sleep(0, result={"ok": True, "result": {"message_id": 1}}),
                chat_id=-100,
            ),
            timeout=0.3,
        )
        self.assertTrue(res["ok"])

    async def test_priority_never_bypasses_429_cooldown(self):
        token = f"tok-prio-cd-{id(self)}"
        clock = _VirtualClock()
        with mock.patch.object(telegram_retry.time, "monotonic", clock.monotonic), \
             mock.patch.object(telegram_retry.asyncio, "sleep", clock.sleep):
            gate = telegram_retry.gate_for(token)
            gate.defer({"error_code": 429, "parameters": {"retry_after": 4}}, "sendMessage", chat_id=123)
            called_at: list[float] = []

            async def req():
                called_at.append(clock.now)
                return {"ok": True, "result": {"message_id": 1}}

            await telegram_retry.request_with_retry(
                token, "sendMessage", req, chat_id=123, traffic_class=telegram_retry.CLASS_CONTROL,
            )
            self.assertGreaterEqual(called_at[0], 1004.25)

    async def test_bounded_concurrency_and_fair_priority_order(self):
        token = f"tok-fair-{id(self)}"
        gate = telegram_retry.gate_for(token)
        gate.group_rate_limit_max = 0
        # Hold legacy lock briefly while enqueueing all tasks so scheduler picks from full queue.
        async with gate.lock:
            active_total = 0
            max_total = 0
            active_per_chat: dict[int, int] = {}
            max_per_chat = 0
            order: list[str] = []

            def make_req(label: str, chat_id: int):
                async def _run():
                    nonlocal active_total, max_total, max_per_chat
                    active_total += 1
                    max_total = max(max_total, active_total)
                    active_per_chat[chat_id] = active_per_chat.get(chat_id, 0) + 1
                    max_per_chat = max(max_per_chat, active_per_chat[chat_id])
                    order.append(label)
                    await asyncio.sleep(0.015)
                    active_per_chat[chat_id] -= 1
                    active_total -= 1
                    return {"ok": True, "result": {"message_id": 1}}
                return _run

            tasks = [
                asyncio.create_task(telegram_retry.request_with_retry(
                    token, "sendMessage", make_req(f"notif-{i}", -100),
                    chat_id=-100, traffic_class=telegram_retry.CLASS_NOTIFICATION,
                ))
                for i in range(4)
            ]
            tasks.extend(
                asyncio.create_task(telegram_retry.request_with_retry(
                    token, "sendMessage", make_req(f"dm-{i}", 200 + i),
                    chat_id=200 + i, traffic_class=telegram_retry.CLASS_DM_OFFER,
                ))
                for i in range(4)
            )
            tasks.extend(
                asyncio.create_task(telegram_retry.request_with_retry(
                    token, "sendMessage", make_req(f"ctrl-{i}", 300 + i),
                    chat_id=300 + i, traffic_class=telegram_retry.CLASS_CONTROL,
                ))
                for i in range(5)
            )
            await asyncio.sleep(0.02)

        await asyncio.gather(*tasks)
        self.assertLessEqual(max_total, telegram_retry.MAX_IN_FLIGHT_PER_TOKEN)
        self.assertLessEqual(max_per_chat, 1)
        # First 3 picks are control commands; then a background item runs before remaining controls (no starvation).
        self.assertTrue(all(lbl.startswith("ctrl-") for lbl in order[:3]), order)
        self.assertFalse(order[3].startswith("ctrl-"), order)
        self.assertEqual(len(order), 13)
        self.assertEqual(gate.in_flight, 0)

    async def test_all_botapi_helpers_route_through_scheduler(self):
        token = f"tok-botapi-all-{id(self)}"
        recorded: list[tuple[str, object, str | None]] = []

        async def fake_request_with_retry(tok, method, req, *, chat_id=None, traffic_class=None):
            recorded.append((method, chat_id, traffic_class))
            return {"ok": True, "result": {"message_id": 55}}

        with mock.patch.object(botapi, "request_with_retry", fake_request_with_retry), \
             mock.patch.object(botapi.urllib.request, "urlopen", return_value=_FakeHTTPResponse({"ok": True, "result": {"message_id": 55}})):
            with telegram_retry.request_context(telegram_retry.CLASS_CONTROL):
                await botapi.send_bot_ping(token, 1143378073, "pong")
            await botapi.send_bot_media(token, -5569562901, kind="photo", filename="a.jpg", mime_type="image/jpeg", data=b"img", caption="hi")
            await botapi.edit_bot_caption(token, -5569562901, 55, "updated")
            await botapi.edit_bot_text(token, -5569562901, 55, "updated text")
            await botapi.delete_bot_message(token, -5569562901, 55)

        self.assertEqual(recorded, [
            ("sendMessage", 1143378073, "control"),
            ("sendPhoto", -5569562901, "notification"),
            ("editMessageCaption", -5569562901, "edit"),
            ("editMessageText", -5569562901, "edit"),
            ("deleteMessage", -5569562901, "edit"),
        ])

    async def test_non_429_timeout_not_replayed_and_releases_slot(self):
        token = f"tok-timeout-{id(self)}"
        calls = 0

        async def fail_timeout():
            nonlocal calls
            calls += 1
            raise TimeoutError("read timed out")

        with self.assertRaises(TimeoutError):
            await telegram_retry.request_with_retry(
                token, "sendMessage", fail_timeout, chat_id=-556,
            )
        self.assertEqual(calls, 1)
        self.assertEqual(telegram_retry.gate_for(token).in_flight, 0)


class GroupRateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_25_new_messages_respect_20_per_minute_and_preserve_all(self):
        token = f"tok-20pm-{id(self)}"
        group_id = -5569562901
        clock = _VirtualClock()
        sent_times: list[tuple[int, float]] = []

        with mock.patch.object(telegram_retry.time, "monotonic", clock.monotonic), \
             mock.patch.object(telegram_retry.asyncio, "sleep", clock.sleep):
            async def send_one(idx: int):
                async def req():
                    sent_times.append((idx, clock.now))
                    return {"ok": True, "result": {"message_id": idx}}
                return await telegram_retry.request_with_retry(
                    token, "sendMessage", req, chat_id=group_id,
                    traffic_class=telegram_retry.CLASS_NOTIFICATION,
                )

            results = await asyncio.gather(*(send_one(i) for i in range(25)))

        self.assertEqual(len(results), 25)
        self.assertEqual(sorted(i for i, _ in sent_times), list(range(25)))
        # Rolling 60s window never exceeds 20 new messages.
        timestamps = sorted(t for _, t in sent_times)
        for i, ts in enumerate(timestamps):
            window_count = sum(1 for other in timestamps if ts - 60.0 < other <= ts)
            self.assertLessEqual(window_count, 20, f"Window exceeded at index {i}: {window_count}")
        stats = telegram_retry.gate_stats(token, destination_id=group_id)
        self.assertGreater(stats["rate_limit_wait_seconds"], 0.0)
        self.assertGreaterEqual(stats["queue_wait_max_seconds"], 59.0)
        self.assertEqual(stats["api_call_count"], 25)

    async def test_edits_not_counted_as_new_messages_but_honor_real_429(self):
        token = f"tok-edit-{id(self)}"
        group_id = -5569562901
        clock = _VirtualClock()
        gate = telegram_retry.gate_for(token)

        with mock.patch.object(telegram_retry.time, "monotonic", clock.monotonic), \
             mock.patch.object(telegram_retry.asyncio, "sleep", clock.sleep):
            # Saturate new-message window with 20 messages.
            for i in range(20):
                await telegram_retry.request_with_retry(
                    token, "sendMessage",
                    lambda i=i: asyncio.sleep(0, result={"ok": True, "result": {"message_id": i}}),
                    chat_id=group_id,
                )
            t_before_edit = clock.now
            await telegram_retry.request_with_retry(
                token, "editMessageCaption",
                lambda: asyncio.sleep(0, result={"ok": True, "result": {"message_id": 1}}),
                chat_id=group_id, traffic_class=telegram_retry.CLASS_EDIT,
            )
            self.assertEqual(clock.now, t_before_edit)
            self.assertEqual(gate.stats(destination_id=group_id)["group_window_used"], 20)

            # A real 429 on editMessageCaption is still honored with full retry_after.
            attempts = 0
            async def edit_429():
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    return {"ok": False, "error_code": 429, "parameters": {"retry_after": 5}}
                return {"ok": True, "result": {"message_id": 1}}

            await telegram_retry.request_with_retry(
                token, "editMessageCaption", edit_429,
                chat_id=group_id, traffic_class=telegram_retry.CLASS_EDIT,
            )
            self.assertEqual(attempts, 2)
            self.assertGreaterEqual(clock.now - t_before_edit, 5.25)

    async def test_post_429_pacing_prevents_immediate_burst(self):
        token = f"tok-post429-{id(self)}"
        group_id = -5569562901
        clock = _VirtualClock()
        sent_at: list[float] = []
        calls = 0

        with mock.patch.object(telegram_retry.time, "monotonic", clock.monotonic), \
             mock.patch.object(telegram_retry.asyncio, "sleep", clock.sleep):
            async def first_429():
                nonlocal calls
                calls += 1
                if calls == 1:
                    return {
                        "ok": False, "error_code": 429,
                        "description": "Too Many Requests: group limit exceeded",
                        "parameters": {"retry_after": 2},
                    }
                sent_at.append(clock.now)
                return {"ok": True, "result": {"message_id": calls}}

            async def second_ok():
                sent_at.append(clock.now)
                return {"ok": True, "result": {"message_id": 99}}

            await telegram_retry.request_with_retry(token, "sendMessage", first_429, chat_id=group_id)
            await telegram_retry.request_with_retry(token, "sendMessage", second_ok, chat_id=group_id)

        self.assertEqual(len(sent_at), 2)
        self.assertGreaterEqual(sent_at[1] - sent_at[0], telegram_retry.GROUP_POST_429_SPACING)


class PrivateOfferQueueSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_offer_queue_uses_central_scheduler_with_dm_offer_class(self):
        token = f"tok-dmq-{id(self)}"
        recorded: list[tuple[str, object, str | None]] = []

        async def fake_rwr(tok, method, req, *, chat_id=None, traffic_class=None):
            recorded.append((method, chat_id, traffic_class))
            return await req()

        api = private_bot.BotAPI(token)
        payload = {"chat_id": 1143378073, "text": "Özel fırsat içeriği"}

        async def prepare(_item):
            return ("sendMessage", payload)

        with mock.patch.object(private_bot, "request_with_retry", fake_rwr), \
             mock.patch.object(api, "_request", return_value={"ok": True, "result": {"message_id": 7}}):
            queue = private_bot.PrivateOfferQueue(api, prepare)
            self.assertTrue(queue.submit({"id": 1}))
            task = asyncio.create_task(queue.run())
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        self.assertEqual(recorded, [("sendMessage", 1143378073, telegram_retry.CLASS_DM_OFFER)])
        self.assertEqual(queue.sent, 1)

    async def test_dm_and_group_share_token_without_starving_each_other(self):
        token = f"tok-dm-group-fair-{id(self)}"
        group_id = -5569562901
        private_id = 1143378073
        order: list[str] = []
        gate = telegram_retry.gate_for(token)
        gate.group_rate_limit_max = 0

        async with gate.lock:
            def mk(label: str):
                async def _req():
                    order.append(label)
                    await asyncio.sleep(0.01)
                    return {"ok": True, "result": {"message_id": 1}}
                return _req

            tasks = [
                asyncio.create_task(telegram_retry.request_with_retry(
                    token, "sendMessage", mk(f"dm-{i}"),
                    chat_id=private_id, traffic_class=telegram_retry.CLASS_DM_OFFER,
                ))
                for i in range(4)
            ]
            tasks.extend(
                asyncio.create_task(telegram_retry.request_with_retry(
                    token, "sendMessage", mk(f"grp-{i}"),
                    chat_id=group_id, traffic_class=telegram_retry.CLASS_NOTIFICATION,
                ))
                for i in range(4)
            )
            await asyncio.sleep(0.02)

        await asyncio.gather(*tasks)
        self.assertEqual(len(order), 8)
        # Round-robin alternates between notification and dm_offer rather than running all DMs first.
        first_two_kinds = {lbl.split("-")[0] for lbl in order[:2]}
        self.assertEqual(first_two_kinds, {"dm", "grp"}, order)


class DeliveryStateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_appstate()

    def tearDown(self):
        _reset_appstate()

    async def test_bot_failure_preserves_account_copy_and_retry_only_retries_bot(self):
        rt = _make_runtime()
        ev = _fake_event(-1001, 501, "Deneme çay 99 TL")
        account_calls = 0
        bot_calls = 0
        deleted_ids: list[list[int]] = []

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            return SimpleNamespace(id=9001, raw_text="Deneme çay 99 TL", entities=[])

        async def fake_notify(_rt, _ev, _src):
            nonlocal bot_calls
            bot_calls += 1
            if bot_calls == 1:
                return False, {}, "HTTP 403: Forbidden"
            return True, {"message_id": 7001, "kind": "text", "text": "hi", "entities": [], "keyboard": None}, ""

        async def fake_delete(_rt, ids, _src):
            deleted_ids.append(list(ids))
            return True

        with mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "notify_offer_with_retry", fake_notify), \
             mock.patch.object(delivery, "delete_account_copy", fake_delete), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            ok1, mode1, info1 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok1)
            self.assertEqual(mode1, "copy")
            self.assertEqual(info1["account_status"], "sent")
            self.assertEqual(info1["bot_status"], "failed")
            self.assertEqual(account_calls, 1)
            self.assertEqual(bot_calls, 1)
            self.assertEqual(appstate.STATS["notification_failed"], 1)
            self.assertEqual(appstate.STATS["forwarded"], 1)

            # Retry deliver(): MUST NOT re-send account copy; MUST retry bot notification.
            ok2, mode2, info2 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok2)
            self.assertEqual(mode2, "copy")
            self.assertEqual(account_calls, 1)
            self.assertEqual(bot_calls, 2)
            self.assertEqual(appstate.STATS["forwarded"], 1)
            self.assertEqual(appstate.STATS["notification_sent"], 1)
            self.assertEqual(info2["bot_status"], "sent")
            self.assertEqual(deleted_ids, [[9001]])

    async def test_ambiguous_media_error_skips_text_fallback_and_blind_replay(self):
        rt = _make_runtime()
        ev = _fake_event(-1001, 601, "Kamera 500 TL")
        ev.message.media = object()
        ping_called = False
        account_calls = 0

        ambiguous_res = botapi.BotSendResult(False, "TimeoutError", message_id=None, ambiguous=True)

        async def fake_send_media(*a, **k):
            return ambiguous_res

        async def fake_send_ping(*a, **k):
            nonlocal ping_called
            ping_called = True
            return botapi.BotSendResult(True, "ok", message_id=123)

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            return SimpleNamespace(id=9100, raw_text="Kamera 500 TL", entities=[])

        async def fake_download(_msg, _kind):
            return b"jpeg"

        rt.client.download_media = fake_download

        with mock.patch.object(delivery, "bot_media_descriptor", return_value={"kind": "photo", "filename": "x.jpg", "mime": "image/jpeg", "size": 100}), \
             mock.patch.object(delivery.botapi, "send_bot_media", fake_send_media), \
             mock.patch.object(delivery.botapi, "send_bot_ping", fake_send_ping), \
             mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            ok1, _, info1 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok1)
            self.assertFalse(ping_called)
            self.assertEqual(info1["account_status"], "sent")
            self.assertEqual(info1["bot_status"], "ambiguous")
            self.assertEqual(appstate.STATS["notification_ambiguous"], 1)

            # Second deliver() must NOT resend account copy AND must NOT retry ambiguous bot send.
            ok2, _, info2 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok2)
            self.assertFalse(ping_called)
            self.assertEqual(account_calls, 1)
            self.assertEqual(info2["bot_status"], "ambiguous")

    async def test_fast_notify_ambiguous_keeps_account_fallback_without_duplicate_bot(self):
        appstate.FAST_NOTIFY = True
        rt = _make_runtime()
        ev = _fake_event(-1001, 602, "Kulaklık 400 TL")
        bot_calls = 0
        account_calls = 0

        async def fake_send_ping(*a, **k):
            nonlocal bot_calls
            bot_calls += 1
            return botapi.BotSendResult(False, "TimeoutError", ambiguous=True)

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            return SimpleNamespace(id=9200, raw_text="Kulaklık 400 TL", entities=[])

        with mock.patch.object(delivery.botapi, "send_bot_ping", fake_send_ping), \
             mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            ok1, _, info1 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok1)
            self.assertEqual(bot_calls, 1)
            self.assertEqual(account_calls, 1)
            self.assertEqual(info1["bot_status"], "ambiguous")

            await delivery.deliver(rt, ev, "TestKaynak")
            self.assertEqual(bot_calls, 1)
            self.assertEqual(account_calls, 1)

    async def test_botapi_classifies_timeout_as_ambiguous_and_http_403_as_non_ambiguous(self):
        with mock.patch.object(botapi.urllib.request, "urlopen", side_effect=TimeoutError("timed out")):
            ok_to, _, _, amb_to = await botapi._bot_api_request_detailed("tok-amb", "sendMessage", payload=b"{}", content_type="application/json", what="test", chat_id=-100)
        self.assertFalse(ok_to)
        self.assertTrue(amb_to)

        http_err = urllib.error.HTTPError("https://api.telegram.org", 403, "Forbidden", {}, io.BytesIO(b'{"description":"bot blocked"}'))
        with mock.patch.object(botapi.urllib.request, "urlopen", side_effect=http_err):
            ok_403, _, _, amb_403 = await botapi._bot_api_request_detailed("tok-amb", "sendMessage", payload=b"{}", content_type="application/json", what="test", chat_id=-100)
        self.assertFalse(ok_403)
        self.assertFalse(amb_403)

    async def test_cancel_during_bot_notification_preserves_account_sent(self):
        rt = _make_runtime()
        ev = _fake_event(-1001, 603, "Monitör 3000 TL")
        account_calls = 0

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            return SimpleNamespace(id=9300, raw_text="Monitör 3000 TL", entities=[])

        async def fake_notify_cancel(*_a, **_k):
            raise asyncio.CancelledError()

        with mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "notify_offer_with_retry", fake_notify_cancel), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            with self.assertRaises(asyncio.CancelledError):
                await delivery.deliver(rt, ev, "TestKaynak")

        state = appstate.DELIVERY_STATE[(-1001, 603)]
        self.assertEqual(state["account_status"], "sent")
        self.assertEqual(state["bot_status"], "ambiguous")
        self.assertEqual(account_calls, 1)

    async def test_fast_notify_ambiguous_with_account_failure_never_replays_bot(self):
        appstate.FAST_NOTIFY = True
        rt = _make_runtime()
        ev = _fake_event(-1001, 604, "Klavye 850 TL")
        bot_calls = 0
        account_calls = 0
        fail_account = True

        async def fake_send_ping(*_a, **_k):
            nonlocal bot_calls
            bot_calls += 1
            return botapi.BotSendResult(False, "TimeoutError", ambiguous=True)

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            if fail_account:
                raise RuntimeError("telethon down")
            return SimpleNamespace(id=9400, raw_text="Klavye 850 TL", entities=[])

        with mock.patch.object(delivery.botapi, "send_bot_ping", fake_send_ping), \
             mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            # Attempt 1: bot ambiguous + account copy fails.
            ok1, _, _ = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertFalse(ok1)
            self.assertEqual(bot_calls, 1)
            self.assertEqual(account_calls, 1)
            state1 = appstate.DELIVERY_STATE[(-1001, 604)]
            self.assertEqual(state1["account_status"], "failed")
            self.assertEqual(state1["bot_status"], "ambiguous")
            self.assertEqual(state1["bot_attempts"], 1)
            self.assertEqual(appstate.STATS["notification_ambiguous"], 1)

            # Attempt 2: account copy retried (still failing), bot NOT replayed.
            ok2, _, _ = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertFalse(ok2)
            self.assertEqual(bot_calls, 1)
            self.assertEqual(account_calls, 2)
            state2 = appstate.DELIVERY_STATE[(-1001, 604)]
            self.assertEqual(state2["account_status"], "failed")
            self.assertEqual(state2["bot_status"], "ambiguous")
            self.assertEqual(state2["bot_attempts"], 1)
            self.assertEqual(appstate.STATS["notification_ambiguous"], 1)

            # Attempt 3: account copy succeeds, bot STILL NOT replayed.
            fail_account = False
            ok3, _, info3 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok3)
            self.assertEqual(bot_calls, 1)
            self.assertEqual(account_calls, 3)
            self.assertEqual(info3["account_status"], "sent")
            self.assertEqual(info3["bot_status"], "ambiguous")

            # Attempt 4: neither account copy nor bot replayed.
            ok4, _, info4 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok4)
            self.assertEqual(bot_calls, 1)
            self.assertEqual(account_calls, 3)
            self.assertEqual(info4["account_status"], "sent")
            self.assertEqual(info4["bot_status"], "ambiguous")

    async def test_fast_notify_definite_failure_distinct_from_ambiguous_on_retry(self):
        appstate.FAST_NOTIFY = True
        rt = _make_runtime()
        ev = _fake_event(-1001, 605, "Mouse 450 TL")
        bot_calls = 0
        account_calls = 0

        async def fake_send_ping(*_a, **_k):
            nonlocal bot_calls
            bot_calls += 1
            if bot_calls == 1:
                return botapi.BotSendResult(False, "HTTP 403: Forbidden", ambiguous=False)
            return botapi.BotSendResult(True, "ok", message_id=7500, ambiguous=False)

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            raise RuntimeError("telethon down")

        with mock.patch.object(delivery.botapi, "send_bot_ping", fake_send_ping), \
             mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            ok1, _, _ = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertFalse(ok1)
            self.assertEqual(appstate.DELIVERY_STATE[(-1001, 605)]["bot_status"], "failed")
            self.assertEqual(appstate.DELIVERY_STATE[(-1001, 605)]["account_status"], "failed")
            self.assertEqual(appstate.STATS["notification_ambiguous"], 0)

            # Definite bot failure is allowed to retry on next deliver().
            ok2, mode2, info2 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok2)
            self.assertEqual(mode2, "bot")
            self.assertEqual(bot_calls, 2)
            self.assertEqual(account_calls, 1)
            self.assertEqual(info2["bot_status"], "sent")
            self.assertEqual(appstate.DELIVERY_STATE[(-1001, 605)]["bot_attempts"], 2)

    async def test_fast_notify_cancel_persists_ambiguous_and_blocks_bot_replay(self):
        appstate.FAST_NOTIFY = True
        rt = _make_runtime()
        ev = _fake_event(-1001, 606, "Hoparlör 700 TL")
        bot_calls = 0
        account_calls = 0

        async def fake_notify(_rt, _ev, _src):
            nonlocal bot_calls
            bot_calls += 1
            raise asyncio.CancelledError()

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            return SimpleNamespace(id=9600, raw_text="Hoparlör 700 TL", entities=[])

        with mock.patch.object(delivery, "notify_offer_with_retry", fake_notify), \
             mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            with self.assertRaises(asyncio.CancelledError):
                await delivery.deliver(rt, ev, "TestKaynak")
            self.assertEqual(appstate.DELIVERY_STATE[(-1001, 606)]["bot_status"], "ambiguous")
            self.assertEqual(bot_calls, 1)

            ok2, mode2, info2 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok2)
            self.assertEqual(mode2, "copy")
            self.assertEqual(bot_calls, 1)
            self.assertEqual(account_calls, 1)
            self.assertEqual(info2["bot_status"], "ambiguous")

    async def test_existing_503_retry_after_account_success_never_resends_account_copy(self):
        rt = _make_runtime()
        ev = _fake_event(-1001, 607, "SSD 1500 TL")
        account_calls = 0
        ping_calls = 0

        async def fake_send_account(_rt, _mode, _ev):
            nonlocal account_calls
            account_calls += 1
            return SimpleNamespace(id=9700, raw_text="SSD 1500 TL", entities=[])

        async def fake_send_ping(*_a, **_k):
            nonlocal ping_calls
            ping_calls += 1
            if ping_calls <= 3:
                return botapi.BotSendResult(False, "HTTP 503: Service Unavailable", ambiguous=False)
            return botapi.BotSendResult(True, "ok", message_id=7700, ambiguous=False)

        with mock.patch.object(delivery, "send_account_with_retry", fake_send_account), \
             mock.patch.object(delivery.botapi, "send_bot_ping", fake_send_ping), \
             mock.patch.object(delivery.asyncio, "sleep", return_value=None), \
             mock.patch.object(delivery, "enqueue_private_offer", lambda *a, **k: None):
            ok1, _, info1 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok1)
            self.assertEqual(account_calls, 1)
            self.assertEqual(ping_calls, 3)  # initial + 2 retries inside notify_offer_with_retry
            self.assertEqual(info1["bot_status"], "pending_retry")
            self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 1)

            # Aynı mesaj tekrar gelir: retry işi kuyrukta olduğu için deliver()
            # paralel bildirim göndermez, mevcut pending durumu döndürür.
            ok2, _, info2 = await delivery.deliver(rt, ev, "TestKaynak")
            self.assertTrue(ok2)
            self.assertEqual(account_calls, 1)
            self.assertEqual(ping_calls, 3)
            self.assertEqual(info2["bot_status"], "pending_retry")

            # Nihai başarıyı yalnızca retry worker'ı üretir (4. mantıksal deneme).
            processed = await delivery.process_notify_retries(_make_runtime())
            self.assertEqual(processed, 1)
            self.assertEqual(account_calls, 1)
            self.assertEqual(ping_calls, 4)
            self.assertEqual(appstate.DELIVERY_STATE[(-1001, 607)]["bot_status"], "sent")
            self.assertEqual(len(appstate.NOTIFY_RETRY_QUEUE), 0)


class StatusReportMetricsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_appstate()

    def tearDown(self):
        _reset_appstate()

    async def test_durum_reports_concise_queue_bot_and_separated_stages(self):
        appstate.STATS.update({
            "seen": 50,
            "filtered_out": 20,
            "blank_skipped": 5,
            "no_product_link": 3,
            "matched": 22,
            "deduped": 4,
            "forwarded": 18,
            "failed": 0,
            "notification_sent": 15,
            "notification_failed": 3,
            "notification_ambiguous": 1,
        })
        appstate.DELIVERY_TELEMETRY.update({
            "active_tasks": 2,
            "pending_tasks": 8,
            "deferred_by_capacity": 1,
            "slot_wait_count": 4,
            "slot_wait_total_seconds": 6.0,
            "slot_wait_max_seconds": 2.5,
        })
        appstate.DELIVERY_STATE[(-1001, 1)] = {"account_status": "sent", "bot_status": "failed"}
        appstate.DELIVERY_STATE[(-1001, 2)] = {"account_status": "sent", "bot_status": "ambiguous"}
        # "Tekrar bekleyen" yalnızca bot pending_retry kaydından gelir (failed
        # sayaç dışı): sabit satır "tekrar bekleyen 1" bu kayıttan sayılmaya devam eder.
        appstate.DELIVERY_STATE[(-1001, 3)] = {"account_status": "sent", "bot_status": "pending_retry"}
        appstate.PENDING_TASK_TIMESTAMPS[(-1001, 10)] = telegram_retry.time.monotonic() - 3.5

        gate = telegram_retry.gate_for(appstate.NOTIFY_BOT_TOKEN)
        for cid in (-100, -200, -300, -400, -500, -600, -700):
            gate.defer(
                {
                    "error_code": 429,
                    "description": "Too Many Requests: group limit exceeded",
                    "parameters": {"retry_after": 5},
                },
                "sendMessage", chat_id=cid,
            )

        text = statusreport.build_status_text({"source_chats": []}, connected=True)
        for required in (
            "Görülen: 50",
            "Filtre dışı: 20",
            "İçeriksiz: 5",
            "Eşleşen: 22",
            "Birleştirilen: 4",
            "İletilen: 18",
            "Bot bildirimi: başarılı 15 · başarısız 3 (belirsiz 1) · tekrar bekleyen 1 · belirsiz durum 1",
            "Teslim kuyruğu: aktif 2/4 · bekleyen 8/128",
            "kapasite erteleme 1",
            "Bot API hız sınırı: 429=7",
            "(+2)",
            "Hızlı tarama:",
        ):
            self.assertIn(required, text)
        self.assertNotIn("kayıp", text.casefold())
        self.assertLessEqual(len(text.splitlines()), 25)


class BurstAndShutdownTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_appstate()

    def tearDown(self):
        _reset_appstate()

    async def test_30_message_burst_with_429_control_and_20pm_cap_zero_loss_zero_dup(self):
        token = f"tok-burst-{id(self)}"
        group_id = -5569562901
        private_id = 1143378073
        rt = _make_runtime()
        slots = asyncio.Semaphore(4)
        clock = _VirtualClock()
        delivered_ids: list[tuple[int, int]] = []
        send_times: list[float] = []
        ctrl_responded_at: float | None = None
        first_429_done = False

        with mock.patch.object(telegram_retry.time, "monotonic", clock.monotonic), \
             mock.patch.object(telegram_retry.asyncio, "sleep", clock.sleep):
            async def handler(_rt, ev):
                nonlocal first_429_done
                async def req():
                    nonlocal first_429_done
                    if not first_429_done and ev.id == 5:
                        first_429_done = True
                        return {
                            "ok": False, "error_code": 429,
                            "description": "Too Many Requests: group limit exceeded",
                            "parameters": {"retry_after": 3},
                        }
                    send_times.append(clock.now)
                    delivered_ids.append((ev.chat_id, ev.id))
                    return {"ok": True, "result": {"message_id": ev.id}}

                await telegram_retry.request_with_retry(
                    token, "sendMessage", req, chat_id=group_id,
                    traffic_class=telegram_retry.CLASS_NOTIFICATION,
                )

            tasks = []
            for idx in range(30):
                src = -1001 if idx % 2 == 0 else -1002
                t = listener.dispatch_poll_event(rt, _fake_event(src, idx + 1, fast_poll=True), slots, on_event=handler)
                self.assertIsNotNone(t)
                tasks.append(t)

            # Fire a private control reply during the group burst/429.
            async def ctrl_req():
                nonlocal ctrl_responded_at
                ctrl_responded_at = clock.now
                return {"ok": True, "result": {"message_id": 999}}

            ctrl_task = asyncio.create_task(
                telegram_retry.request_with_retry(
                    token, "sendMessage", ctrl_req, chat_id=private_id,
                    traffic_class=telegram_retry.CLASS_CONTROL,
                )
            )
            await asyncio.gather(*tasks, ctrl_task)

        self.assertEqual(len(delivered_ids), 30)
        self.assertEqual(len(set(delivered_ids)), 30)
        self.assertIsNotNone(ctrl_responded_at)
        self.assertLess(ctrl_responded_at, max(send_times))
        # Verify rolling 60s window never exceeded 20 new group messages.
        for ts in send_times:
            self.assertLessEqual(sum(1 for t in send_times if ts - 60.0 < t <= ts), 20)
        self.assertEqual(len(appstate.SOURCE_PENDING_TASKS), 0)
        self.assertEqual(appstate.DELIVERY_TELEMETRY["active_tasks"], 0)
        self.assertEqual(appstate.DELIVERY_TELEMETRY["pending_tasks"], 0)
        self.assertEqual(telegram_retry.gate_for(token).in_flight, 0)

    def test_existing_filters_unchanged(self):
        self.assertTrue(matches("Sıcak çay fırsatı 50 TL", ["çay"], ["çekiliş"], "any", include_enabled=True, exclude_enabled=True))
        self.assertFalse(matches("Sıcak çay çekiliş", ["çay"], ["çekiliş"], "any", include_enabled=True, exclude_enabled=True))

    async def test_cursor_not_advanced_for_failed_or_deferred_message(self):
        chat_id = -1001
        pollcursor._cursor_ensure(chat_id)["cursor"] = 10
        pollcursor._cursor_mark_pending(chat_id, 11)
        pollcursor._cursor_mark_failed(chat_id, 11)
        pollcursor._cursor_mark_success(chat_id, 12)
        self.assertEqual(pollcursor._cursor_ensure(chat_id)["cursor"], 10)
        # Once 11 succeeds, cursor advances across both 11 and 12.
        pollcursor._cursor_mark_success(chat_id, 11)
        self.assertEqual(pollcursor._cursor_ensure(chat_id)["cursor"], 12)


if __name__ == "__main__":
    unittest.main()
