from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from instax.exceptions import InvalidTriggerError, RateLimitedError
from instax.scheduler import (
    CronTrigger,
    DailyTrigger,
    IntervalTrigger,
    MonthlyTrigger,
    OnceTrigger,
    Scheduler,
    SQLiteJobStore,
    Trigger,
    WeeklyTrigger,
)
from instax.utils.retry import RetryPolicy
from tests.helpers import make_bot

UTC = timezone.utc
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


class Clock:
    def __init__(self, start=T0):
        self.now = start.timestamp()

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_sched(tmp_path, tasks, clock=None, **kw):
    clock = clock or Clock()

    def resolver(name):
        return tasks[name]

    s = Scheduler(SQLiteJobStore(tmp_path / "jobs.db"), resolver, clock=clock, **kw)
    return s, clock


async def drain(s):
    while s._running:
        await asyncio.gather(*list(s._running.values()), return_exceptions=True)


def test_triggers_basic():
    assert DailyTrigger("18:00", "Asia/Tehran").next_fire(T0) == datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
    w = WeeklyTrigger(["mon", "fri"], "09:00")
    assert [d.strftime("%a") for d in w.upcoming(3, T0)] == ["Fri", "Mon", "Fri"]
    assert MonthlyTrigger(-1, "00:00").next_fire(T0) == datetime(2026, 12, 31, tzinfo=UTC)
    c = CronTrigger("*/15 9-17 * * mon-fri")
    assert c.next_fire(T0) == T0 + timedelta(minutes=15)
    assert CronTrigger("@daily").next_fire(T0) == datetime(2026, 12, 2, tzinfo=UTC)
    assert IntervalTrigger(60, start=T0).next_fire(T0 + timedelta(seconds=61)) == T0 + timedelta(seconds=120)
    assert OnceTrigger(T0).next_fire(T0) is None
    for bad in ("61 * * * *", "* * *", "a b c d e"):
        with pytest.raises(InvalidTriggerError):
            CronTrigger(bad)
    with pytest.raises(InvalidTriggerError):
        DailyTrigger("25:00")


def test_trigger_roundtrip_and_dst():
    for t in (
        DailyTrigger("07:30", "Europe/Berlin"),
        CronTrigger("0 12 1 * *", "America/New_York"),
        WeeklyTrigger(["sun"], "10:00"),
        MonthlyTrigger(15, "08:00"),
        IntervalTrigger(30),
        OnceTrigger(T0),
    ):
        assert Trigger.from_dict(t.to_dict()).to_dict() == t.to_dict()
    # 07:30 Berlin is 06:30 UTC in winter and 05:30 UTC in summer
    d = DailyTrigger("07:30", "Europe/Berlin")
    assert d.next_fire(datetime(2027, 1, 10, tzinfo=UTC)).hour == 6
    assert d.next_fire(datetime(2027, 7, 10, tzinfo=UTC)).hour == 5


def test_jalali_trigger():
    pytest.importorskip("jdatetime")
    from instax.scheduler import JalaliMonthlyTrigger, jalali_to_datetime

    t = JalaliMonthlyTrigger(1, "09:00")
    # 1 Dey 1405 = 22 Dec 2026, 09:00 Tehran = 05:30 UTC
    assert t.next_fire(T0) == datetime(2026, 12, 22, 5, 30, tzinfo=UTC)
    assert jalali_to_datetime("1405-01-01 10:00").date().isoformat() == "2026-03-21"


async def test_runs_due_jobs_and_records_history(tmp_path):
    runs = []

    async def work(x=0):
        runs.append(x)
        return {"ok": x}

    s, clock = make_sched(tmp_path, {"work": work})
    s.every(60, "work", name="w", kwargs={"x": 1})
    await s.setup()
    assert await s.tick() == 0
    clock.advance(61)
    assert await s.tick() == 1
    await drain(s)
    job = await s.get("w")
    assert runs == [1] and job.run_count == 1 and job.last_status == "success"
    assert job.next_run == pytest.approx(T0.timestamp() + 120)
    hist = await s.history("w")
    assert hist[0].status == "success" and '"ok": 1' in hist[0].result
    await s.stop()


async def test_priority_and_workers(tmp_path):
    order = []

    async def a():
        order.append("low")

    async def b():
        order.append("high")

    s, clock = make_sched(tmp_path, {"a": a, "b": b}, max_workers=1)
    s.every(10, "a", name="low", priority=0)
    s.every(10, "b", name="high", priority=5)
    await s.setup()
    clock.advance(11)
    assert await s.tick() == 1
    await drain(s)
    assert await s.tick() == 1
    await drain(s)
    assert order == ["high", "low"]
    await s.stop()


async def test_retry_policy_and_rate_limit(tmp_path):
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RateLimitedError("slow down", retry_after=500)
        if len(calls) == 2:
            raise RuntimeError("boom")

    s, clock = make_sched(tmp_path, {"flaky": flaky})
    s.daily("10:05", "flaky", name="f", tz="UTC", retry=RetryPolicy(max_attempts=3, base_delay=10, jitter=0))
    await s.setup()
    clock.advance(301)
    await s.tick()
    await drain(s)
    job = await s.get("f")
    assert job.retry_attempt == 1 and job.next_run - clock.now >= 500  # honours retry_after
    clock.advance(500)
    await s.tick()
    await drain(s)
    job = await s.get("f")
    assert job.retry_attempt == 2 and job.next_run - clock.now == pytest.approx(20)
    clock.advance(20)
    await s.tick()
    await drain(s)
    job = await s.get("f")
    assert job.last_status == "success" and job.retry_attempt == 0
    assert [r.status for r in await s.history("f")] == ["success", "failed", "failed"]
    await s.stop()


