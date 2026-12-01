"""Publishing with validation, duplicate prevention, progress events, history and retry.

Progress events are emitted at stage granularity (``validating``, ``uploading``,
``retrying``, ``verifying``, ``published``, ``failed``). instagrapi does not
expose byte-level upload callbacks, so InstaX does not pretend to have them.

Error recovery: an upload that fails with a network error or timeout may still
have been published. Before retrying, InstaX checks the account's most recent
media for a post created after the attempt started with the same caption, and
treats it as success instead of posting twice. Rate limits are never retried
in-process for longer than ``max_inline_wait``; the error is raised so the
scheduler can retry later.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import timezone
from pathlib import Path
from typing import Any

from instax import exceptions as ex
from instax.client.adapter import InstagramClient
from instax.logging import AuditLog, get_logger
from instax.media.captions import build_caption
from instax.media.drafts import DraftStore
from instax.media.validation import DEFAULT_LIMITS, MediaLimits, validate_media
from instax.models import MediaItem
from instax.storage import SQLiteDatabase
from instax.utils.retry import RetryPolicy

_SCHEMA = """
CREATE TABLE IF NOT EXISTS publish_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    profile TEXT NOT NULL,
    kind TEXT NOT NULL,
    paths TEXT NOT NULL,
    caption TEXT NOT NULL,
    status TEXT NOT NULL,
    media_pk TEXT,
    media_code TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    source TEXT,
    started_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_publish_key ON publish_history(key, status);
