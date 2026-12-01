"""Named, reusable automation functions and background loops."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from instax.exceptions import RateLimitedError, TaskNotRegisteredError
from instax.logging import get_logger

TaskFunc = Callable[..., Awaitable[Any]]


@dataclass
class TaskSpec:
    name: str
    func: TaskFunc
    description: str = ""
    owner: str | None = None
    wants_bot: bool = False


class TaskRegistry:
    """Maps task names to async functions so persisted jobs can find them after a restart."""

    def __init__(self, bot: Any = None) -> None:
        self.bot = bot
        self._tasks: dict[str, TaskSpec] = {}

    def register(
        self,
        func: TaskFunc,
        name: str | None = None,
        *,
        owner: str | None = None,
        description: str = "",
        replace: bool = False,
    ) -> TaskSpec:
        if not inspect.iscoroutinefunction(func):
            raise TypeError(f"task {getattr(func, '__qualname__', func)!r} must be async")
        tname = name or func.__name__
        if tname in self._tasks and not replace:
            raise ValueError(f"task {tname!r} is already registered")
        params = list(inspect.signature(func).parameters.values())
        wants_bot = bool(params) and params[0].name in ("bot", "_bot")
        spec = TaskSpec(tname, func, description or (inspect.getdoc(func) or "").split("\n")[0], owner, wants_bot)
        self._tasks[tname] = spec
        return spec

    def unregister(self, name: str) -> None:
        self._tasks.pop(name, None)

    def remove_owner(self, owner: str) -> int:
        names = [n for n, s in self._tasks.items() if s.owner == owner]
        for n in names:
            del self._tasks[n]
        return len(names)

    def get(self, name: str) -> TaskSpec:
        try:
            return self._tasks[name]
        except KeyError:
            raise TaskNotRegisteredError(
                f"task {name!r} is not registered; known tasks: {sorted(self._tasks)}"
            ) from None

    def __contains__(self, name: str) -> bool:
        return name in self._tasks

    def names(self) -> list[str]:
        return sorted(self._tasks)

    async def run(self, name: str, **kwargs: Any) -> Any:
        spec = self.get(name)
        if spec.wants_bot:
            return await spec.func(self.bot, **kwargs)
        return await spec.func(**kwargs)


@dataclass
class BackgroundTask:
    """A coroutine run repeatedly every ``interval`` seconds until shutdown."""

    name: str
    func: TaskFunc
    interval: float
    run_immediately: bool = True
    owner: str | None = None
    runs: int = 0
    failures: int = 0
    last_error: str | None = None
    _task: asyncio.Task[Any] | None = field(default=None, repr=False)

    async def _loop(self, stop: asyncio.Event) -> None:
        log = get_logger("bot.background")
        if not self.run_immediately:
            try:
                await asyncio.wait_for(stop.wait(), self.interval)
                return
            except asyncio.TimeoutError:
                pass
        while not stop.is_set():
            wait = self.interval
            try:
                await self.func()
                self.runs += 1
            except asyncio.CancelledError:
                raise
            except RateLimitedError as err:
                self.failures += 1
                wait = max(wait, err.retry_after)
                log.warning("background task %s rate limited; next run in %.0fs", self.name, wait)
            except Exception as err:
                self.failures += 1
                self.last_error = f"{type(err).__name__}: {err}"
                log.exception("background task %s failed", self.name)
            try:
                await asyncio.wait_for(stop.wait(), wait)
            except asyncio.TimeoutError:
                continue

    def start(self, stop: asyncio.Event) -> asyncio.Task[Any]:
        self._task = asyncio.create_task(self._loop(stop), name=f"instax-bg-{self.name}")
        return self._task

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def cancel(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
