"""Human review queue.

Anything that interacts with other people's content or sends a message on the
user's behalf as the result of automation (comment replies, auto DM replies,
algorithm suggestions) is submitted here first. Nothing is executed until a
human approves the item, via the CLI, a DM command, or ``approve()`` in code.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any

from instax.exceptions import ReviewError
from instax.logging import AuditLog, get_logger
from instax.storage import SQLiteDatabase
from instax.utils import new_id

_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_items (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    target TEXT,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    source TEXT,
    reason TEXT,
    dedupe_key TEXT UNIQUE,
    created_at REAL NOT NULL,
    decided_at REAL,
    decided_by TEXT,
    executed_at REAL,
    result TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_review_status ON review_items(status, created_at);
"""

PENDING, APPROVED, REJECTED, EXECUTED, FAILED = "pending", "approved", "rejected", "executed", "failed"

Executor = Callable[[dict[str, Any]], Awaitable[Any]]
EmitFn = Callable[[str, dict[str, Any]], Any]


@dataclass
class ReviewItem:
    id: str
    kind: str
    target: str | None
    payload: dict[str, Any]
    status: str
    source: str | None
    reason: str | None
    dedupe_key: str | None
    created_at: float
    decided_at: float | None = None
    decided_by: str | None = None
    executed_at: float | None = None
    result: Any = None
    error: str | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> ReviewItem:
        row = dict(row)
        row["payload"] = json.loads(row["payload"])
        row["result"] = json.loads(row["result"]) if row.get("result") else None
        return cls(**row)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ReviewQueue:
    def __init__(self, db: SQLiteDatabase, *, audit: AuditLog | None = None, emit: EmitFn | None = None) -> None:
        self.db = db
        self.audit = audit or AuditLog(None)
        self.emit = emit
        self._executors: dict[str, Executor] = {}
        self.log = get_logger("review")

    async def _ready(self) -> None:
        await self.db.ensure_schema("review_items", _SCHEMA)

    def register_executor(self, kind: str, func: Executor) -> None:
        """Register what to do when an item of ``kind`` is approved."""
        self._executors[kind] = func

    def kinds(self) -> list[str]:
        return sorted(self._executors)

    async def _emit(self, name: str, item: ReviewItem) -> None:
        if self.emit is None:
            return
        try:
            res = self.emit(name, {"item": item.to_dict()})
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            self.log.exception("review event listener failed")

    async def submit(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        target: str | None = None,
        source: str | None = None,
        reason: str | None = None,
        dedupe_key: str | None = None,
    ) -> ReviewItem:
        """Queue an action for approval. A repeated ``dedupe_key`` returns the existing item."""
        await self._ready()
        if dedupe_key:
            existing = await self.db.fetchone("SELECT * FROM review_items WHERE dedupe_key=?", (dedupe_key,))
            if existing:
                return ReviewItem.from_row(existing)
        item = ReviewItem(
            id=new_id("r_"),
            kind=kind,
            target=target,
            payload=payload,
            status=PENDING,
            source=source,
            reason=reason,
            dedupe_key=dedupe_key,
            created_at=time.time(),
        )
        await self.db.execute(
            "INSERT INTO review_items(id, kind, target, payload, status, source, reason, dedupe_key, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                item.id,
                kind,
                target,
                json.dumps(payload, default=str),
                PENDING,
                source,
                reason,
                dedupe_key,
                item.created_at,
            ),
        )
        self.audit.record("review_submitted", actor=source or "system", target=item.id, kind=kind)
        await self._emit("review.submitted", item)
        return item

    async def get(self, item_id: str) -> ReviewItem:
        await self._ready()
        row = await self.db.fetchone("SELECT * FROM review_items WHERE id=?", (item_id,))
        if row is None:
            raise ReviewError(f"review item {item_id!r} not found")
        return ReviewItem.from_row(row)

    async def list(
        self, status: str | None = PENDING, *, kind: str | None = None, limit: int = 100
    ) -> list[ReviewItem]:
        await self._ready()
        sql = "SELECT * FROM review_items WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status=?"
            params.append(status)
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        sql += " ORDER BY created_at ASC LIMIT ?"
        params.append(limit)
        return [ReviewItem.from_row(r) for r in await self.db.fetchall(sql, params)]

    async def count(self, status: str = PENDING) -> int:
        await self._ready()
        row = await self.db.fetchone("SELECT COUNT(*) AS n FROM review_items WHERE status=?", (status,))
        return int(row["n"]) if row else 0

    async def edit(self, item_id: str, **payload_changes: Any) -> ReviewItem:
        """Change the payload (for example the reply text) while the item is still pending."""
        item = await self.get(item_id)
        if item.status != PENDING:
            raise ReviewError(f"item {item_id} is {item.status}; only pending items can be edited")
        item.payload.update(payload_changes)
        await self.db.execute(
            "UPDATE review_items SET payload=? WHERE id=?", (json.dumps(item.payload, default=str), item_id)
        )
        return item

    async def _decide(self, item_id: str, status: str, by: str) -> ReviewItem:
        await self._ready()
        changed = await self.db.execute(
            "UPDATE review_items SET status=?, decided_at=?, decided_by=? WHERE id=? AND status=?",
            (status, time.time(), by, item_id, PENDING),
        )
        item = await self.get(item_id)
        if not changed:
            raise ReviewError(f"item {item_id} is {item.status}, not pending")
        self.audit.record(f"review_{status}", actor=by, target=item_id, kind=item.kind)
        await self._emit(f"review.{status}", item)
        return item

    async def approve(self, item_id: str, *, by: str = "user", execute: bool = True) -> ReviewItem:
        item = await self._decide(item_id, APPROVED, by)
        if execute:
            item = await self.execute(item_id)
        return item

    async def reject(self, item_id: str, *, by: str = "user") -> ReviewItem:
        return await self._decide(item_id, REJECTED, by)

    async def execute(self, item_id: str) -> ReviewItem:
        """Run the executor for an approved item exactly once."""
        item = await self.get(item_id)
        if item.status != APPROVED:
            raise ReviewError(f"item {item_id} is {item.status}; it must be approved before it runs")
        executor = self._executors.get(item.kind)
        if executor is None:
            raise ReviewError(f"no executor registered for review kind {item.kind!r}")
        claimed = await self.db.execute(
            "UPDATE review_items SET status='executing' WHERE id=? AND status=?", (item_id, APPROVED)
        )
        if not claimed:
            raise ReviewError(f"item {item_id} is already being executed")
        try:
            result = await executor(item.payload)
        except Exception as exc:
            await self.db.execute(
                "UPDATE review_items SET status=?, error=?, executed_at=? WHERE id=?",
                (FAILED, f"{type(exc).__name__}: {exc}", time.time(), item_id),
            )
            self.audit.record("review_failed", target=item_id, kind=item.kind, error=str(exc))
            item = await self.get(item_id)
            await self._emit("review.failed", item)
            return item
        await self.db.execute(
            "UPDATE review_items SET status=?, result=?, executed_at=? WHERE id=?",
            (EXECUTED, json.dumps(_jsonable(result), default=str), time.time(), item_id),
        )
        self.audit.record("review_executed", target=item_id, kind=item.kind)
        item = await self.get(item_id)
        await self._emit("review.executed", item)
        return item


def _jsonable(value: Any) -> Any:
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    return value
