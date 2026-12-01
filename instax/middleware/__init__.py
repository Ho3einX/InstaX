"""Command middleware: ``async def mw(ctx, call_next)``.

Middleware wraps every command invocation in registration order. Call
``await call_next()`` to continue; return without calling it to stop the
command (for example after replying "slow down").
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

from instax.logging import get_logger

NextFn = Callable[[], Awaitable[Any]]
Middleware = Callable[[Any, NextFn], Awaitable[Any]]


class MiddlewareChain:
    def __init__(self) -> None:
        self._items: list[Middleware] = []

    def add(self, mw: Middleware) -> Middleware:
        self._items.append(mw)
        return mw

    def remove(self, mw: Middleware) -> None:
        self._items.remove(mw)

    def __len__(self) -> int:
        return len(self._items)

    async def run(self, ctx: Any, final: NextFn) -> Any:
        async def dispatch(i: int) -> Any:
            if i == len(self._items):
                return await final()
            return await self._items[i](ctx, lambda: dispatch(i + 1))

        return await dispatch(0)


def logging_middleware() -> Middleware:
    log = get_logger("commands")

    async def mw(ctx: Any, call_next: NextFn) -> Any:
        start = time.perf_counter()
        try:
            return await call_next()
        finally:
            log.info(
                "command %s by %s via %s took %.1fms",
                ctx.command_name,
                ctx.author,
                ctx.source,
                (time.perf_counter() - start) * 1000,
            )

    return mw


def rate_limit_middleware(per_user_seconds: float = 5.0, message: str | None = "Please wait a moment.") -> Middleware:
    """Allow one command per user every ``per_user_seconds`` seconds."""
    last: dict[str, float] = {}

    async def mw(ctx: Any, call_next: NextFn) -> Any:
        key = ctx.author or "local"
        now = time.monotonic()
        if ctx.source == "dm" and now - last.get(key, -1e9) < per_user_seconds:
            if message:
                await ctx.reply(message)
            return None
        last[key] = now
        return await call_next()

    return mw


__all__ = ["Middleware", "MiddlewareChain", "NextFn", "logging_middleware", "rate_limit_middleware"]
