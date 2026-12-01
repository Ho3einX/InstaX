"""Algorithm engine: event-triggered, prioritized, chainable rules with history and timing.

.. code-block:: python

    from instax import Algorithm

    class FlagQuestions(Algorithm):
        triggers = ("comment.new",)
        priority = 10
        conditions = [{"field": "text", "op": "regex", "value": r"\\?$"}]

        async def execute(self, context):
            label = context.classifier.classify(context.data["text"]).label
            context.results["label"] = label
            return label

Algorithms only see data handed to them (events about the user's own account)
and act through the user's facade. Any interaction with other people's content
must go through ``context.suggest_comment_reply`` / ``context.suggest_dm_reply``,
which only queue items for human review. There is no like/follow/mass action API.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from instax.algorithms.analysis import (
    Classification,
    ContentClassifier,
    KeywordFilter,
    engagement,
    engagement_analysis,
    hashtag_analysis,
)
from instax.algorithms.conditions import evaluate, get_field, validate_condition
from instax.exceptions import AlgorithmError
from instax.logging import get_logger

if TYPE_CHECKING:
    from instax.events import EventBus
    from instax.instagram import Instagram
    from instax.models import CommentItem
    from instax.review import ReviewItem
    from instax.storage import RecordStore


@dataclass
class AlgorithmResult:
    algorithm: str
    status: str  # ok | skipped | error | timeout
    output: Any = None
    error: str | None = None
    duration_ms: float = 0.0
    event: str | None = None
    started_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        try:
            import json

            json.dumps(out["output"], default=str)
        except (TypeError, ValueError):
            out["output"] = repr(self.output)
        return out


@dataclass
class AlgorithmMetrics:
    runs: int = 0
    skipped: int = 0
    errors: int = 0
    total_ms: float = 0.0
    max_ms: float = 0.0
    last_ms: float = 0.0

    @property
    def avg_ms(self) -> float:
        return round(self.total_ms / self.runs, 3) if self.runs else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "avg_ms": self.avg_ms}


# Facade methods that would contact other people directly. Algorithms must use
# ``context.suggest_dm_reply`` (review queue) instead.
_ALGORITHM_BLOCKED = frozenset({"send_message", "send_to_user"})


class AlgorithmInstagram:
    """The Instagram facade as algorithms see it.

    Reads and your own publishing work as usual. Sending messages directly is blocked:
    anything that reaches other people goes through the review queue
    (``context.suggest_comment_reply`` / ``context.suggest_dm_reply``) and waits for your approval.
    """

    __slots__ = ("_ig",)

    def __init__(self, instagram: Instagram) -> None:
        object.__setattr__(self, "_ig", instagram)

    def __getattr__(self, name: str) -> Any:
        if name in _ALGORITHM_BLOCKED:
            raise AlgorithmError(
                f"algorithms cannot call {name}() directly; use context.suggest_dm_reply() so you can approve it"
            )
        return getattr(self._ig, name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AlgorithmError("the Instagram facade is read-only for algorithms")


class AlgorithmContext:
    """Passed to ``Algorithm.execute``. ``results`` is shared along a chain."""

    def __init__(
        self,
        *,
        event: str | None,
        data: Any,
        instagram: Instagram | None,
        engine: AlgorithmEngine,
        results: dict[str, Any] | None = None,
    ) -> None:
        self.event = event
        self.data = data
        self._raw_instagram = instagram
        self.instagram: Any = AlgorithmInstagram(instagram) if instagram is not None else None
        self.engine = engine
        self.logger = engine.log
        self.results: dict[str, Any] = results if results is not None else {}
        self.state: dict[str, Any] = {}
        self.stopped = False
        self.classifier = engine.classifier

    def stop(self) -> None:
        """Stop the chain: lower-priority algorithms are not run for this event."""
        self.stopped = True

    def field(self, path: str, default: Any = None) -> Any:
        from instax.algorithms.conditions import _MISSING

        value = get_field(self.data, path)
        return default if value is _MISSING else value

    def classify(self, text: str) -> Classification:
        return self.classifier.classify(text)

    async def suggest_comment_reply(self, comment: CommentItem, text: str, *, reason: str | None = None) -> ReviewItem:
        if self._raw_instagram is None:
            raise AlgorithmError("no Instagram facade available")
        return await self._raw_instagram.request_comment_reply(comment, text, source="algorithm", reason=reason)

    async def suggest_dm_reply(
        self, thread_id: str, text: str, *, reason: str | None = None, dedupe_key: str | None = None
    ) -> ReviewItem:
        if self._raw_instagram is None:
            raise AlgorithmError("no Instagram facade available")
        return await self._raw_instagram.direct.request_reply(
            thread_id, text, source="algorithm", reason=reason, dedupe_key=dedupe_key
        )


class Algorithm:
    """Subclass and implement ``execute``. Class attributes configure behaviour."""

    name: ClassVar[str] = ""
    priority: ClassVar[int] = 0
    triggers: ClassVar[tuple[str, ...]] = ()
    conditions: ClassVar[list[dict[str, Any]]] = []
    timeout: ClassVar[float | None] = 30.0
    enabled: bool = True

    def __init__(self) -> None:
        if not type(self).name:
            type(self).name = type(self).__name__
        self.logger = get_logger(f"algorithms.{self.name}")
        for i, c in enumerate(self.conditions):
            validate_condition(c, f"{self.name}.conditions[{i}]")

    async def condition(self, context: AlgorithmContext) -> bool:
        """Override for custom Python conditions (in addition to ``conditions``)."""
        return True

    async def execute(self, context: AlgorithmContext) -> Any:
        raise NotImplementedError

    def matches(self, event: str | None) -> bool:
        if event is None:
            return True
        return any(t in ("*", event) or (t.endswith(".*") and event.startswith(t[:-1])) for t in self.triggers)


class AlgorithmEngine:
    def __init__(
        self,
        *,
        instagram: Instagram | None = None,
        records: RecordStore | None = None,
        classifier: ContentClassifier | None = None,
        history_size: int = 500,
    ) -> None:
        self.instagram = instagram
        self.records = records
        self.classifier = classifier or ContentClassifier()
        self._algorithms: dict[str, Algorithm] = {}
        self.history: deque[AlgorithmResult] = deque(maxlen=history_size)
        self.metrics: dict[str, AlgorithmMetrics] = {}
        self.log = get_logger("algorithms")
        self._attached: Any = None

    def register(self, algorithm: Algorithm | type[Algorithm]) -> Algorithm:
        alg = algorithm() if isinstance(algorithm, type) else algorithm
        if alg.name in self._algorithms:
            raise AlgorithmError(f"algorithm {alg.name!r} is already registered")
        self._algorithms[alg.name] = alg
        self.metrics.setdefault(alg.name, AlgorithmMetrics())
        return alg

    def __call__(self, cls: type[Algorithm]) -> type[Algorithm]:
        """Class decorator: ``@bot.algorithms``."""
        self.register(cls)
        return cls

    def unregister(self, name: str) -> None:
        self._algorithms.pop(name, None)

    def get(self, name: str) -> Algorithm:
        try:
            return self._algorithms[name]
        except KeyError:
            raise AlgorithmError(f"unknown algorithm {name!r}") from None

    def all(self) -> list[Algorithm]:
        return sorted(self._algorithms.values(), key=lambda a: (-a.priority, a.name))

    def triggers(self) -> set[str]:
        return {t for a in self._algorithms.values() for t in a.triggers}

    async def _run_one(self, alg: Algorithm, ctx: AlgorithmContext) -> AlgorithmResult:
        start = time.perf_counter()
        metrics = self.metrics.setdefault(alg.name, AlgorithmMetrics())
        result = AlgorithmResult(alg.name, "ok", event=ctx.event)
        ctx.logger = alg.logger
        try:
            if not all(evaluate(c, ctx.data) for c in alg.conditions) or not await alg.condition(ctx):
                result.status = "skipped"
                metrics.skipped += 1
                return result
            coro = alg.execute(ctx)
            result.output = await (asyncio.wait_for(coro, alg.timeout) if alg.timeout else coro)
            ctx.results[alg.name] = result.output
        except asyncio.TimeoutError:
            result.status, result.error = "timeout", f"exceeded {alg.timeout}s"
            metrics.errors += 1
        except Exception as exc:
            result.status, result.error = "error", f"{type(exc).__name__}: {exc}"
            metrics.errors += 1
            self.log.exception("algorithm %s failed", alg.name)
        finally:
            elapsed = (time.perf_counter() - start) * 1000
            result.duration_ms = round(elapsed, 3)
            if result.status != "skipped":
                metrics.runs += 1
                metrics.total_ms += elapsed
                metrics.max_ms = max(metrics.max_ms, elapsed)
                metrics.last_ms = elapsed
            self.history.append(result)
            if self.records is not None and result.status != "skipped":
                try:
                    await self.records.add("algorithm_runs", result.to_dict())
                except Exception:
                    self.log.exception("could not persist algorithm history")
        return result

    async def run(self, name: str, data: Any = None, *, event: str | None = None) -> AlgorithmResult:
        """Run one algorithm directly (conditions still apply)."""
        alg = self.get(name)
        ctx = AlgorithmContext(event=event, data=data, instagram=self.instagram, engine=self)
        return await self._run_one(alg, ctx)

    async def dispatch(self, event: str, data: Any = None, only: Iterable[str] | None = None) -> list[AlgorithmResult]:
        """Run every enabled algorithm triggered by ``event`` as a priority-ordered chain."""
        wanted = set(only) if only is not None else None
        ctx = AlgorithmContext(event=event, data=data, instagram=self.instagram, engine=self)
        results = []
        for alg in self.all():
            if not alg.enabled or not alg.matches(event) or (wanted is not None and alg.name not in wanted):
                continue
            results.append(await self._run_one(alg, ctx))
            if ctx.stopped:
                break
        return results

    def attach(self, bus: EventBus) -> None:
        """Feed matching bot events into the engine."""
        if self._attached is not None:
            return

        async def on_any(data: Any, event: Any) -> None:
            if any(a.enabled and a.matches(event.name) for a in self._algorithms.values()):
                await self.dispatch(event.name, data)

        self._attached = bus.on("*", on_any, owner="algorithms")

    def detach(self, bus: EventBus) -> None:
        if self._attached is not None:
            bus.off(self._attached)
            self._attached = None

    def stats(self) -> dict[str, dict[str, Any]]:
        return {name: m.to_dict() for name, m in self.metrics.items()}


__all__ = [
    "Algorithm",
    "AlgorithmContext",
    "AlgorithmEngine",
    "AlgorithmInstagram",
    "AlgorithmMetrics",
    "AlgorithmResult",
    "Classification",
    "ContentClassifier",
    "KeywordFilter",
    "engagement",
    "engagement_analysis",
    "evaluate",
    "hashtag_analysis",
    "validate_condition",
]
