"""Job persistence behind one protocol: SQLite (default) and PostgreSQL (optional, asyncpg).

Duplicate execution is prevented twice: a job is *claimed* with an atomic
conditional UPDATE (lock owner + lock expiry), and every run inserts a row with
a UNIQUE ``run_key`` (job id + scheduled time + attempt). If two schedulers
share a database, only one of them can insert the run row.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol, runtime_checkable

from instax.exceptions import JobNotFoundError, StorageError
from instax.storage import SQLiteDatabase
from instax.utils.retry import RetryPolicy

JOB_ACTIVE, JOB_PAUSED, JOB_COMPLETED, JOB_FAILED = "active", "paused", "completed", "failed"
RUN_RUNNING, RUN_SUCCESS, RUN_FAILED, RUN_MISSED, RUN_INTERRUPTED = (
    "running",
    "success",
    "failed",
    "missed",
    "interrupted",
)


@dataclass
class Job:
    id: str
    name: str
    task: str
    trigger: dict[str, Any]
    kwargs: dict[str, Any] = field(default_factory=dict)
    status: str = JOB_ACTIVE
    priority: int = 0
    next_run: float | None = None
    last_run: float | None = None
    last_status: str | None = None
    last_error: str | None = None
    run_count: int = 0
    fail_count: int = 0
    retry_attempt: int = 0
    max_runs: int | None = None
    retry: dict[str, Any] = field(default_factory=lambda: RetryPolicy(max_attempts=3, base_delay=60).to_dict())
    misfire: str = "run_once"
    misfire_grace: float | None = None
    timeout: float | None = None
    owner: str | None = None
    lock_owner: str | None = None
    lock_until: float | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    JSON_FIELDS = ("trigger", "kwargs", "retry")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def retry_policy(self) -> RetryPolicy:
        return RetryPolicy.from_dict(self.retry)

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> Job:
        data = dict(row)
        for f in cls.JSON_FIELDS:
            if isinstance(data.get(f), str):
                data[f] = json.loads(data[f])
        return cls(**data)

    def to_row(self) -> dict[str, Any]:
        data = self.to_dict()
        for f in self.JSON_FIELDS:
            data[f] = json.dumps(data[f], default=str)
        return data


@dataclass
class JobRun:
    job_id: str
    run_key: str
    scheduled_for: float
    started_at: float
    attempt: int = 1
    status: str = RUN_RUNNING
    finished_at: float | None = None
    duration: float | None = None
    error: str | None = None
    result: str | None = None
    id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_JOB_COLUMNS = [f for f in Job.__dataclass_fields__ if f != "JSON_FIELDS"]
_RUN_COLUMNS = [
    "job_id",
    "run_key",
    "scheduled_for",
    "started_at",
    "attempt",
    "status",
    "finished_at",
    "duration",
    "error",
    "result",
]


@runtime_checkable
class JobStore(Protocol):
    async def setup(self) -> None: ...
    async def close(self) -> None: ...
    async def upsert_job(self, job: Job) -> None: ...
    async def get_job(self, job_id: str) -> Job: ...
    async def list_jobs(self, status: str | None = None) -> list[Job]: ...
    async def update_job(self, job_id: str, **fields: Any) -> None: ...
    async def delete_job(self, job_id: str) -> bool: ...
    async def due_jobs(self, now: float, limit: int) -> list[Job]: ...
    async def claim(self, job_id: str, owner: str, now: float, until: float) -> bool: ...
    async def release(self, job_id: str, owner: str, **fields: Any) -> None: ...
    async def add_run(self, run: JobRun) -> bool: ...
    async def finish_run(self, run_id: int, **fields: Any) -> None: ...
    async def list_runs(self, job_id: str | None = None, limit: int = 50) -> list[JobRun]: ...
    async def recover(self, node: str, alive: Any, now: float) -> list[str]: ...


_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduler_jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    task TEXT NOT NULL,
    trigger TEXT NOT NULL,
    kwargs TEXT NOT NULL,
    status TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    next_run REAL,
    last_run REAL,
    last_status TEXT,
    last_error TEXT,
    run_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    retry_attempt INTEGER NOT NULL DEFAULT 0,
    max_runs INTEGER,
    retry TEXT NOT NULL,
    misfire TEXT NOT NULL,
    misfire_grace REAL,
    timeout REAL,
    owner TEXT,
    lock_owner TEXT,
    lock_until REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sched_due ON scheduler_jobs(status, next_run, priority);
CREATE TABLE IF NOT EXISTS scheduler_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    run_key TEXT NOT NULL UNIQUE,
    scheduled_for REAL NOT NULL,
    started_at REAL NOT NULL,
    attempt INTEGER NOT NULL,
    status TEXT NOT NULL,
    finished_at REAL,
    duration REAL,
    error TEXT,
    result TEXT
);
CREATE INDEX IF NOT EXISTS idx_sched_runs_job ON scheduler_runs(job_id, started_at);
"""