CREATE INDEX IF NOT EXISTS idx_publish_started ON publish_history(started_at);
"""

EmitFn = Callable[[str, dict[str, Any]], Any]


@dataclass
class PublishResult:
    kind: str
    media: MediaItem | None
    history_id: int
    key: str
    attempts: int
    duplicate: bool = False
    recovered: bool = False
    warnings: list[str] | None = None

    @property
    def media_pk(self) -> str | None:
        return self.media.pk if self.media else None

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["media"] = self.media.to_dict() if self.media else None
        return out


def _file_digest(path: str | Path) -> str:
    h = hashlib.sha256()
    p = Path(path)
    if not p.exists():
        return f"missing:{p}"
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def idempotency_key(kind: str, paths: list[str], caption: str) -> str:
    h = hashlib.sha256(kind.encode())
    for p in paths:
        h.update(_file_digest(p).encode())
    h.update(caption.encode())
    return h.hexdigest()[:32]


class Publisher:
    RETRYABLE: tuple[type[BaseException], ...] = (ex.NetworkError, ex.UploadError)

    def __init__(
        self,
        client: InstagramClient,
        db: SQLiteDatabase,
        *,
        emit: EmitFn | None = None,
        limits: MediaLimits = DEFAULT_LIMITS,
        retry: RetryPolicy | None = None,
        duplicate_window: float = 24 * 3600,
        max_inline_wait: float = 120.0,
        audit: AuditLog | None = None,
        drafts: DraftStore | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.client = client
        self.db = db
        self.emit = emit
        self.limits = limits
        self.retry = retry or RetryPolicy(max_attempts=3, base_delay=20.0, multiplier=3.0, max_delay=600.0)
        self.duplicate_window = duplicate_window
        self.max_inline_wait = max_inline_wait
        self.audit = audit or client.audit
        self.drafts = drafts or DraftStore(db)
        self._sleep = sleep
        self.log = get_logger("media.publisher")
        self._inflight: dict[str, asyncio.Lock] = {}

    async def _ready(self) -> None:
        await self.db.ensure_schema("publish_history", _SCHEMA)

    async def _progress(self, stage: str, **data: Any) -> None:
        if self.emit is None:
            return
        try:
            res = self.emit("publish.progress", {"stage": stage, **data})
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            self.log.exception("publish progress listener failed")

    # ------------------------------------------------------------------ public API
    async def publish_photo(self, path: str | Path, caption: str = "", **kw: Any) -> PublishResult:
        return await self.publish("photo", [str(path)], caption, **kw)

    async def publish_video(
        self, path: str | Path, caption: str = "", *, thumbnail: str | Path | None = None, **kw: Any
    ) -> PublishResult:
        return await self.publish("video", [str(path)], caption, thumbnail=thumbnail, **kw)

    async def publish_reel(
        self, path: str | Path, caption: str = "", *, thumbnail: str | Path | None = None, **kw: Any
    ) -> PublishResult:
        return await self.publish("reel", [str(path)], caption, thumbnail=thumbnail, **kw)

    async def publish_carousel(self, paths: list[str | Path], caption: str = "", **kw: Any) -> PublishResult:
        return await self.publish("carousel", [str(p) for p in paths], caption, **kw)

    async def publish_draft(self, draft_id: str, *, source: str = "draft") -> PublishResult:
        draft = await self.drafts.get(draft_id)
        if draft.status == "published":
            raise ex.InstaXError(f"draft {draft_id} is already published (media {draft.media_pk})")
        try:
            result = await self.publish(
                draft.kind,
                draft.paths,
                draft.caption,
                hashtags=draft.hashtags,
                location=draft.location,
                thumbnail=draft.thumbnail,
                source=source,
            )
        except ex.InstaXError:
            await self.drafts.update(draft_id, status="failed")
            raise
        await self.drafts.update(draft_id, status="published", media_pk=result.media_pk)
        return result

    async def publish(
        self,
        kind: str,
        paths: list[str],
        caption: str = "",
        *,
        hashtags: list[str] | None = None,
        location: Any = None,
        thumbnail: str | Path | None = None,
        validate: bool = True,
        allow_duplicate: bool = False,
        source: str = "api",
        key: str | None = None,
    ) -> PublishResult:
        await self._ready()
        final_caption = build_caption(caption, hashtags or [], limits=self.limits)
        key = key or idempotency_key(kind, paths, final_caption)
        lock = self._inflight.setdefault(key, asyncio.Lock())
        async with lock:
            return await self._publish_locked(
                kind, paths, final_caption, key, location, thumbnail, validate, allow_duplicate, source
            )

    async def _publish_locked(
        self,
        kind: str,
        paths: list[str],
        caption: str,
        key: str,
        location: Any,
        thumbnail: Any,
        validate: bool,
        allow_duplicate: bool,
        source: str,
    ) -> PublishResult:
        if not allow_duplicate:
            dup = await self.db.fetchone(
                "SELECT * FROM publish_history WHERE key=? AND status='published' AND started_at>=? "
                "ORDER BY id DESC LIMIT 1",
                (key, time.time() - self.duplicate_window),
            )
            if dup is not None:
                self.log.info("skipping duplicate publish of %s (history %s)", kind, dup["id"])
                await self._progress("duplicate", kind=kind, key=key, media_pk=dup["media_pk"])
                media = MediaItem(
                    pk=dup["media_pk"] or "",
                    id=dup["media_pk"] or "",
                    code=dup["media_code"] or "",
                    media_type=0,
                    caption=dup["caption"],
                )
                return PublishResult(kind, media, dup["id"], key, 0, duplicate=True)

        warnings: list[str] = []
        if validate:
            await self._progress("validating", kind=kind, paths=paths)
            reports = await asyncio.to_thread(
                validate_media, kind, paths if kind == "carousel" else paths[0], self.limits
            )
            problems = [f"{r.info.path}: {p}" for r in reports for p in r.problems]
            warnings = [f"{r.info.path}: {w}" for r in reports for w in r.warnings]
            if problems:
                await self._progress("failed", kind=kind, error="; ".join(problems))
                raise ex.MediaValidationError("Media failed validation: " + "; ".join(problems), problems=problems)

        started = time.time()
        history_id = await self.db.execute(
            "INSERT INTO publish_history(key, profile, kind, paths, caption, status, attempts, source, started_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (key, self.client.profile, kind, json.dumps(paths), caption, "uploading", 0, source, started),
        )
        loc = await self._resolve_location(location)
        attempt = 0
        while True:
            attempt += 1
            await self.db.execute("UPDATE publish_history SET attempts=? WHERE id=?", (attempt, history_id))
            await self._progress("uploading", kind=kind, attempt=attempt, history_id=history_id)
            try:
                media = await self._upload(kind, paths, caption, loc, thumbnail)
                recovered = False
                break
            except ex.RateLimitedError as err:
                if err.retry_after > self.max_inline_wait or attempt >= self.retry.max_attempts:
                    await self._fail(history_id, kind, err)
                    raise
                wait = err.retry_after
            except self.RETRYABLE as err:
                await self._progress("verifying", kind=kind, attempt=attempt)
                found = await self._find_recent_post(caption, started)
                if found is not None:
                    media, recovered = found, True
                    self.log.warning("upload raised %s but the post exists; not retrying", type(err).__name__)
                    break
                if attempt >= self.retry.max_attempts:
                    await self._fail(history_id, kind, err)
                    raise
                wait = self.retry.delay(attempt)
            except ex.InstaXError as err:
                await self._fail(history_id, kind, err)
                raise
            await self._progress("retrying", kind=kind, attempt=attempt, wait=wait)
            await self._sleep(wait)

        await self.db.execute(
            "UPDATE publish_history SET status='published', media_pk=?, media_code=?, finished_at=? WHERE id=?",
            (media.pk, media.code, time.time(), history_id),
        )
        self.audit.record(
            "publish",
            actor=self.client.profile,
            target=media.pk,
            kind=kind,
            paths=paths,
            source=source,
            dry_run=self.client.dry_run,
        )
        await self._progress("published", kind=kind, media_pk=media.pk, code=media.code, history_id=history_id)
        return PublishResult(kind, media, history_id, key, attempt, recovered=recovered, warnings=warnings or None)

    async def _fail(self, history_id: int, kind: str, err: BaseException) -> None:
        await self.db.execute(
            "UPDATE publish_history SET status='failed', error=?, finished_at=? WHERE id=?",
            (f"{type(err).__name__}: {err}", time.time(), history_id),
        )
        self.audit.record("publish_failed", actor=self.client.profile, target=kind, error=str(err))
        await self._progress("failed", kind=kind, error=str(err), error_type=type(err).__name__, history_id=history_id)

    async def _resolve_location(self, location: Any) -> Any:
        if location is None or location == "":
            return None
        if isinstance(location, str):
            results = await self.client.location_search_name(location)
            if not results:
                raise ex.NotFoundError(f"location {location!r} not found")
            return results[0]
        return location

    async def _upload(self, kind: str, paths: list[str], caption: str, location: Any, thumbnail: Any) -> MediaItem:
        if kind == "photo":
            return await self.client.photo_upload(paths[0], caption, location=location)
        if kind == "video":
            return await self.client.video_upload(paths[0], caption, thumbnail=thumbnail, location=location)
        if kind == "reel":
            return await self.client.clip_upload(paths[0], caption, thumbnail=thumbnail, location=location)
        if kind == "carousel":
            return await self.client.album_upload(list(paths), caption, location=location)
        raise ValueError(f"unknown media kind {kind!r}")

    async def _find_recent_post(self, caption: str, since: float) -> MediaItem | None:
        uid = self.client.user_id
        if not uid:
            return None
        try:
            recent = await self.client.user_medias(uid, 3)
        except ex.InstaXError:
            return None
        for m in recent:
            taken = m.taken_at.astimezone(timezone.utc).timestamp() if m.taken_at else 0
            if m.caption.strip() == caption.strip() and taken >= since - 120:
                return m
        return None

    # ------------------------------------------------------------------ history
    async def history(self, *, limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
        await self._ready()
        sql = "SELECT * FROM publish_history"
        params: list[Any] = []
        if status:
            sql += " WHERE status=?"
            params.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = await self.db.fetchall(sql, params)
        for r in rows:
            r["paths"] = json.loads(r["paths"])
        return rows
