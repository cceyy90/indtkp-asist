"""Central Bot API scheduler and 429 backpressure per event loop and token.

Only an explicit 429 rejection is retried. Timeouts/connection errors are NOT
replayed: Telegram may already have accepted that message.

Key guarantees:
- Per-token coordination is independent across different bot tokens.
- Per-chat 429 cooldowns are kept per ``chat_id`` for chat-scoped methods so a
  group flood wait does not stall private control command replies (and vice
  versa). Global or ambiguous-scope 429s fall back to the token-wide deadline.
- Cooldown and group rate-limit waits never hold the dispatch slot or lock.
- Per-token concurrency is bounded (max 2 active calls, max 1 per chat) to
  avoid burst stampedes while letting a fast control reply bypass a slow upload
  to another chat.
- Traffic classes (control, notification, dm_offer, edit) use bounded priority
  with round-robin fairness so no class indefinitely starves another. Priority
  never bypasses a 429 cooldown or the group 20/min new-message limit.
- Group new-message methods obey a rolling 20 messages / 60s cap per group;
  edits and deletes are not counted as new messages, though real 429 responses
  from Telegram are always honored with their full ``retry_after`` delay.
- State is per event loop and token; no credentials or message text are logged
  or persisted.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import logging
import math
import re
import time
import weakref
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterator

log = logging.getLogger(__name__)

# Traffic classes for central scheduling.
CLASS_CONTROL = "control"
CLASS_NOTIFICATION = "notification"
CLASS_DM_OFFER = "dm_offer"
CLASS_EDIT = "edit"

VALID_CLASSES = frozenset({CLASS_CONTROL, CLASS_NOTIFICATION, CLASS_DM_OFFER, CLASS_EDIT})
_BG_ORDER = (CLASS_NOTIFICATION, CLASS_DM_OFFER, CLASS_EDIT)

# Maximum consecutive control requests served before yielding one turn to an
# eligible background request (notification / dm_offer / edit).
CONTROL_BURST_LIMIT = 3

# Bounded concurrency per bot token (never held while sleeping on 429 / pacing).
MAX_IN_FLIGHT_PER_TOKEN = 2

# Telegram group limit for new messages (edit/delete calls are excluded from
# this counter, though any 429 returned by Telegram is always obeyed).
GROUP_RATE_LIMIT_MAX = 20
GROUP_RATE_LIMIT_WINDOW = 60.0

# Post-429 sequential spacing to prevent a burst immediately when a cooldown ends.
GROUP_POST_429_SPACING = 3.0
PRIVATE_POST_429_SPACING = 1.0
POST_429_PACING_DURATION = 60.0

_NEW_MESSAGE_METHODS = frozenset({
    "sendMessage",
    "sendPhoto",
    "sendVideo",
    "sendDocument",
    "sendAnimation",
    "sendAudio",
    "sendVoice",
    "sendSticker",
    "sendMediaGroup",
    "copyMessage",
    "forwardMessage",
})

_CHAT_SCOPED_METHODS = _NEW_MESSAGE_METHODS | frozenset({
    "editMessageText",
    "editMessageCaption",
    "editMessageReplyMarkup",
    "deleteMessage",
})

_GLOBAL_LIMIT_MARKERS = (
    "global",
    "all chats",
    "across chats",
    "multiple chats",
    "other chats",
    "too many broadcasts",
    "broadcast",
    "bot-wide",
    "bot wide",
    "token limit",
    "overall",
    "server flood",
)

_CHAT_LIMIT_MARKERS = (
    "in this chat",
    "in this group",
    "in this supergroup",
    "in this channel",
    "to this chat",
    "to this group",
    "to this supergroup",
    "to this channel",
    "for this chat",
    "for this group",
    "for this supergroup",
    "for this channel",
    "in the chat",
    "in the group",
    "same chat",
    "same group",
    "this chat",
    "this group",
    "this supergroup",
    "this channel",
    "group limit",
    "group chat limit",
    "chat limit",
    "group_limit",
    "chat_limit",
    "per chat",
    "per-chat",
    "per group",
    "per-group",
    "slowmode",
    "slow mode",
    "too many requests in chat",
    "too many messages in chat",
    "too many messages in channel",
    "flood control exceeded in chat",
    "flood control exceeded for chat",
)

_CURRENT_REQUEST_CLASS: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "telegram_retry_request_class", default=None,
)


@contextlib.contextmanager
def request_context(traffic_class: str) -> Iterator[None]:
    """Tag outgoing Bot API calls in the current coroutine with a traffic class."""
    normalized = traffic_class if traffic_class in VALID_CLASSES else CLASS_NOTIFICATION
    token = _CURRENT_REQUEST_CLASS.set(normalized)
    try:
        yield
    finally:
        _CURRENT_REQUEST_CLASS.reset(token)


def current_request_class(default: str = CLASS_NOTIFICATION) -> str:
    value = _CURRENT_REQUEST_CLASS.get()
    return value if value in VALID_CLASSES else default


def normalize_chat_key(chat_id: int | str | None) -> int | str | None:
    """Normalize chat_id to int when numeric so -556 and '-556' share one bucket."""
    if chat_id is None or isinstance(chat_id, bool):
        return None
    if isinstance(chat_id, int):
        return chat_id
    if isinstance(chat_id, str):
        stripped = chat_id.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError:
            return stripped
    return None


def _is_group_chat(chat_key: int | str | None) -> bool:
    return isinstance(chat_key, int) and chat_key < 0


def _retry_after_seconds(body: dict[str, Any]) -> float:
    parameters = body.get("parameters")
    delay = parameters.get("retry_after", 1) if isinstance(parameters, dict) else 1
    if isinstance(delay, bool) or not isinstance(delay, (int, float)) or not math.isfinite(delay) or delay < 0:
        delay = 1
    # Telegram's deadline is a minimum, not a capped retry budget.
    return float(delay) + 0.25


def classify_429_scope(method: str, chat_id: int | str | None, body: dict[str, Any]) -> str:
    """Return ``'chat'`` only when the 429 carries positive chat-scope evidence.

    Presence of ``chat_id`` or absence of global wording does NOT prove a 429
    is chat-scoped (for example, bare ``"Too Many Requests: retry after N"``
    can reflect a token-wide limit). Unknown or ambiguous responses fail safe
    to ``'global'``.
    """
    chat_key = normalize_chat_key(chat_id)
    if chat_key is None or method not in _CHAT_SCOPED_METHODS:
        return "global"
    parameters = body.get("parameters")
    if isinstance(parameters, dict) and parameters.get("migrate_to_chat_id") is not None:
        return "global"
    description = str(body.get("description") or "").casefold()
    if not description:
        return "global"
    if any(marker in description for marker in _GLOBAL_LIMIT_MARKERS):
        return "global"
    if any(marker in description for marker in _CHAT_LIMIT_MARKERS):
        return "chat"
    if re.search(rf"(?<![\w-])chat(?:_id)?[:=\s]+{re.escape(str(chat_key))}(?![\w-])", description):
        return "chat"
    return "global"


@dataclass
class _QueuedRequest:
    seq: int
    traffic_class: str
    method: str
    chat_key: int | str | None
    is_group_new_message: bool
    enqueued_at: float
    in_cooldown_sleep: bool = False
    waited_cooldown_deadline: float = 0.0
    waited_group_deadline: float = 0.0


@dataclass
class RetryGate:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    until: float = 0.0
    chat_until: dict[int | str, float] = field(default_factory=dict)
    chat_in_flight: set[int | str] = field(default_factory=set)
    in_flight: int = 0
    max_in_flight: int = MAX_IN_FLIGHT_PER_TOKEN
    group_rate_limit_max: int | None = None
    group_rate_limit_window: float | None = None
    group_send_times: dict[int | str, collections.deque[float]] = field(default_factory=dict)
    # Post-429 pacing window per chat: chat_key -> monotonic expiry time
    chat_pacing_until: dict[int | str, float] = field(default_factory=dict)
    chat_last_dispatch_at: dict[int | str, float] = field(default_factory=dict)
    _waiting: list[_QueuedRequest] = field(default_factory=list)
    _waiter_event: asyncio.Event | None = None
    _next_seq: int = 0
    _consecutive_control: int = 0
    _last_bg_class: str = CLASS_DM_OFFER
    # Ölçümleme sayaçları: token/mesaj içeriği tutulmaz.
    rate_limit_count: int = 0
    retry_wait_seconds: float = 0.0
    lock_wait_seconds: float = 0.0
    cooldown_wait_seconds: float = 0.0
    rate_limit_wait_seconds: float = 0.0
    rate_limit_waiting: int = 0
    rate_limits_by_method: dict[str, int] = field(default_factory=dict)
    rate_limits_by_chat: dict[str, int] = field(default_factory=dict)
    queue_wait_count: int = 0
    queue_wait_total_seconds: float = 0.0
    queue_wait_max_seconds: float = 0.0
    api_call_count: int = 0
    api_call_total_seconds: float = 0.0
    api_call_max_seconds: float = 0.0
    by_class_sent: dict[str, int] = field(default_factory=dict)
    _last_429_scope: str = ""

    def _effective_group_limit(self) -> tuple[int, float]:
        max_count = GROUP_RATE_LIMIT_MAX if self.group_rate_limit_max is None else self.group_rate_limit_max
        window = GROUP_RATE_LIMIT_WINDOW if self.group_rate_limit_window is None else self.group_rate_limit_window
        return int(max_count), float(window)

    def _event(self) -> asyncio.Event:
        if self._waiter_event is None:
            self._waiter_event = asyncio.Event()
        return self._waiter_event

    def _wake_waiters(self) -> None:
        event = self._waiter_event
        self._waiter_event = asyncio.Event()
        if event is not None:
            event.set()

    def deadline_for(self, chat_id: int | str | None = None) -> float:
        chat_key = normalize_chat_key(chat_id)
        deadline = self.until
        if chat_key is not None:
            deadline = max(deadline, self.chat_until.get(chat_key, 0.0))
        return deadline

    def _prune_group_times(self, chat_key: int | str, now: float) -> collections.deque[float]:
        _, window = self._effective_group_limit()
        dq = self.group_send_times.setdefault(chat_key, collections.deque())
        cutoff = now - max(0.0, window)
        while dq and dq[0] <= cutoff:
            dq.popleft()
        return dq

    def _group_or_pacing_deadline(self, req: _QueuedRequest, now: float) -> float:
        if req.chat_key is None:
            return 0.0
        deadline = 0.0
        if req.is_group_new_message:
            max_count, window = self._effective_group_limit()
            if max_count > 0 and window > 0:
                dq = self._prune_group_times(req.chat_key, now)
                if len(dq) >= max_count:
                    deadline = max(deadline, dq[0] + window)
        # Post-429 smoothing: prevent immediate burst after a chat cooldown ends.
        pacing_expiry = self.chat_pacing_until.get(req.chat_key, 0.0)
        if pacing_expiry > now:
            last_sent = self.chat_last_dispatch_at.get(req.chat_key, 0.0)
            if last_sent > 0.0:
                spacing = GROUP_POST_429_SPACING if _is_group_chat(req.chat_key) else PRIVATE_POST_429_SPACING
                deadline = max(deadline, last_sent + spacing)
        elif req.chat_key in self.chat_pacing_until:
            self.chat_pacing_until.pop(req.chat_key, None)
        return deadline

    def _is_eligible(self, req: _QueuedRequest, now: float) -> bool:
        if req.in_cooldown_sleep:
            return False
        if self.in_flight >= self.max_in_flight:
            return False
        if req.chat_key is not None and req.chat_key in self.chat_in_flight:
            return False
        cd_deadline = self.deadline_for(req.chat_key)
        if cd_deadline > now and cd_deadline > req.waited_cooldown_deadline:
            return False
        rl_deadline = self._group_or_pacing_deadline(req, now)
        if rl_deadline > now and rl_deadline > req.waited_group_deadline:
            return False
        return True

    def _pick_next_eligible(self, now: float) -> _QueuedRequest | None:
        if self.in_flight >= self.max_in_flight:
            return None
        buckets: dict[str, list[_QueuedRequest]] = {
            CLASS_CONTROL: [],
            CLASS_NOTIFICATION: [],
            CLASS_DM_OFFER: [],
            CLASS_EDIT: [],
        }
        for req in self._waiting:
            if self._is_eligible(req, now):
                buckets[req.traffic_class].append(req)
        for items in buckets.values():
            items.sort(key=lambda item: item.seq)

        has_control = bool(buckets[CLASS_CONTROL])
        has_bg = any(buckets[cls] for cls in _BG_ORDER)
        if has_control and (self._consecutive_control < CONTROL_BURST_LIMIT or not has_bg):
            return buckets[CLASS_CONTROL][0]
        if has_bg:
            start = (_BG_ORDER.index(self._last_bg_class) + 1) % len(_BG_ORDER)
            for offset in range(len(_BG_ORDER)):
                cls = _BG_ORDER[(start + offset) % len(_BG_ORDER)]
                if buckets[cls]:
                    return buckets[cls][0]
        if has_control:
            return buckets[CLASS_CONTROL][0]
        return None

    def _commit_pick(self, req: _QueuedRequest, now: float) -> None:
        if req.traffic_class == CLASS_CONTROL:
            self._consecutive_control += 1
        else:
            self._consecutive_control = 0
            self._last_bg_class = req.traffic_class
        self._waiting.remove(req)
        self.in_flight += 1
        if req.chat_key is not None:
            self.chat_in_flight.add(req.chat_key)
            self.chat_last_dispatch_at[req.chat_key] = now
        if req.is_group_new_message and req.chat_key is not None:
            dq = self._prune_group_times(req.chat_key, now)
            dq.append(now)
        queue_wait = max(0.0, now - req.enqueued_at)
        self.queue_wait_count += 1
        self.queue_wait_total_seconds += queue_wait
        if queue_wait > self.queue_wait_max_seconds:
            self.queue_wait_max_seconds = queue_wait
        self.by_class_sent[req.traffic_class] = self.by_class_sent.get(req.traffic_class, 0) + 1

    def stats(self, *, destination_id: int | str | None = None) -> dict[str, Any]:
        now = time.monotonic()
        active_cooldowns: dict[str, float] = {}
        if self.until > now:
            active_cooldowns["global"] = round(self.until - now, 2)
        for cid, deadline in list(self.chat_until.items()):
            remaining = deadline - now
            if remaining > 0:
                active_cooldowns[str(cid)] = round(remaining, 2)
        group_window_used = 0
        group_window_max, _ = self._effective_group_limit()
        dest_key = normalize_chat_key(destination_id)
        if dest_key is not None and dest_key in self.group_send_times:
            group_window_used = len(self._prune_group_times(dest_key, now))
        avg_queue = (self.queue_wait_total_seconds / self.queue_wait_count) if self.queue_wait_count else 0.0
        avg_api = (self.api_call_total_seconds / self.api_call_count) if self.api_call_count else 0.0
        return {
            "rate_limit_count": self.rate_limit_count,
            "retry_wait_seconds": round(self.retry_wait_seconds, 2),
            "lock_wait_seconds": round(self.lock_wait_seconds, 2),
            "cooldown_wait_seconds": round(self.cooldown_wait_seconds, 2),
            "rate_limit_wait_seconds": round(self.rate_limit_wait_seconds, 2),
            "rate_limit_waiting": self.rate_limit_waiting,
            "in_flight": self.in_flight,
            "max_in_flight": self.max_in_flight,
            "waiting_count": len(self._waiting),
            "queue_wait_count": self.queue_wait_count,
            "queue_wait_avg_seconds": round(avg_queue, 3),
            "queue_wait_max_seconds": round(self.queue_wait_max_seconds, 3),
            "api_call_count": self.api_call_count,
            "api_call_avg_seconds": round(avg_api, 3),
            "api_call_max_seconds": round(self.api_call_max_seconds, 3),
            "rate_limits_by_method": dict(self.rate_limits_by_method),
            "rate_limits_by_chat": dict(self.rate_limits_by_chat),
            "active_cooldowns": active_cooldowns,
            "group_window_used": group_window_used,
            "group_window_max": group_window_max,
            "by_class_sent": dict(self.by_class_sent),
        }

    async def wait(self, chat_id: int | str | None = None) -> None:
        while True:
            deadline = self.deadline_for(chat_id)
            delay = deadline - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            # Recheck in case another coroutine extended the global or chat deadline.
            if self.deadline_for(chat_id) <= deadline:
                return

    def defer(
        self,
        body: dict,
        method: str = "unknown",
        *,
        chat_id: int | str | None = None,
    ) -> str:
        wait_seconds = _retry_after_seconds(body)
        now = time.monotonic()
        deadline = now + wait_seconds
        scope = classify_429_scope(method, chat_id, body)
        chat_key = normalize_chat_key(chat_id)
        if scope == "chat" and chat_key is not None:
            self.chat_until[chat_key] = max(self.chat_until.get(chat_key, 0.0), deadline)
            # Reset last dispatch timestamp so the first retry after retry_after
            # does not add extra spacing, while subsequent sends are paced smoothly.
            self.chat_last_dispatch_at[chat_key] = 0.0
            self.chat_pacing_until[chat_key] = max(
                self.chat_pacing_until.get(chat_key, 0.0),
                self.chat_until[chat_key] + POST_429_PACING_DURATION,
            )
            scope_key = str(chat_key)
        else:
            self.until = max(self.until, deadline)
            scope_key = "global"
            scope = "global"
        self._last_429_scope = scope
        method_key = method if isinstance(method, str) and method else "unknown"
        self.rate_limit_count += 1
        self.retry_wait_seconds += wait_seconds
        self.rate_limits_by_method[method_key] = self.rate_limits_by_method.get(method_key, 0) + 1
        self.rate_limits_by_chat[scope_key] = self.rate_limits_by_chat.get(scope_key, 0) + 1
        log.warning(
            "Bot API hız sınırı (metot=%s, kapsam=%s): %.2f sn beklenip aynı istek yeniden denenecek. "
            "[bu oturumda 429=%d, toplam retry bekleme=%.1f sn]",
            method_key, scope_key, wait_seconds, self.rate_limit_count, self.retry_wait_seconds,
        )
        self._wake_waiters()
        return scope

    async def _wait_for_slot(self, req: _QueuedRequest) -> None:
        self._waiting.append(req)
        rate_wait_marked = False
        acquired = False
        try:
            while True:
                # Honor an externally held legacy gate.lock without ever holding it
                # ourselves across I/O or cooldown sleeps.
                if self.lock.locked():
                    lock_started = time.monotonic()
                    async with self.lock:
                        pass
                    self.lock_wait_seconds += time.monotonic() - lock_started
                    continue

                now = time.monotonic()
                cd_deadline = self.deadline_for(req.chat_key)
                if cd_deadline > now and cd_deadline > req.waited_cooldown_deadline:
                    req.in_cooldown_sleep = True
                    req.waited_cooldown_deadline = cd_deadline
                    wait_started = now
                    try:
                        await self.wait(req.chat_key)
                    finally:
                        self.cooldown_wait_seconds += max(0.0, time.monotonic() - wait_started)
                        req.in_cooldown_sleep = False
                    self._wake_waiters()
                    continue

                rl_deadline = self._group_or_pacing_deadline(req, now)
                if rl_deadline > now and rl_deadline > req.waited_group_deadline:
                    delay = rl_deadline - now
                    req.in_cooldown_sleep = True
                    req.waited_group_deadline = rl_deadline
                    if not rate_wait_marked:
                        rate_wait_marked = True
                        self.rate_limit_waiting += 1
                    wait_started = now
                    try:
                        await asyncio.sleep(delay)
                    finally:
                        self.rate_limit_wait_seconds += max(0.0, time.monotonic() - wait_started)
                        req.in_cooldown_sleep = False
                    self._wake_waiters()
                    continue

                chosen = self._pick_next_eligible(now)
                if chosen is req:
                    self._commit_pick(req, now)
                    acquired = True
                    if self.in_flight < self.max_in_flight:
                        self._wake_waiters()
                    return

                # Another eligible request or active slot holds capacity right now.
                event = self._event()
                wait_started = time.monotonic()
                await event.wait()
                self.lock_wait_seconds += max(0.0, time.monotonic() - wait_started)
        finally:
            if rate_wait_marked:
                self.rate_limit_waiting = max(0, self.rate_limit_waiting - 1)
            if not acquired and req in self._waiting:
                self._waiting.remove(req)
                self._wake_waiters()

    def _release_slot(self, chat_key: int | str | None, io_elapsed: float) -> None:
        self.in_flight = max(0, self.in_flight - 1)
        if chat_key is not None:
            self.chat_in_flight.discard(chat_key)
        self.api_call_count += 1
        self.api_call_total_seconds += max(0.0, io_elapsed)
        if io_elapsed > self.api_call_max_seconds:
            self.api_call_max_seconds = io_elapsed
        self._wake_waiters()


_GATES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def gate_for(token: str) -> RetryGate:
    gates = _GATES.setdefault(asyncio.get_running_loop(), {})
    return gates.setdefault(token, RetryGate())


_ZERO_STATS: dict[str, Any] = {
    "rate_limit_count": 0,
    "retry_wait_seconds": 0.0,
    "lock_wait_seconds": 0.0,
    "cooldown_wait_seconds": 0.0,
    "rate_limit_wait_seconds": 0.0,
    "rate_limit_waiting": 0,
    "in_flight": 0,
    "max_in_flight": MAX_IN_FLIGHT_PER_TOKEN,
    "waiting_count": 0,
    "queue_wait_count": 0,
    "queue_wait_avg_seconds": 0.0,
    "queue_wait_max_seconds": 0.0,
    "api_call_count": 0,
    "api_call_avg_seconds": 0.0,
    "api_call_max_seconds": 0.0,
    "rate_limits_by_method": {},
    "rate_limits_by_chat": {},
    "active_cooldowns": {},
    "group_window_used": 0,
    "group_window_max": GROUP_RATE_LIMIT_MAX,
    "by_class_sent": {},
}


def gate_stats(token: str, *, destination_id: int | str | None = None) -> dict[str, Any]:
    """Sayaçların kopyası; kapı yoksa sıfır döner ve kapı YARATMAZ."""
    if not token:
        return dict(_ZERO_STATS)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return dict(_ZERO_STATS)
    gates = _GATES.get(loop) or {}
    gate = gates.get(token)
    return gate.stats(destination_id=destination_id) if gate is not None else dict(_ZERO_STATS)


async def request_with_retry(
    token: str,
    method: str,
    request: Callable[[], Awaitable[dict[str, Any]]],
    *,
    chat_id: int | str | None = None,
    traffic_class: str | None = None,
) -> dict[str, Any]:
    gate = gate_for(token)
    chat_key = normalize_chat_key(chat_id)

    # A long poll must never hold up notification sends or command replies.
    if method == "getUpdates":
        last_global_waited = 0.0
        while True:
            now = time.monotonic()
            deadline = gate.until
            if deadline > now and deadline > last_global_waited:
                last_global_waited = deadline
                wait_started = now
                await gate.wait(None)
                gate.cooldown_wait_seconds += max(0.0, time.monotonic() - wait_started)
            io_started = time.monotonic()
            body = await request()
            io_elapsed = time.monotonic() - io_started
            gate.api_call_count += 1
            gate.api_call_total_seconds += max(0.0, io_elapsed)
            if io_elapsed > gate.api_call_max_seconds:
                gate.api_call_max_seconds = io_elapsed
            if body.get("error_code") != 429 or body.get("ok"):
                return body
            last_global_waited = 0.0
            gate.defer(body, method, chat_id=None)

    chosen_class = traffic_class if traffic_class in VALID_CLASSES else current_request_class(CLASS_NOTIFICATION)
    gate._next_seq += 1
    req = _QueuedRequest(
        seq=gate._next_seq,
        traffic_class=chosen_class,
        method=method,
        chat_key=chat_key,
        is_group_new_message=(method in _NEW_MESSAGE_METHODS and _is_group_chat(chat_key)),
        enqueued_at=time.monotonic(),
    )

    while True:
        await gate._wait_for_slot(req)
        io_started = time.monotonic()
        try:
            body = await request()
        finally:
            io_elapsed = time.monotonic() - io_started
            gate._release_slot(chat_key, io_elapsed)
        if body.get("error_code") != 429 or body.get("ok"):
            return body
        # Reset per-attempt waited markers so a repeated 429 always waits again
        # (even if a test mocks sleep without advancing monotonic clock).
        req.waited_cooldown_deadline = 0.0
        req.waited_group_deadline = 0.0
        gate.defer(body, method, chat_id=chat_key)
