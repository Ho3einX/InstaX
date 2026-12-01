"""Persistence: an async SQLite database plus a namespaced key/value store and record tables."""

from __future__ import annotations

import json
import time
from typing import Any

from instax.storage.sqlite import Row, SQLiteDatabase

_KV_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (namespace, key)
);
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collection TEXT NOT NULL,
    created_at REAL NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_collection ON records(collection, created_at);
"""


class KeyValueStore:
    """JSON values stored under ``(namespace, key)``. Plugins get their own namespace."""

    def __init__(self, db: SQLiteDatabase, namespace: str) -> None:
        self.db = db
        self.namespace = namespace

    async def _ready(self) -> None:
        await self.db.ensure_schema("kv", _KV_SCHEMA)

    async def get(self, key: str, default: Any = None) -> Any:
        await self._ready()
        row = await self.db.fetchone(
            "SELECT value FROM kv WHERE namespace=? AND key=?", (self.namespace, key)
        )
        return json.loads(row["value"]) if row else default

    async def set(self, key: str, value: Any) -> None:
        await self._ready()
        await self.db.execute(
            "INSERT INTO kv(namespace, key, value, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(namespace, key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (self.namespace, key, json.dumps(value, default=str, ensure_ascii=False), time.time()),
        )

    async def delete(self, key: str) -> bool:
        await self._ready()
        return bool(await self.db.execute("DELETE FROM kv WHERE namespace=? AND key=?", (self.namespace, key)))

    async def keys(self, prefix: str = "") -> list[str]:
        await self._ready()
        rows = await self.db.fetchall(
            "SELECT key FROM kv WHERE namespace=? AND key LIKE ? ORDER BY key",
            (self.namespace, prefix.replace("%", r"\%") + "%"),
        )
        return [r["key"] for r in rows]

    async def items(self) -> dict[str, Any]:
        await self._ready()
        rows = await self.db.fetchall("SELECT key, value FROM kv WHERE namespace=?", (self.namespace,))
        return {r["key"]: json.loads(r["value"]) for r in rows}


class RecordStore:
    """Append-only JSON records grouped by collection (history, snapshots, logs)."""

    def __init__(self, db: SQLiteDatabase, prefix: str = "") -> None:
        self.db = db
        self.prefix = prefix

    def _c(self, collection: str) -> str:
        return f"{self.prefix}{collection}"

    async def add(self, collection: str, data: dict[str, Any], *, created_at: float | None = None) -> int:
        await self.db.ensure_schema("kv", _KV_SCHEMA)
        return await self.db.execute(
            "INSERT INTO records(collection, created_at, data) VALUES (?,?,?)",
            (self._c(collection), created_at or time.time(), json.dumps(data, default=str, ensure_ascii=False)),
        )

    async def list(
        self, collection: str, *, limit: int = 100, since: float | None = None, newest_first: bool = True
    ) -> list[dict[str, Any]]:
        await self.db.ensure_schema("kv", _KV_SCHEMA)
        order = "DESC" if newest_first else "ASC"
        rows = await self.db.fetchall(
            f"SELECT id, created_at, data FROM records WHERE collection=? AND created_at>=? "
            f"ORDER BY created_at {order}, id {order} LIMIT ?",
            (self._c(collection), since or 0.0, limit),
        )
        return [{"id": r["id"], "created_at": r["created_at"], **json.loads(r["data"])} for r in rows]

    async def count(self, collection: str) -> int:
        await self.db.ensure_schema("kv", _KV_SCHEMA)
        row = await self.db.fetchone("SELECT COUNT(*) AS n FROM records WHERE collection=?", (self._c(collection),))
        return int(row["n"]) if row else 0

    async def clear(self, collection: str) -> int:
        await self.db.ensure_schema("kv", _KV_SCHEMA)
        return await self.db.execute("DELETE FROM records WHERE collection=?", (self._c(collection),))


__all__ = ["KeyValueStore", "RecordStore", "Row", "SQLiteDatabase"]
