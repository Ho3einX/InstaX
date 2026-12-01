"""PostgreSQL job store tested WITHOUT a PostgreSQL server.

No Postgres server is available in CI/sandbox, so ``asyncpg`` is replaced with a
small fake that speaks the same API surface (create_pool / acquire / execute /
fetch / close) and runs the SQL on an in-memory SQLite database after mapping
``$n`` placeholders back. This checks the store's SQL generation, placeholder
numbering, status-string parsing, ``ON CONFLICT`` duplicate prevention and the
scheduler semantics on top of it. It does not prove Postgres dialect details;
for that, set ``INSTAX_TEST_POSTGRES_DSN`` and run tests/test_scheduler.py.
"""

from __future__ import annotations

import re
import sqlite3
import sys
import types

import pytest

from instax.scheduler import JOB_ACTIVE, PostgresJobStore, Scheduler, create_store
from instax.scheduler.store import Job, JobRun
from tests.test_scheduler import Clock, drain

_PLACEHOLDER = re.compile(r"\$(\d+)")


class FakeConn:
    def __init__(self, db: sqlite3.Connection, log: list[str]) -> None:
        self.db = db
        self.log = log

    def _sql(self, sql: str, args: tuple) -> str:
        self.log.append(sql)
        numbers = [int(n) for n in _PLACEHOLDER.findall(sql)]
        assert numbers == list(range(1, len(args) + 1)), f"placeholders {numbers} do not match {len(args)} args"
        assert "?" not in sql, "qmark placeholders must be converted for asyncpg"
        return _PLACEHOLDER.sub("?", sql)

    async def execute(self, sql: str, *args) -> str:
        if not args and ";" in sql.strip().rstrip(";"):
            # schema script
            assert "BIGSERIAL PRIMARY KEY" in sql and "DOUBLE PRECISION" in sql and "AUTOINCREMENT" not in sql
            self.log.append(sql)
            self.db.executescript(sql.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT"))
            return "CREATE TABLE"
        cur = self.db.execute(self._sql(sql, args), args)
        self.db.commit()
        verb = sql.strip().split()[0].upper()
        return f"INSERT 0 {cur.rowcount}" if verb == "INSERT" else f"{verb} {cur.rowcount}"

    async def fetch(self, sql: str, *args) -> list[dict]:
        cur = self.db.execute(self._sql(sql, args), args)
        rows = cur.fetchall()
        self.db.commit()
        cols = [c[0] for c in cur.description or []]
        return [dict(zip(cols, r)) for r in rows]


class FakePool:
    def __init__(self, dsn: str, log: list[str]) -> None:
        self.dsn = dsn
        self.db = sqlite3.connect(":memory:")
        self.log = log
        self.closed = False

    def acquire(self):
        pool = self

        class _Ctx:
            async def __aenter__(self):
                assert not pool.closed
                return FakeConn(pool.db, pool.log)

            async def __aexit__(self, *exc):
                return False

        return _Ctx()

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_asyncpg(monkeypatch):
    log: list[str] = []
    pools: list[FakePool] = []
    mod = types.ModuleType("asyncpg")

    async def create_pool(dsn, min_size=1, max_size=4):
        pool = FakePool(dsn, log)
        pools.append(pool)
        return pool

    mod.create_pool = create_pool  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "asyncpg", mod)
    return types.SimpleNamespace(log=log, pools=pools)


def _job(name: str, next_run: float) -> Job:
    return Job(
        id=f"job_{name}",
        name=name,
        task="t",
        trigger={"kind": "interval", "seconds": 10},
        kwargs={"a": 1},
        status=JOB_ACTIVE,
        next_run=next_run,
        retry={"max_attempts": 2, "base_delay": 1, "max_delay": 5},
    )


async def test_store_crud_claim_and_duplicate_runs(fake_asyncpg):
    store = create_store("postgres", dsn="postgresql://fake/db")
    assert isinstance(store, PostgresJobStore)
    await store.setup()
    await store.upsert_job(_job("a", 100.0))
    await store.upsert_job(_job("a", 50.0))  # upsert updates
    assert (await store.get_job("job_a")).next_run == 50.0
    assert [j.name for j in await store.due_jobs(60.0, 10)] == ["a"]

    assert await store.claim("job_a", "node:1:x", 60.0, 120.0) is True
    assert await store.claim("job_a", "node:2:y", 61.0, 121.0) is False  # already locked
    await store.release("job_a", "node:1:x", next_run=200.0)
    assert (await store.get_job("job_a")).next_run == 200.0

    run = JobRun(job_id="job_a", run_key="job_a:50:1", scheduled_for=50.0, started_at=60.0, attempt=1, status="running")
    assert await store.add_run(run) is True and run.id is not None
    dup = JobRun(job_id="job_a", run_key="job_a:50:1", scheduled_for=50.0, started_at=61.0, attempt=1, status="running")
    assert await store.add_run(dup) is False  # ON CONFLICT DO NOTHING
    await store.finish_run(run.id, status="success", finished_at=61.0)
    assert [r.status for r in await store.list_runs("job_a")] == ["success"]

    await store.update_job("job_a", kwargs={"b": 2})
    assert (await store.get_job("job_a")).kwargs == {"b": 2}
    assert await store.delete_job("job_a") is True
    assert await store.delete_job("job_a") is False
    await store.close()
    assert fake_asyncpg.pools[0].closed
    assert any("$1" in sql for sql in fake_asyncpg.log)


async def test_recover_releases_stale_locks(fake_asyncpg):
    store = PostgresJobStore("postgresql://fake/db")
    await store.setup()
    await store.upsert_job(_job("b", 10.0))
    await store.claim("job_b", "host:999999:z", 10.0, 20.0)
    run = JobRun(job_id="job_b", run_key="k", scheduled_for=10.0, started_at=10.0, attempt=1, status="running")
    await store.add_run(run)
    recovered = await store.recover("host", lambda owner: False, 15.0)
    assert recovered == ["job_b"]
    assert (await store.list_runs("job_b"))[0].status == "interrupted"
    assert await store.claim("job_b", "host:1:a", 15.0, 30.0)
    await store.close()


async def test_scheduler_on_postgres_store(fake_asyncpg):
    ran: list[int] = []

    async def task():
        ran.append(1)

    clock = Clock()
    s = Scheduler(PostgresJobStore("postgresql://fake/db"), lambda n: task, clock=clock)
    s.every(10, "task", name="pg-job")
    await s.setup()
    clock.advance(11)
    assert await s.tick() == 1
    await drain(s)
    assert ran == [1]
    job = await s.get("pg-job")
    assert job.run_count == 1 and job.lock_owner is None
    await s.pause("pg-job")
    clock.advance(30)
    assert await s.tick() == 0
    await s.stop()


def test_postgres_backend_requires_dsn():
    from instax.exceptions import SchedulerError

    with pytest.raises(SchedulerError):
        create_store("postgres", dsn=None)


async def test_missing_asyncpg_gives_clear_error(monkeypatch):
    from instax.exceptions import StorageError

    monkeypatch.setitem(sys.modules, "asyncpg", None)
    with pytest.raises(StorageError, match=r"instax\[postgres\]"):
        await PostgresJobStore("postgresql://x/y").setup()
