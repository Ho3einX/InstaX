"""Retry policies with exponential backoff and jitter."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class RetryPolicy:
    """How often and how slowly to retry.

    ``delay(attempt)`` returns the wait before retry number ``attempt`` (1-based):
    ``min(max_delay, base_delay * multiplier ** (attempt - 1))`` plus up to
    ``jitter`` fraction of random extra time.
    """

    max_attempts: int = 3
    base_delay: float = 5.0
    multiplier: float = 2.0
    max_delay: float = 3600.0
    jitter: float = 0.1
    retry_on: tuple[type[BaseException], ...] = field(default_factory=lambda: (Exception,))

    def delay(self, attempt: int, *, minimum: float = 0.0) -> float:
        raw = min(self.max_delay, self.base_delay * (self.multiplier ** max(0, attempt - 1)))
        raw += raw * self.jitter * random.random()
        return max(raw, minimum)

    def should_retry(self, attempt: int, exc: BaseException) -> bool:
        return attempt < self.max_attempts and isinstance(exc, self.retry_on)

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_attempts": self.max_attempts,
            "base_delay": self.base_delay,
            "multiplier": self.multiplier,
            "max_delay": self.max_delay,
            "jitter": self.jitter,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> RetryPolicy:
        if not data:
            return cls()
        allowed = {"max_attempts", "base_delay", "multiplier", "max_delay", "jitter"}
        return cls(**{k: v for k, v in data.items() if k in allowed})


NO_RETRY = RetryPolicy(max_attempts=1)


async def retry_async(
    func: Callable[[], Awaitable[T]],
    policy: RetryPolicy,
    *,
    on_retry: Callable[[int, BaseException, float], Awaitable[None] | None] | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> T:
    """Run ``func`` until it succeeds or the policy gives up.

    If the exception has a ``retry_after`` attribute (for example
    :class:`instax.exceptions.RateLimitedError`) the wait is at least that long.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return await func()
        except BaseException as exc:
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            if not policy.should_retry(attempt, exc):
                raise
            wait = policy.delay(attempt, minimum=float(getattr(exc, "retry_after", 0.0) or 0.0))
            if on_retry is not None:
                res = on_retry(attempt, exc, wait)
                if asyncio.iscoroutine(res):
                    await res
            await sleep(wait)