class SQLiteJobStore:
    def __init__(self, db: SQLiteDatabase | str | os.PathLike[str]) -> None:
        self.db = db if isinstance(db, SQLiteDatabase) else SQLiteDatabase(db)
        self._owns_db = not isinstance(db, SQLiteDatabase)

    async def setup(self) -> None:
        await self.db.open()
        await self.db.ensure_schema("scheduler", _SQLITE_SCHEMA)

    async def close(self) -> None:
        if self._owns_db:
            await self.db.close()

    async def upsert_job(self, job: Job) -> None:
        row = job.to_row()
        cols = ", ".join(_JOB_COLUMNS)
        marks = ", ".join("?" for _ in _JOB_COLUMNS)
        updates = ", ".join(f"{c}=excluded.{c}" for c in _JOB_COLUMNS if c not in ("id", "created_at"))
        await self.db.execute(
            f"INSERT INTO scheduler_jobs ({cols}) VALUES ({marks}) ON CONFLICT(id) DO UPDATE SET {updates}",
            [row[c] for c in _JOB_COLUMNS],
        )

    async def get_job(self, job_id: str) -> Job:
        row = await self.db.fetchone("SELECT * FROM scheduler_jobs WHERE id=?", (job_id,))
        if row is None:
            raise JobNotFoundError(f"job {job_id!r} not found")
        return Job.from_row(row)

    async def list_jobs(self, status: str | None = None) -> list[Job]:
        if status:
            rows = await self.db.fetchall(
                "SELECT * FROM scheduler_jobs WHERE status=? ORDER BY priority DESC, next_run", (status,)
            )
        else:
            rows = await self.db.fetchall("SELECT * FROM scheduler_jobs ORDER BY priority DESC, next_run")
        return [Job.from_row(r) for r in rows]

    async def update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        for f in Job.JSON_FIELDS:
            if f in fields:
                fields[f] = json.dumps(fields[f], default=str)
        bad = set(fields) - set(_JOB_COLUMNS)
        if bad:
            raise StorageError(f"unknown job fields {sorted(bad)}")
        sets = ", ".join(f"{k}=?" for k in fields)
        n = await self.db.execute(f"UPDATE scheduler_jobs SET {sets} WHERE id=?", [*fields.values(), job_id])
        if not n:
            raise JobNotFoundError(f"job {job_id!r} not found")

    async def delete_job(self, job_id: str) -> bool:
        return bool(await self.db.execute("DELETE FROM scheduler_jobs WHERE id=?", (job_id,)))

    async def due_jobs(self, now: float, limit: int) -> list[Job]:
        rows = await self.db.fetchall(
            "SELECT * FROM scheduler_jobs WHERE status=? AND next_run IS NOT NULL AND next_run<=? "
            "AND (lock_owner IS NULL OR lock_until<?) ORDER BY priority DESC, next_run ASC LIMIT ?",
            (JOB_ACTIVE, now, now, limit),
        )
        return [Job.from_row(r) for r in rows]

    async def claim(self, job_id: str, owner: str, now: float, until: float) -> bool:
        n = await self.db.execute(
            "UPDATE scheduler_jobs SET lock_owner=?, lock_until=? WHERE id=? AND status=? "
            "AND (lock_owner IS NULL OR lock_until<?)",
            (owner, until, job_id, JOB_ACTIVE, now),
        )
        return n == 1

    async def release(self, job_id: str, owner: str, **fields: Any) -> None:
        fields.update(lock_owner=None, lock_until=None, updated_at=time.time())
        for f in Job.JSON_FIELDS:
            if f in fields:
                fields[f] = json.dumps(fields[f], default=str)
        sets = ", ".join(f"{k}=?" for k in fields)
        await self.db.execute(
            f"UPDATE scheduler_jobs SET {sets} WHERE id=? AND lock_owner=?", [*fields.values(), job_id, owner]
        )

    async def add_run(self, run: JobRun) -> bool:
        data = run.to_dict()
        try:
            run.id = await self.db.run(
                lambda c: (
                    c.execute(
                        f"INSERT INTO scheduler_runs ({', '.join(_RUN_COLUMNS)}) "
                        f"VALUES ({', '.join('?' for _ in _RUN_COLUMNS)})",
                        [data[c] for c in _RUN_COLUMNS],
                    ).lastrowid
                )
            )
        except sqlite3.IntegrityError:
            return False
        return True

    async def finish_run(self, run_id: int, **fields: Any) -> None:
        sets = ", ".join(f"{k}=?" for k in fields)
        await self.db.execute(f"UPDATE scheduler_runs SET {sets} WHERE id=?", [*fields.values(), run_id])

    async def list_runs(self, job_id: str | None = None, limit: int = 50) -> list[JobRun]:
        if job_id:
            rows = await self.db.fetchall(
                "SELECT * FROM scheduler_runs WHERE job_id=? ORDER BY id DESC LIMIT ?", (job_id, limit)
            )
        else:
            rows = await self.db.fetchall("SELECT * FROM scheduler_runs ORDER BY id DESC LIMIT ?", (limit,))
        return [JobRun(**r) for r in rows]

    async def recover(self, node: str, alive: Any, now: float) -> list[str]:
        """Release locks left by dead processes on this node and mark their runs interrupted."""
        rows = await self.db.fetchall(
            "SELECT id, lock_owner, lock_until FROM scheduler_jobs WHERE lock_owner IS NOT NULL"
        )
        recovered: list[str] = []
        for r in rows:
            owner = r["lock_owner"] or ""
            dead = (r["lock_until"] or 0) < now or (owner.startswith(f"{node}:") and not alive(owner))
            if dead:
                await self.db.execute(
                    "UPDATE scheduler_jobs SET lock_owner=NULL, lock_until=NULL WHERE id=?", (r["id"],)
                )
                await self.db.execute(
                    "UPDATE scheduler_runs SET status=?, finished_at=?, error=? WHERE job_id=? AND status=?",
                    (RUN_INTERRUPTED, now, "process stopped during run", r["id"], RUN_RUNNING),
                )
                recovered.append(r["id"])
        return recovered


