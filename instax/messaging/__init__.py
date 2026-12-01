"""Direct messages: sending replies and polling the inbox for new messages."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from instax.client.adapter import InstagramClient
from instax.exceptions import InstaXError, RateLimitedError
from instax.logging import get_logger
from instax.models import DirectMessageItem, DirectThreadItem, UserSummary
from instax.review import ReviewItem, ReviewQueue
from instax.storage import KeyValueStore

REVIEW_KIND = "dm_reply"


@dataclass
class IncomingMessage:
    message: DirectMessageItem
    thread: DirectThreadItem
    sender: UserSummary | None

    @property
    def text(self) -> str:
        return self.message.text or ""

    @property
    def thread_id(self) -> str:
        return self.thread.id

    @property
    def username(self) -> str | None:
        return self.sender.username if self.sender else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "thread_id": self.thread_id,
            "username": self.username,
            "user_id": self.message.user_id,
            "message_id": self.message.id,
            "is_group": self.thread.is_group,
            "timestamp": self.message.timestamp.isoformat() if self.message.timestamp else None,
        }


class DirectService:
    def __init__(self, client: InstagramClient, review: ReviewQueue | None = None) -> None:
        self.client = client
        self.review = review
        if review is not None:
            review.register_executor(REVIEW_KIND, self._execute_reply)

    async def threads(self, amount: int = 20) -> list[DirectThreadItem]:
        return await self.client.direct_threads(amount)

    async def messages(self, thread_id: str, amount: int = 20) -> list[DirectMessageItem]:
        return await self.client.direct_messages(thread_id, amount)

    async def reply(self, thread_id: str, text: str) -> DirectMessageItem:
        """Reply in an existing conversation (used for direct bot command responses)."""
        if not text.strip():
            raise InstaXError("message text is empty")
        return await self.client.direct_answer(thread_id, text)

    async def send_to_user(self, username: str, text: str) -> DirectMessageItem:
        """Send one message to one user. InstaX provides no bulk messaging."""
        uid = await self.client.user_id_from_username(username)
        return await self.client.direct_send(text, user_ids=[uid])

    async def request_reply(
        self,
        thread_id: str,
        text: str,
        *,
        source: str = "auto_reply",
        reason: str | None = None,
        dedupe_key: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> ReviewItem:
        if self.review is None:
            raise InstaXError("no review queue configured")
        return await self.review.submit(
            REVIEW_KIND,
            {"thread_id": thread_id, "text": text, **(context or {})},
            target=thread_id,
            source=source,
            reason=reason,
            dedupe_key=dedupe_key,
        )

    async def _execute_reply(self, payload: dict[str, Any]) -> Any:
        return await self.client.direct_answer(payload["thread_id"], payload["text"])


MessageHandler = Callable[[IncomingMessage], Awaitable[Any]]


class DMPoller:
    """Polls ``direct_threads`` at a fixed interval and reports new incoming messages.

    The last seen message id per thread is persisted, so restarts do not replay
    old messages. On the very first run the existing inbox is treated as already
    seen unless ``process_backlog`` is set.
    """

    def __init__(
        self,
        client: InstagramClient,
        kv: KeyValueStore,
        handler: MessageHandler,
        *,
        interval: float = 60.0,
        thread_amount: int = 20,
        message_amount: int = 10,
        process_backlog: bool = False,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.client = client
        self.kv = kv
        self.handler = handler
        self.interval = interval
        self.thread_amount = thread_amount
        self.message_amount = message_amount
        self.process_backlog = process_backlog
        self._sleep = sleep
        self._stop = asyncio.Event()
        self.log = get_logger("messaging.poller")
        self.polls = 0

    def stop(self) -> None:
        self._stop.set()

    async def poll_once(self) -> list[IncomingMessage]:
        threads = await self.client.direct_threads(self.thread_amount, thread_message_limit=self.message_amount)
        cursors: dict[str, str] = await self.kv.get("cursors", {})
        initialized = await self.kv.get("initialized", False)
        fresh: list[IncomingMessage] = []
        for thread in threads:
            last = cursors.get(thread.id)
            msgs = sorted(thread.messages, key=lambda m: (m.timestamp.timestamp() if m.timestamp else 0, m.id))
            if msgs:
                cursors[thread.id] = _max_id(msgs, last)
            if not initialized and not self.process_backlog:
                continue
            for m in msgs:
                if m.is_sent_by_viewer or (last is not None and not _is_newer(m.id, last)):
                    continue
                fresh.append(IncomingMessage(m, thread, thread.user(m.user_id)))
        await self.kv.set("cursors", cursors)
        await self.kv.set("initialized", True)
        self.polls += 1
        for item in fresh:
            try:
                await self.handler(item)
            except Exception:
                self.log.exception("DM handler failed for message %s", item.message.id)
        return fresh

    async def run(self) -> None:
        self.log.info("DM polling every %.0fs", self.interval)
        while not self._stop.is_set():
            wait = self.interval
            try:
                await self.poll_once()
            except RateLimitedError as err:
                wait = max(self.interval, err.retry_after)
                self.log.warning("DM polling paused for %.0fs: %s", wait, err)
            except InstaXError as err:
                self.log.error("DM polling failed: %s", err)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=wait)


def _is_newer(a: str, b: str) -> bool:
    try:
        return int(a) > int(b)
    except ValueError:
        return a > b


def _max_id(msgs: list[DirectMessageItem], current: str | None) -> str:
    best = current
    for m in msgs:
        if best is None or _is_newer(m.id, best):
            best = m.id
    assert best is not None
    return best


__all__ = ["REVIEW_KIND", "DMPoller", "DirectService", "IncomingMessage"]
