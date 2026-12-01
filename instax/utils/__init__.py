"""Small shared helpers. Nothing in here imports other InstaX subpackages."""

from __future__ import annotations

import asyncio
import inspect
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any, TypeVar

from instax.utils.fs import ensure_dir, read_json, secure_write_json, secure_write_text
from instax.utils.retry import NO_RETRY, RetryPolicy, retry_async

T = TypeVar("T")

HASHTAG_RE = re.compile(r"(?<!\w)#(\w+)", re.UNICODE)
MENTION_RE = re.compile(r"(?<![\w.])@([A-Za-z0-9._]{1,30})")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:16]}"


def extract_hashtags(text: str | None) -> list[str]:
    return [h.lower() for h in HASHTAG_RE.findall(text or "")]


def extract_mentions(text: str | None) -> list[str]:
    return [m.lower() for m in MENTION_RE.findall(text or "")]


async def maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def ensure_coroutine_function(func: Callable[..., Any], what: str = "handler") -> None:
    if not inspect.iscoroutinefunction(func):
        raise TypeError(f"{what} {getattr(func, '__qualname__', func)!r} must be an 'async def' function")


async def call_with_timeout(func: Callable[[], Awaitable[T]], timeout: float | None) -> T:
    if timeout is None:
        return await func()
    return await asyncio.wait_for(func(), timeout)


def chunked(items: list[T], size: int) -> list[list[T]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


__all__ = [
    "NO_RETRY",
    "RetryPolicy",
    "call_with_timeout",
    "chunked",
    "ensure_coroutine_function",
    "ensure_dir",
    "extract_hashtags",
    "extract_mentions",
    "maybe_await",
    "new_id",
    "read_json",
    "retry_async",
    "secure_write_json",
    "secure_write_text",
    "utcnow",
]
