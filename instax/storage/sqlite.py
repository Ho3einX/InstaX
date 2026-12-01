"""Async wrapper around :mod:`sqlite3`.

All statements for one database run on a single dedicated worker thread, so the
connection is never shared between threads and the event loop never blocks on
disk I/O. WAL mode is enabled for file databases.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypeVar

from instax.exceptions import StorageError
from instax.utils.fs import ensure_dir, harden_file

T = TypeVar("T")
Row = dict[str, Any]


class SQLiteDatabase:
    """A single SQLite database accessed from asyncio code."""

    def __init__(self, path: str | os.PathLike[str] = ":memory:") -> None:
        self.path = str(path)
        self._executor: ThreadPoolExecutor | None = None
        self._conn: sqlite3.Connection | None = None
        self._schemas: set[str] = set()
        self._open_lock = asyncio.Lock()

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    async def open(self) -> SQLiteDatabase:
        async with self._open_lock:
            if self._conn is not None:
                return self
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="instax-sqlite")
            loop = asyncio.get_running_loop()
            self._conn = await loop.run_in_executor(self._executor, self._connect)
        return self

    def _connect(self) -> sqlite3.Connection:
        if self.path != ":memory:":
            ensure_dir(Path(self.path).parent)
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        if self.path != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            harden_file(self.path)
        return conn

    async def close(self) -> None:
        if self._conn is None:
            return
        conn, executor = self._conn, self._executor
        self._conn = None
        loop = asyncio.get_running_loop()
        assert executor is not None
        await loop.run_in_executor(executor, conn.close)
        executor.shutdown(wait=True)
        self._executor = None

    async def __aenter__(self) -> SQLiteDatabase:
        return await self.open()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def run(self, func: Callable[[sqlite3.Connection], T]) -> T:
        """Run ``func(connection)`` on the database thread."""
        if self._conn is None:
            await self.open()
        conn = self._conn
        assert conn is not None and self._executor is not None
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(self._executor, func, conn)
        except sqlite3.Error as exc:
            raise StorageError(f"SQLite error: {exc}") from exc

    async def ensure_schema(self, name: str, script: str) -> None:
        """Execute a ``CREATE ... IF NOT EXISTS`` script once per process."""
        if name in self._schemas:
            return
        await self.run(lambda c: c.executescript(script))
        self._schemas.add(name)

    async def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> int:
        """Execute one statement; returns ``lastrowid`` for inserts, else rowcount."""

        def _do(c: sqlite3.Connection) -> int:
            cur = c.execute(sql, params)
            if sql.lstrip().upper().startswith("INSERT"):
                return int(cur.lastrowid or 0)
            return int(cur.rowcount)

        return await self.run(_do)

    async def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        rows = list(rows)
        await self.run(lambda c: c.executemany(sql, rows))

    async def fetchall(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> list[Row]:
        return await self.run(lambda c: [dict(r) for r in c.execute(sql, params).fetchall()])

    async def fetchone(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> Row | None:
        def _do(c: sqlite3.Connection) -> Row | None:
            row = c.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

        return await self.run(_do)

    async def transaction(self, func: Callable[[sqlite3.Connection], T]) -> T:
        """Run ``func`` inside ``BEGIN IMMEDIATE`` ... ``COMMIT`` (rollback on error)."""

        def _do(c: sqlite3.Connection) -> T:
            c.execute("BEGIN IMMEDIATE")
            try:
                result = func(c)
            except BaseException:
                c.execute("ROLLBACK")
                raise
            c.execute("COMMIT")
            return result

        return await self.run(_do)
