"""Persistent drafts: media prepared for publishing later."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from instax.exceptions import InstaXError
from instax.storage import SQLiteDatabase
from instax.utils import new_id

_SCHEMA = """
CREATE TABLE IF NOT EXISTS drafts (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    paths TEXT NOT NULL,
    caption TEXT NOT NULL DEFAULT '',
    hashtags TEXT NOT NULL DEFAULT '[]',
    location TEXT,
    thumbnail TEXT,
    category TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    notes TEXT NOT NULL DEFAULT '',
    media_pk TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_drafts_status ON drafts(status, created_at);
"""

KINDS = ("photo", "video", "reel", "carousel")
STATUSES = ("draft", "ready", "published", "failed", "archived")


@dataclass
class Draft:
    id: str
    kind: str
    paths: list[str]
    caption: str = ""
    hashtags: list[str] = field(default_factory=list)
    location: str | None = None
    thumbnail: str | None = None
    category: str | None = None
    status: str = "draft"
    notes: str = ""
    media_pk: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> Draft:
        row = dict(row)
        row["paths"] = json.loads(row["paths"])
        row["hashtags"] = json.loads(row["hashtags"])
        return cls(**row)


class DraftStore:
    def __init__(self, db: SQLiteDatabase) -> None:
        self.db = db

    async def _ready(self) -> None:
        await self.db.ensure_schema("drafts", _SCHEMA)

    async def create(
        self,
        kind: str,
        paths: list[str] | str,
        caption: str = "",
        *,
        hashtags: list[str] | None = None,
        location: str | None = None,
        thumbnail: str | None = None,
        category: str | None = None,
        notes: str = "",
        status: str = "draft",
    ) -> Draft:
        if kind not in KINDS:
            raise InstaXError(f"unknown draft kind {kind!r}; use one of {KINDS}")
        if status not in STATUSES:
            raise InstaXError(f"unknown draft status {status!r}")
        await self._ready()
        now = time.time()
        draft = Draft(
            id=new_id("d_"),
            kind=kind,
            paths=[paths] if isinstance(paths, str) else [str(p) for p in paths],
            caption=caption,
            hashtags=list(hashtags or []),
            location=location,
            thumbnail=thumbnail,
            category=category,
            notes=notes,
            status=status,
            created_at=now,
            updated_at=now,
        )
        await self.db.execute(
            "INSERT INTO drafts(id, kind, paths, caption, hashtags, location, thumbnail, category, status, notes,"
            " media_pk, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                draft.id,
                draft.kind,
                json.dumps(draft.paths),
                draft.caption,
                json.dumps(draft.hashtags),
                draft.location,
                draft.thumbnail,
                draft.category,
                draft.status,
                draft.notes,
                None,
                now,
                now,
            ),
        )
        return draft

    async def get(self, draft_id: str) -> Draft:
        await self._ready()
        row = await self.db.fetchone("SELECT * FROM drafts WHERE id=?", (draft_id,))
        if row is None:
            raise InstaXError(f"draft {draft_id!r} not found")
        return Draft.from_row(row)

    async def update(self, draft_id: str, **changes: Any) -> Draft:
        allowed = {"caption", "hashtags", "location", "thumbnail", "category", "status", "notes", "paths", "media_pk"}
        bad = set(changes) - allowed
        if bad:
            raise InstaXError(f"cannot update draft fields: {sorted(bad)}")
        if "status" in changes and changes["status"] not in STATUSES:
            raise InstaXError(f"unknown draft status {changes['status']!r}")
        draft = await self.get(draft_id)
        for k, v in changes.items():
            setattr(draft, k, v)
        draft.updated_at = time.time()
        await self.db.execute(
            "UPDATE drafts SET paths=?, caption=?, hashtags=?, location=?, thumbnail=?, category=?, status=?,"
            " notes=?, media_pk=?, updated_at=? WHERE id=?",
            (
                json.dumps(draft.paths),
                draft.caption,
                json.dumps(draft.hashtags),
                draft.location,
                draft.thumbnail,
                draft.category,
                draft.status,
                draft.notes,
                draft.media_pk,
                draft.updated_at,
                draft.id,
            ),
        )
        return draft

    async def delete(self, draft_id: str) -> bool:
        await self._ready()
        return bool(await self.db.execute("DELETE FROM drafts WHERE id=?", (draft_id,)))

    async def list(self, *, status: str | None = None, category: str | None = None, limit: int = 100) -> list[Draft]:
        await self._ready()
        sql = "SELECT * FROM drafts WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status=?"
            params.append(status)
        if category:
            sql += " AND category=?"
            params.append(category)
        sql += " ORDER BY created_at ASC LIMIT ?"
        params.append(limit)
        return [Draft.from_row(r) for r in await self.db.fetchall(sql, params)]

    async def categories(self) -> dict[str, int]:
        await self._ready()
        rows = await self.db.fetchall(
            "SELECT COALESCE(category, '') AS c, COUNT(*) AS n FROM drafts GROUP BY c ORDER BY c"
        )
        return {r["c"]: r["n"] for r in rows}