async def test_failure_exhausts_retries_then_next_occurrence(tmp_path):
    async def bad():
        raise RuntimeError("always")

    s, clock = make_sched(tmp_path, {"bad": bad})
    s.daily("10:01", "bad", name="b", tz="UTC", retry=RetryPolicy(max_attempts=2, base_delay=1, jitter=0))
    await s.setup()
    clock.advance(61)
    for _ in range(2):
        await s.tick()
        await drain(s)
        clock.advance(2)
    job = await s.get("b")
    assert job.fail_count == 1 and job.status == "active"
    assert datetime.fromtimestamp(job.next_run, UTC) == datetime(2026, 12, 2, 10, 1, tzinfo=UTC)
    await s.stop()


async def test_once_job_completes_and_unknown_task(tmp_path):
    ran = []

    async def t():
        ran.append(1)

    s, clock = make_sched(tmp_path, {"t": t})
    s.once(T0 + timedelta(seconds=30), "t", name="one")
    s.once(T0 + timedelta(seconds=30), "missing", name="ghost")
    await s.setup()
    clock.advance(31)
    await s.tick()
    await drain(s)
    assert ran == [1] and (await s.get("one")).status == "completed"
    ghost = await s.get("ghost")
    assert ghost.status == "failed" and "missing" in ghost.last_error
    await s.stop()


async def test_pause_resume_run_now_remove(tmp_path):
    ran = []

    async def t():
        ran.append(1)

    s, clock = make_sched(tmp_path, {"t": t})
    s.every(100, "t", name="p")
    await s.setup()
    await s.pause("p")
    clock.advance(101)
    assert await s.tick() == 0
    await s.resume("p")
    await s.run_now("p")
    assert await s.tick() == 1
    await drain(s)
    assert ran == [1]
    assert await s.remove("p")
    assert await s.jobs() == []
    await s.stop()


async def test_restart_persistence_misfire_and_recovery(tmp_path):
    ran = []

    async def t():
        ran.append(1)

    clock = Clock()
    s, _ = make_sched(tmp_path, {"t": t}, clock=clock, misfire_grace=60)
    s.daily("10:30", "t", name="d", tz="UTC")
    s.daily("10:30", "t", name="skipme", tz="UTC", misfire="skip")
    await s.setup()
    # simulate a crash in the middle of a run: lock held by a dead pid on this host
    job = await s.get("d")
    await s.store.claim(job.id, f"{s.node}:999999:x", clock.now, clock.now + 10_000)
    await s.store.db.close()

    clock.advance(2 * 3600)  # offline past 10:30
    s2, _ = make_sched(tmp_path, {"t": t}, clock=clock, misfire_grace=60)
    s2.daily("10:30", "t", name="d", tz="UTC")  # re-declared after restart: same job, history kept
    s2.daily("10:30", "t", name="skipme", tz="UTC", misfire="skip")
    await s2.setup()
    assert len(await s2.jobs()) == 2
    await s2.tick()
    await drain(s2)
    assert ran == [1], "run_once policy runs a missed job once"
    skipped = await s2.history("skipme")
    assert skipped[0].status == "missed"
    nxt = datetime.fromtimestamp((await s2.get("d")).next_run, UTC)
    assert nxt == datetime(2026, 12, 2, 10, 30, tzinfo=UTC)
    await s2.stop()


async def test_duplicate_execution_prevented_across_schedulers(tmp_path):
    ran = []

    async def t():
        await asyncio.sleep(0.01)
        ran.append(1)

    clock = Clock()
    s1, _ = make_sched(tmp_path, {"t": t}, clock=clock)
    s1.every(10, "t", name="x")
    await s1.setup()
    s2, _ = make_sched(tmp_path, {"t": t}, clock=clock)
    await s2.setup()
    clock.advance(11)
    await asyncio.gather(s1.tick(), s2.tick())
    await drain(s1)
    await drain(s2)
    assert ran == [1]
    await s1.stop()
    await s2.stop()


async def test_bot_scheduler_dx(tmp_path):
    fake, bot = make_bot(tmp_path)
    posted = []

    @bot.task
    async def publish_daily_post():
        posted.append(True)

    job = bot.scheduler.daily(time="18:00", task="publish_daily_post")
    await bot.start()
    stored = await bot.scheduler.get(job.name)
    assert stored.task == "publish_daily_post"
    await bot.scheduler.run_now(job.name)
    for _ in range(50):
        if posted:
            break
        await asyncio.sleep(0.02)
    assert posted == [True]
    await bot.stop()


@pytest.mark.skipif(
    not __import__("os").environ.get("INSTAX_TEST_POSTGRES_DSN"),
    reason="set INSTAX_TEST_POSTGRES_DSN to test the PostgreSQL job store",
)
async def test_postgres_store_roundtrip():
    import os

    from instax.scheduler import PostgresJobStore

    ran = []

    async def t():
        ran.append(1)

    clock = Clock()
    s = Scheduler(PostgresJobStore(os.environ["INSTAX_TEST_POSTGRES_DSN"]), lambda n: t, clock=clock)
    s.every(10, "t", name=f"pg-{os.getpid()}")
    await s.setup()
    clock.advance(11)
    await s.tick()
    await drain(s)
    assert ran == [1]
    await s.remove(f"pg-{os.getpid()}")
    await s.stop()