class PostgresJobStore:
    """PostgreSQL job store (``pip install 'instax[postgres]'``). Same semantics as SQLite."""

    def __init__(self, dsn: str, *, min_size: int = 1, max_size: int = 4) -> None:
        self.dsn = dsn
        self.min_size = min_size
        self.max_size = max_size
        self.pool: Any = None

    async def setup(self) -> None:
        try:
            import asyncpg  # type: ignore[import-not-found,unused-ignore]
        except ImportError as exc:
            raise StorageError("PostgreSQL support needs: pip install 'instax[postgres]'") from exc
        self.pool = await asyncpg.create_pool(self.dsn, min_size=self.min_size, max_size=self.max_size)
        schema = _SQLITE_SCHEMA.replace("REAL", "DOUBLE PRECISION").replace(
            "INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY"
        )
        async with self.pool.acquire() as conn:
            await conn.execute(schema)

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()

    @staticmethod
    def _q(sql: str) -> str:
        out, n = [], 0
        for ch in sql:
            if ch == "?":
                n += 1
                out.append(f"${n}")
            else:
                out.append(ch)
        return "".join(out)

    async def _execute(self, sql: str, *args: Any) -> int:
        async with self.pool.acquire() as conn:
            status = await conn.execute(self._q(sql), *args)
        try:
            return int(str(status).split()[-1])
        except (ValueError, IndexError):
            return 0

    async def _fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            return [dict(r) for r in await conn.fetch(self._q(sql), *args)]

    async def upsert_job(self, job: Job) -> None:
        row = job.to_row()
        cols = ", ".join(_JOB_COLUMNS)
        marks = ", ".join("?" for _ in _JOB_COLUMNS)
        updates = ", ".join(f"{c}=EXCLUDED.{c}" for c in _JOB_COLUMNS if c not in ("id", "created_at"))
        await self._execute(
            f"INSERT INTO scheduler_jobs ({cols}) VALUES ({marks}) ON CONFLICT(id) DO UPDATE SET {updates}",
            *[row[c] for c in _JOB_COLUMNS],
        )

    async def get_job(self, job_id: str) -> Job:
        rows = await self._fetch("SELECT * FROM scheduler_jobs WHERE id=?", job_id)
        if not rows:
            raise JobNotFoundError(f"job {job_id!r} not found")
        return Job.from_row(rows[0])

    async def list_jobs(self, status: str | None = None) -> list[Job]:
        if status:
            rows = await self._fetch(
                "SELECT * FROM scheduler_jobs WHERE status=? ORDER BY priority DESC, next_run", status
            )
        else:
            rows = await self._fetch("SELECT * FROM scheduler_jobs ORDER BY priority DESC, next_run")
        return [Job.from_row(r) for r in rows]

    async def update_job(self, job_id: str, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        for f in Job.JSON_FIELDS:
            if f in fields:
                fields[f] = json.dumps(fields[f], default=str)
        bad = set(fields) - set(_JOB_COLUMNS)
        if bad:
            raise StorageError(f"unknown job fields {sorted(bad)}")
        sets = ", ".join(f"{k}=?" for k in fields)
        if not await self._execute(f"UPDATE scheduler_jobs SET {sets} WHERE id=?", *fields.values(), job_id):
            raise JobNotFoundError(f"job {job_id!r} not found")

    async def delete_job(self, job_id: str) -> bool:
        return bool(await self._execute("DELETE FROM scheduler_jobs WHERE id=?", job_id))

    async def due_jobs(self, now: float, limit: int) -> list[Job]:
        rows = await self._fetch(
            "SELECT * FROM scheduler_jobs WHERE status=? AND next_run IS NOT NULL AND next_run<=? "
            "AND (lock_owner IS NULL OR lock_until<?) ORDER BY priority DESC, next_run ASC LIMIT ?",
            JOB_ACTIVE,
            now,
            now,
            limit,
        )
        return [Job.from_row(r) for r in rows]

    async def claim(self, job_id: str, owner: str, now: float, until: float) -> bool:
        return (
            await self._execute(
                "UPDATE scheduler_jobs SET lock_owner=?, lock_until=? WHERE id=? AND status=? "
                "AND (lock_owner IS NULL OR lock_until<?)",
                owner,
                until,
                job_id,
                JOB_ACTIVE,
                now,
            )
            == 1
        )

    async def release(self, job_id: str, owner: str, **fields: Any) -> None:
        fields.update(lock_owner=None, lock_until=None, updated_at=time.time())
        sets = ", ".join(f"{k}=?" for k in fields)
        await self._execute(
            f"UPDATE scheduler_jobs SET {sets} WHERE id=? AND lock_owner=?", *fields.values(), job_id, owner
        )

    async def add_run(self, run: JobRun) -> bool:
        data = run.to_dict()
        sql = (
            f"INSERT INTO scheduler_runs ({', '.join(_RUN_COLUMNS)}) VALUES "
            f"({', '.join('?' for _ in _RUN_COLUMNS)}) ON CONFLICT (run_key) DO NOTHING RETURNING id"
        )
        rows = await self._fetch(sql, *[data[c] for c in _RUN_COLUMNS])
        if not rows:
            return False
        run.id = int(rows[0]["id"])
        return True

    async def finish_run(self, run_id: int, **fields: Any) -> None:
        sets = ", ".join(f"{k}=?" for k in fields)
        await self._execute(f"UPDATE scheduler_runs SET {sets} WHERE id=?", *fields.values(), run_id)

    async def list_runs(self, job_id: str | None = None, limit: int = 50) -> list[JobRun]:
        if job_id:
            rows = await self._fetch(
                "SELECT * FROM scheduler_runs WHERE job_id=? ORDER BY id DESC LIMIT ?", job_id, limit
            )
        else:
            rows = await self._fetch("SELECT * FROM scheduler_runs ORDER BY id DESC LIMIT ?", limit)
        return [JobRun(**r) for r in rows]

    async def recover(self, node: str, alive: Any, now: float) -> list[str]:
        rows = await self._fetch("SELECT id, lock_owner, lock_until FROM scheduler_jobs WHERE lock_owner IS NOT NULL")
        recovered: list[str] = []
        for r in rows:
            owner = r["lock_owner"] or ""
            if (r["lock_until"] or 0) < now or (owner.startswith(f"{node}:") and not alive(owner)):
                await self._execute("UPDATE scheduler_jobs SET lock_owner=NULL, lock_until=NULL WHERE id=?", r["id"])
                await self._execute(
                    "UPDATE scheduler_runs SET status=?, finished_at=?, error=? WHERE job_id=? AND status=?",
                    RUN_INTERRUPTED,
                    now,
                    "process stopped during run",
                    r["id"],
                    RUN_RUNNING,
                )
                recovered.append(r["id"])
        return recovered
