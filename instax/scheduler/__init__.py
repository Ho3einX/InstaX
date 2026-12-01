"""Persistent async job scheduler.

Jobs reference tasks *by name*, so they survive restarts: after a restart the
bot registers its tasks again and the scheduler resolves them from the stored
name. Features: daily/weekly/monthly/cron/one-time/interval triggers, IANA
timezones, optional Jalali calendar, retry policies honoring rate-limit
``retry_after``, misfire handling after downtime, pause/resume, priorities,
execution history and duplicate prevention (DB lock + unique run key).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import json
import os
import socket
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from instax.exceptions import InvalidTriggerError, SchedulerError, TaskNotRegisteredError
from instax.logging import get_logger
from instax.scheduler.store import (
    JOB_ACTIVE,
    JOB_COMPLETED,
    JOB_FAILED,
    JOB_PAUSED,
    RUN_FAILED,
    RUN_MISSED,
    RUN_RUNNING,
    RUN_SUCCESS,
    Job,
    JobRun,
    JobStore,
    PostgresJobStore,
    SQLiteJobStore,
)
from instax.scheduler.triggers import (
    UTC,
    CronTrigger,
    DailyTrigger,
    IntervalTrigger,
    JalaliMonthlyTrigger,
    MonthlyTrigger,
    OnceTrigger,
    Trigger,
    WeeklyTrigger,
    jalali_to_datetime,
)
from instax.utils import new_id
from instax.utils.retry import RetryPolicy

TaskResolver = Callable[[str], Callable[..., Awaitable[Any]]]
TaskRef = str | Callable[..., Any]
EmitFn = Callable[[str, dict[str, Any]], Any]
MISFIRE_POLICIES = ("run_once", "skip", "run_all")


def _pid_alive(owner: str) -> bool:
    try:
        pid = int(owner.split(":")[1])
    except (IndexError, ValueError):
        return False
    if pid == os.getpid():
        return False  # a lock from a previous scheduler instance in this process is stale
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Scheduler:
    def __init__(
        self,
        store: JobStore,
        resolver: TaskResolver,
        *,
        timezone: str = "UTC",
        poll_interval: float = 1.0,
        max_workers: int = 4,
        misfire_grace: float = 3600.0,
        lock_timeout: float = 3600.0,
        emit: EmitFn | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.resolver = resolver
        self.timezone = timezone
        self.poll_interval = poll_interval
        self.max_workers = max_workers
        self.misfire_grace = misfire_grace
        self.lock_timeout = lock_timeout
        self.emit = emit
        self.clock = clock
        self.node = socket.gethostname()
        self.owner = f"{self.node}:{os.getpid()}:{new_id()}"
        self.log = get_logger("scheduler")
        self._declared: dict[str, Job] = {}
        self._callables: dict[str, tuple[Callable[..., Any], str | None]] = {}
        self._running: dict[str, asyncio.Task[Any]] = {}
        self._sem = asyncio.Semaphore(max_workers)
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._loop_task: asyncio.Task[Any] | None = None
        self._bg: set[asyncio.Future[Any]] = set()
        self._ready = False

    # ------------------------------------------------------------------ task references
    def task_name(self, task: TaskRef) -> str:
        """Return the stored name for ``task`` (a registered task name or a callable).

        A callable is remembered under a stable name so the persisted job can find it again after a
        restart, as long as the code declares the job again at startup (which it does for jobs declared
        in ``on_load``/at import time). Plugin methods are named ``<plugin>.<method>``, other functions
        ``<module>.<qualname>``; pass ``name=`` on the callable via :func:`task_name` to override.
        """
        if isinstance(task, str):
            if not task:
                raise SchedulerError("task name must not be empty")
            return task
        if not callable(task):
            raise SchedulerError(f"task must be a task name or a callable, got {type(task).__name__}")
        explicit = getattr(task, "__instax_task_name__", None)
        if explicit:
            return str(explicit)
        func = getattr(task, "__func__", task)
        owner_obj = getattr(task, "__self__", None)
        fname = getattr(func, "__name__", None) or type(task).__name__
        plugin_name = getattr(owner_obj, "name", None) if owner_obj is not None else None
        if isinstance(plugin_name, str) and plugin_name and hasattr(owner_obj, "context"):
            return f"{plugin_name}.{fname}"
        qual = getattr(func, "__qualname__", fname)
        if "<lambda>" in qual or "<locals>" in qual:
            self.log.warning(
                "task %s is a lambda/closure; its job only works while the code that declares it runs", qual
            )
        return f"{getattr(func, '__module__', 'task')}.{qual}"

    def register_callable(self, task: Callable[..., Any], name: str | None = None, *, owner: str | None = None) -> str:
        """Make ``task`` resolvable by name for this scheduler (used for ``task=<callable>``)."""
        tname = name or self.task_name(task)
        self._callables[tname] = (task, owner)
        return tname

    def unregister_callables(self, owner: str) -> int:
        """Forget every callable registered by ``owner`` (e.g. when a plugin is unloaded)."""
        names = [n for n, (_f, o) in self._callables.items() if o == owner]
        for n in names:
            del self._callables[n]
        return len(names)

    def _ref(self, task: TaskRef, kw: dict[str, Any]) -> str:
        if isinstance(task, str):
            return self.task_name(task)
        return self.register_callable(task, owner=kw.get("owner"))

    def resolve(self, name: str) -> Callable[..., Awaitable[Any]]:
        """Return an awaitable-producing callable for a stored task name."""
        entry = self._callables.get(name)
        if entry is not None:
            func = entry[0]
            if inspect.iscoroutinefunction(func) or inspect.iscoroutinefunction(type(func).__call__):
                return func

            async def run_sync(**kwargs: Any) -> Any:
                # plain functions run in a worker thread so they never block the event loop
                return await asyncio.to_thread(func, **kwargs)

            return run_sync
        return self.resolver(name)

    # ------------------------------------------------------------------ declaration helpers (sync)
    def daily(self, time: str, task: TaskRef, **kw: Any) -> Job:
        return self.declare(self._ref(task, kw), DailyTrigger(time, kw.pop("tz", self.timezone)), **kw)

    def weekly(self, days: list[str] | str, time: str, task: TaskRef, **kw: Any) -> Job:
        return self.declare(
            self._ref(task, kw),
            WeeklyTrigger(days if isinstance(days, list) else [days], time, kw.pop("tz", self.timezone)),
            **kw,
        )

    def monthly(self, day: int, time: str, task: TaskRef, **kw: Any) -> Job:
        return self.declare(self._ref(task, kw), MonthlyTrigger(day, time, kw.pop("tz", self.timezone)), **kw)

    def cron(self, expr: str, task: TaskRef, **kw: Any) -> Job:
        return self.declare(self._ref(task, kw), CronTrigger(expr, kw.pop("tz", self.timezone)), **kw)

    def every(self, seconds: float, task: TaskRef, **kw: Any) -> Job:
        """Recurring job every ``seconds`` seconds."""
        return self.declare(self._ref(task, kw), IntervalTrigger(seconds), **kw)

    recurring = every

    def once(self, at: datetime | str, task: TaskRef, **kw: Any) -> Job:
        if isinstance(at, str):
            at = datetime.fromisoformat(at)
        if at.tzinfo is None:
            from zoneinfo import ZoneInfo

            at = at.replace(tzinfo=ZoneInfo(kw.pop("tz", self.timezone)))
        else:
            kw.pop("tz", None)
        return self.declare(self._ref(task, kw), OnceTrigger(at), **kw)

    def jalali_monthly(self, day: int, time: str, task: TaskRef, **kw: Any) -> Job:
        return self.declare(self._ref(task, kw), JalaliMonthlyTrigger(day, time, kw.pop("tz", "Asia/Tehran")), **kw)

    def jalali_once(self, date: str, task: TaskRef, **kw: Any) -> Job:
        return self.declare(
            self._ref(task, kw), OnceTrigger(jalali_to_datetime(date, kw.pop("tz", "Asia/Tehran"))), **kw
        )

    def build_job(
        self,
        task: str,
        trigger: Trigger,
        *,
        name: str | None = None,
        kwargs: dict[str, Any] | None = None,
        priority: int = 0,
        retry: RetryPolicy | None = None,
        misfire: str = "run_once",
        misfire_grace: float | None = None,
        max_runs: int | None = None,
        timeout: float | None = None,
        owner: str | None = None,
        paused: bool = False,
    ) -> Job:
        if misfire not in MISFIRE_POLICIES:
            raise SchedulerError(f"misfire must be one of {MISFIRE_POLICIES}")
        name = name or f"{task}@{trigger.describe()}"
        json.dumps(kwargs or {})  # kwargs must be JSON serializable to persist
        now = datetime.fromtimestamp(self.clock(), UTC)
        nxt = trigger.next_fire(now)
        status = JOB_PAUSED if paused else JOB_ACTIVE
        if nxt is None:
            if not isinstance(trigger, OnceTrigger):
                raise InvalidTriggerError(f"trigger {trigger.describe()} never fires")
            self.log.warning("one-time job %s is in the past; it will not run unless it is already pending", name)
            status = JOB_COMPLETED
        return Job(
            id=f"job_{name}",
            name=name,
            task=task,
            trigger=trigger.to_dict(),
            kwargs=dict(kwargs or {}),
            status=status,
            priority=priority,
            next_run=nxt.timestamp() if nxt else None,
            retry=(retry or RetryPolicy(max_attempts=3, base_delay=60, max_delay=3600)).to_dict(),
            misfire=misfire,
            misfire_grace=misfire_grace,
            max_runs=max_runs,
            timeout=timeout,
            owner=owner,
        )

    def declare(self, task: str, trigger: Trigger, **kw: Any) -> Job:
        """Declare a job synchronously (e.g. at import time). It is persisted when the scheduler starts.

        Declaring the same name again after a restart updates the stored job but keeps its history.
        """
        job = self.build_job(task, trigger, **kw)
        self._declared[job.name] = job
        if self._ready:
            fut = asyncio.ensure_future(self._persist_declared(job))
            self._bg.add(fut)
            fut.add_done_callback(self._bg.discard)
        return job

    async def add_job(self, task: TaskRef, trigger: Trigger, **kw: Any) -> Job:
        job = self.build_job(self._ref(task, kw), trigger, **kw)
        await self._persist_declared(job)
        self._wake.set()
        return job

    async def _persist_declared(self, job: Job) -> None:
        try:
            existing = await self.store.get_job(job.id)
        except Exception:
            existing = None
        if existing is not None:
            job.run_count, job.fail_count = existing.run_count, existing.fail_count
            job.last_run, job.last_status, job.last_error = existing.last_run, existing.last_status, existing.last_error
            job.created_at = existing.created_at
            if existing.trigger == job.trigger:
                job.status, job.next_run, job.retry_attempt = existing.status, existing.next_run, existing.retry_attempt
            elif existing.status == JOB_PAUSED:
                job.status = JOB_PAUSED
        await self.store.upsert_job(job)

    # ------------------------------------------------------------------ management (async)
    async def get(self, job_id_or_name: str) -> Job:
        job_id = job_id_or_name if job_id_or_name.startswith("job_") else f"job_{job_id_or_name}"
        return await self.store.get_job(job_id)

    async def jobs(self, status: str | None = None) -> list[Job]:
        return await self.store.list_jobs(status)

    async def pause(self, job_id: str) -> None:
        job = await self.get(job_id)
        await self.store.update_job(job.id, status=JOB_PAUSED)
        await self._event("job.paused", job)

    async def resume(self, job_id: str) -> None:
        job = await self.get(job_id)
        trigger = Trigger.from_dict(job.trigger)
        nxt = trigger.next_fire(datetime.fromtimestamp(self.clock(), UTC))
        await self.store.update_job(
            job.id,
            status=JOB_ACTIVE if nxt else JOB_COMPLETED,
            next_run=nxt.timestamp() if nxt else None,
            retry_attempt=0,
        )
        self._wake.set()

    async def remove(self, job_id: str) -> bool:
        job = await self.get(job_id)
        self._declared.pop(job.name, None)
        return await self.store.delete_job(job.id)

    async def run_now(self, job_id: str) -> None:
        job = await self.get(job_id)
        await self.store.update_job(job.id, next_run=self.clock(), status=JOB_ACTIVE)
        self._wake.set()

    async def history(self, job_id: str | None = None, limit: int = 50) -> list[JobRun]:
        if job_id is not None:
            job_id = (await self.get(job_id)).id
        return await self.store.list_runs(job_id, limit)

    # ------------------------------------------------------------------ lifecycle
    async def setup(self) -> None:
        await self.store.setup()
        recovered = await self.store.recover(self.node, _pid_alive, self.clock())
        if recovered:
            self.log.warning("recovered %d job(s) interrupted by a previous shutdown: %s", len(recovered), recovered)
        for job in list(self._declared.values()):
            await self._persist_declared(job)
        self._ready = True

    async def start(self) -> None:
        if self._loop_task is not None:
            return
        if not self._ready:
            await self.setup()
        self._stop.clear()
        self._loop_task = asyncio.create_task(self._loop(), name="instax-scheduler")

    async def stop(self, timeout: float = 30.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._loop_task is not None:
            await self._loop_task
            self._loop_task = None
        if self._running:
            _done, pending = await asyncio.wait(list(self._running.values()), timeout=timeout)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.wait(pending, timeout=5)
        await self.store.close()
        self._ready = False

    @property
    def running(self) -> bool:
        return self._loop_task is not None and not self._loop_task.done()

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception:
                self.log.exception("scheduler tick failed")
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.poll_interval)

    async def tick(self) -> int:
        """Start every due job (respecting max_workers). Returns how many were started."""
        free = self.max_workers - len(self._running)
        if free <= 0:
            return 0
        now = self.clock()
        started = 0
        for job in await self.store.due_jobs(now, free):
            if job.id in self._running:
                continue
            if not await self.store.claim(job.id, self.owner, now, now + self.lock_timeout):
                continue
            scheduled = job.next_run or now
            grace = job.misfire_grace if job.misfire_grace is not None else self.misfire_grace
            if now - scheduled > grace and job.retry_attempt == 0:
                if job.misfire == "skip":
                    await self._record_missed(job, scheduled, now)
                    continue
                if job.misfire == "run_once":
                    self.log.info("job %s missed %s; running once now", job.name, _fmt(scheduled))
            task = asyncio.create_task(self._execute(job, scheduled), name=f"instax-job-{job.name}")
            self._running[job.id] = task
            task.add_done_callback(functools.partial(self._forget, job.id))
            started += 1
        return started

    def _forget(self, job_id: str, _task: asyncio.Task[Any]) -> None:
        self._running.pop(job_id, None)

    async def _record_missed(self, job: Job, scheduled: float, now: float) -> None:
        run = JobRun(
            job_id=job.id,
            run_key=f"{job.id}:{scheduled:.3f}:missed",
            scheduled_for=scheduled,
            started_at=now,
            status=RUN_MISSED,
            finished_at=now,
            error="missed while offline",
        )
        await self.store.add_run(run)
        nxt = Trigger.from_dict(job.trigger).next_fire(datetime.fromtimestamp(now, UTC))
        await self.store.release(
            job.id,
            self.owner,
            next_run=nxt.timestamp() if nxt else None,
            status=JOB_ACTIVE if nxt else JOB_COMPLETED,
            last_status=RUN_MISSED,
        )
        await self._event("job.missed", job, scheduled_for=scheduled)

    async def _execute(self, job: Job, scheduled: float) -> None:
        async with self._sem:
            attempt = job.retry_attempt + 1
            started = self.clock()
            run = JobRun(
                job_id=job.id,
                run_key=f"{job.id}:{scheduled:.3f}:{attempt}",
                scheduled_for=scheduled,
                started_at=started,
                attempt=attempt,
                status=RUN_RUNNING,
            )
            if not await self.store.add_run(run):
                self.log.warning("duplicate run %s prevented", run.run_key)
                await self.store.release(job.id, self.owner)
                return
            await self._event("job.started", job, attempt=attempt)
            error: BaseException | None = None
            result: Any = None
            try:
                try:
                    func = self.resolve(job.task)
                except Exception as exc:
                    raise TaskNotRegisteredError(f"task {job.task!r} is not registered") from exc
                coro = func(**job.kwargs)
                result = await (asyncio.wait_for(coro, job.timeout) if job.timeout else coro)
            except asyncio.CancelledError:
                error = SchedulerError("cancelled during shutdown")
            except Exception as exc:
                error = exc
            finished = self.clock()
            assert run.id is not None
            if error is None:
                await self.store.finish_run(
                    run.id, status=RUN_SUCCESS, finished_at=finished, duration=finished - started, result=_short(result)
                )
                await self._after_success(job, scheduled, finished)
                await self._event("job.succeeded", job, attempt=attempt, duration=finished - started)
            else:
                err_text = f"{type(error).__name__}: {error}"
                await self.store.finish_run(
                    run.id, status=RUN_FAILED, finished_at=finished, duration=finished - started, error=err_text[:2000]
                )
                await self._after_failure(job, scheduled, finished, error, attempt)
                await self._event("job.failed", job, attempt=attempt, error=err_text, error_type=type(error).__name__)

    def _next_regular(self, job: Job, scheduled: float, now: float) -> float | None:
        trigger = Trigger.from_dict(job.trigger)
        base = scheduled if job.misfire == "run_all" else max(scheduled, now)
        nxt = trigger.next_fire(datetime.fromtimestamp(base, UTC))
        return nxt.timestamp() if nxt else None

    async def _after_success(self, job: Job, scheduled: float, now: float) -> None:
        run_count = job.run_count + 1
        nxt = self._next_regular(job, scheduled, now)
        done = nxt is None or (job.max_runs is not None and run_count >= job.max_runs)
        await self.store.release(
            job.id,
            self.owner,
            run_count=run_count,
            fail_count=0,
            retry_attempt=0,
            last_run=now,
            last_status=RUN_SUCCESS,
            last_error=None,
            next_run=None if done else nxt,
            status=JOB_COMPLETED if done else JOB_ACTIVE,
        )

    async def _after_failure(self, job: Job, scheduled: float, now: float, error: BaseException, attempt: int) -> None:
        policy = job.retry_policy
        retryable = not isinstance(error, (SchedulerError, TaskNotRegisteredError))
        if retryable and attempt < policy.max_attempts:
            wait = policy.delay(attempt, minimum=float(getattr(error, "retry_after", 0.0) or 0.0))
            self.log.warning(
                "job %s failed (attempt %d/%d), retrying in %.0fs: %s",
                job.name,
                attempt,
                policy.max_attempts,
                wait,
                error,
            )
            await self.store.release(
                job.id,
                self.owner,
                retry_attempt=attempt,
                next_run=now + wait,
                last_status=RUN_FAILED,
                last_error=str(error)[:500],
                last_run=now,
            )
            return
        nxt = self._next_regular(job, scheduled, now)
        self.log.error("job %s failed after %d attempt(s): %s", job.name, attempt, error)
        await self.store.release(
            job.id,
            self.owner,
            retry_attempt=0,
            fail_count=job.fail_count + 1,
            last_run=now,
            last_status=RUN_FAILED,
            last_error=str(error)[:500],
            next_run=nxt,
            status=JOB_ACTIVE if nxt else JOB_FAILED,
        )

    async def _event(self, name: str, job: Job, **data: Any) -> None:
        if self.emit is None:
            return
        try:
            res = self.emit(name, {"job_id": job.id, "name": job.name, "task": job.task, **data})
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            self.log.exception("scheduler event listener failed")


def _short(value: Any) -> str | None:
    if value is None:
        return None
    to_dict = getattr(value, "to_dict", None)
    try:
        text = json.dumps(to_dict() if callable(to_dict) else value, default=str)
    except (TypeError, ValueError):
        text = repr(value)
    return text[:2000]


def _fmt(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def create_store(
    backend: str, *, sqlite_path: str | os.PathLike[str] | None = None, dsn: str | None = None, db: Any = None
) -> JobStore:
    if backend == "postgres":
        if not dsn:
            raise SchedulerError("PostgreSQL backend selected but no DSN found in the configured env var")
        return PostgresJobStore(dsn)
    if db is not None:
        return SQLiteJobStore(db)
    if sqlite_path is None:
        raise SchedulerError("sqlite_path is required")
    return SQLiteJobStore(sqlite_path)


__all__ = [
    "JOB_ACTIVE",
    "JOB_COMPLETED",
    "JOB_FAILED",
    "JOB_PAUSED",
    "CronTrigger",
    "DailyTrigger",
    "IntervalTrigger",
    "JalaliMonthlyTrigger",
    "Job",
    "JobRun",
    "JobStore",
    "MonthlyTrigger",
    "OnceTrigger",
    "PostgresJobStore",
    "SQLiteJobStore",
    "Scheduler",
    "Trigger",
    "WeeklyTrigger",
    "create_store",
    "jalali_to_datetime",
]
