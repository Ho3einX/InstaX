"""Async event bus with priorities, filters, wildcards and error isolation.

Event names are dotted strings (``message``, ``publish.progress``,
``review.submitted``). A listener can subscribe to an exact name, to a prefix
pattern such as ``publish.*``, or to ``*`` for everything. Listeners at the same
priority run concurrently; higher priorities run first. A listener that raises
is logged and reported as an ``error`` event; it never breaks the emitter.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from itertools import groupby
from typing import Any

from instax.logging import get_logger

Handler = Callable[..., Awaitable[Any]]
FilterFn = Callable[[Any], Any]


@dataclass
class Event:
    name: str
    data: Any = None
    source: str | None = None
    timestamp: float = field(default_factory=time.time)


@dataclass(eq=False)
class Listener:
    event: str
    handler: Handler
    priority: int = 0
    filter: FilterFn | None = None
    once: bool = False
    owner: str | None = None
    timeout: float | None = None
    _arity: int = 1

    def matches(self, name: str) -> bool:
        if self.event in ("*", name):
            return True
        return self.event.endswith(".*") and name.startswith(self.event[:-1])


def _arity(func: Callable[..., Any]) -> int:
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return 1
    params = [p for p in sig.parameters.values() if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    if any(p.kind == p.VAR_POSITIONAL for p in sig.parameters.values()):
        return 2
    return min(len(params), 2)


class EventBus:
    def __init__(self, *, name: str = "bot", default_timeout: float | None = 120.0) -> None:
        self.name = name
        self.default_timeout = default_timeout
        self._listeners: list[Listener] = []
        self._tasks: set[asyncio.Task[Any]] = set()
        self._waiters: list[tuple[str, Callable[[Any], bool] | None, asyncio.Future[Any]]] = []
        self.log = get_logger("events")
        self.counts: dict[str, int] = {}

    def on(
        self,
        event: str,
        handler: Handler,
        *,
        priority: int = 0,
        filter: FilterFn | None = None,
        once: bool = False,
        owner: str | None = None,
        timeout: float | None = None,
    ) -> Listener:
        if not inspect.iscoroutinefunction(handler):
            raise TypeError(f"event handler {getattr(handler, '__qualname__', handler)!r} must be async")
        listener = Listener(event, handler, priority, filter, once, owner, timeout, _arity(handler))
        self._listeners.append(listener)
        return listener

    def listen(self, event: str, **kwargs: Any) -> Callable[[Handler], Handler]:
        def deco(func: Handler) -> Handler:
            self.on(event, func, **kwargs)
            return func

        return deco

    def off(self, listener: Listener) -> bool:
        try:
            self._listeners.remove(listener)
            return True
        except ValueError:
            return False

    def remove_owner(self, owner: str) -> int:
        before = len(self._listeners)
        self._listeners = [ls for ls in self._listeners if ls.owner != owner]
        return before - len(self._listeners)

    def listeners(self, event: str | None = None) -> list[Listener]:
        if event is None:
            return list(self._listeners)
        return [ls for ls in self._listeners if ls.matches(event)]

    async def _call(self, listener: Listener, event: Event) -> Any:
        try:
            if listener.filter is not None:
                ok = listener.filter(event.data)
                if inspect.isawaitable(ok):
                    ok = await ok
                if not ok:
                    return None
            if listener._arity == 0:
                coro = listener.handler()
            elif listener._arity == 1:
                coro = listener.handler(event.data)
            else:
                coro = listener.handler(event.data, event)
            timeout = listener.timeout if listener.timeout is not None else self.default_timeout
            return await (asyncio.wait_for(coro, timeout) if timeout else coro)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log.exception(
                "listener %s for %r failed",
                getattr(listener.handler, "__qualname__", listener.handler),
                event.name,
                extra={"owner": listener.owner},
            )
            if event.name != "error":
                await self.emit(
                    "error",
                    {
                        "event": event.name,
                        "error": exc,
                        "owner": listener.owner,
                        "handler": getattr(listener.handler, "__qualname__", "?"),
                    },
                )
            return exc

    async def emit(self, name: str, data: Any = None, *, source: str | None = None) -> list[Any]:
        """Dispatch an event and wait for all listeners. Returns their results."""
        event = Event(name, data, source)
        self.counts[name] = self.counts.get(name, 0) + 1
        self._resolve_waiters(event)
        matching = [ls for ls in self._listeners if ls.matches(name)]
        for ls in matching:
            if ls.once:
                self.off(ls)
        matching.sort(key=lambda ls: -ls.priority)
        results: list[Any] = []
        for _prio, group in groupby(matching, key=lambda ls: ls.priority):
            batch = list(group)
            if len(batch) == 1:
                results.append(await self._call(batch[0], event))
            else:
                results.extend(await asyncio.gather(*(self._call(ls, event) for ls in batch)))
        return results

    def emit_nowait(self, name: str, data: Any = None, *, source: str | None = None) -> asyncio.Task[Any]:
        """Fire-and-forget dispatch; the task is tracked so shutdown can wait for it."""
        task = asyncio.ensure_future(self.emit(name, data, source=source))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _resolve_waiters(self, event: Event) -> None:
        for waiter in list(self._waiters):
            name, check, fut = waiter
            if fut.done():
                self._waiters.remove(waiter)
                continue
            if name == event.name and (check is None or check(event.data)):
                fut.set_result(event.data)
                self._waiters.remove(waiter)

    async def wait_for(
        self, name: str, check: Callable[[Any], bool] | None = None, timeout: float | None = None
    ) -> Any:
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._waiters.append((name, check, fut))
        return await asyncio.wait_for(fut, timeout)

    async def drain(self, timeout: float = 10.0) -> None:
        if self._tasks:
            await asyncio.wait(list(self._tasks), timeout=timeout)


__all__ = ["Event", "EventBus", "Listener"]
