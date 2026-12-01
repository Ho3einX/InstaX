"""Composable command/event filters: ``from_users("a") & private_only``."""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable
from typing import Any


class Filter:
    """Wraps ``func(ctx) -> bool`` (sync or async). Combine with ``&``, ``|`` and ``~``."""

    def __init__(self, func: Callable[[Any], Any], name: str | None = None) -> None:
        self.func = func
        self.name = name or getattr(func, "__name__", "filter")

    async def __call__(self, ctx: Any) -> bool:
        result = self.func(ctx)
        if inspect.isawaitable(result):
            result = await result
        return bool(result)

    def __and__(self, other: Filter) -> Filter:
        async def both(ctx: Any) -> bool:
            return await self(ctx) and await other(ctx)

        return Filter(both, f"({self.name} & {other.name})")

    def __or__(self, other: Filter) -> Filter:
        async def either(ctx: Any) -> bool:
            return await self(ctx) or await other(ctx)

        return Filter(either, f"({self.name} | {other.name})")

    def __invert__(self) -> Filter:
        async def negate(ctx: Any) -> bool:
            return not await self(ctx)

        return Filter(negate, f"~{self.name}")

    def __repr__(self) -> str:
        return f"Filter({self.name})"


def as_filter(obj: Filter | Callable[[Any], Any]) -> Filter:
    return obj if isinstance(obj, Filter) else Filter(obj)


def from_users(*usernames: str) -> Filter:
    allowed = {u.lower().lstrip("@") for u in usernames}
    return Filter(lambda ctx: (ctx.author or "").lower() in allowed, f"from_users{sorted(allowed)}")


def in_threads(*thread_ids: str) -> Filter:
    allowed = {str(t) for t in thread_ids}
    return Filter(lambda ctx: ctx.thread_id in allowed, "in_threads")


def text_matches(pattern: str, flags: int = re.IGNORECASE) -> Filter:
    rx = re.compile(pattern, flags)
    return Filter(lambda ctx: bool(rx.search(ctx.text or "")), f"text_matches({pattern!r})")


private_only = Filter(lambda ctx: ctx.message is None or not ctx.message.thread.is_group, "private_only")
group_only = Filter(lambda ctx: ctx.message is not None and ctx.message.thread.is_group, "group_only")
local_only = Filter(lambda ctx: ctx.source in ("cli", "local"), "local_only")
owner_only = Filter(lambda ctx: ctx.is_owner, "owner_only")

__all__ = [
    "Filter",
    "as_filter",
    "from_users",
    "group_only",
    "in_threads",
    "local_only",
    "owner_only",
    "private_only",
    "text_matches",
]
