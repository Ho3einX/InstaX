"""Account module: profile, stats, followers, media, activity summaries and snapshots."""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from instax.client.adapter import InstagramClient
from instax.exceptions import AuthError, InstaXError
from instax.models import MediaItem, Profile, UserSummary
from instax.storage import RecordStore

EDITABLE_FIELDS = ("full_name", "biography", "external_url", "username", "email", "phone_number")


@dataclass
class AccountStats:
    user_id: str
    username: str
    followers: int
    following: int
    media_count: int
    captured_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ActivitySummary:
    days: int
    posts: int
    likes: int
    comments: int
    avg_likes: float
    avg_comments: float
    engagement_rate: float | None
    follower_change: int | None
    top_post: dict[str, Any] | None
    posts_by_weekday: dict[str, int]
    posts_by_kind: dict[str, int]
    top_hashtags: list[tuple[str, int]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AccountManager:
    """High-level account operations for the logged-in user."""

    def __init__(self, client: InstagramClient, records: RecordStore | None = None) -> None:
        self.client = client
        self.records = records

    def _uid(self) -> str:
        uid = self.client.user_id
        if not uid:
            raise AuthError("Not logged in: call bot.instagram.login() first")
        return uid

    async def profile(self) -> Profile:
        return await self.client.account_info()

    async def stats(self) -> AccountStats:
        info = await self.client.user_info(self._uid())
        return AccountStats(
            user_id=info.pk,
            username=info.username,
            followers=info.follower_count or 0,
            following=info.following_count or 0,
            media_count=info.media_count or 0,
        )

    async def snapshot(self) -> AccountStats:
        """Fetch stats and store them so growth can be computed later."""
        stats = await self.stats()
        if self.records is not None:
            await self.records.add(
                f"account_stats:{self.client.profile}", stats.to_dict(), created_at=stats.captured_at
            )
        return stats

    async def snapshots(self, *, since: float | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        if self.records is None:
            return []
        return await self.records.list(
            f"account_stats:{self.client.profile}", since=since, limit=limit, newest_first=False
        )

    async def edit_profile(self, **fields: Any) -> Profile:
        """Edit profile fields supported by instagrapi ``account_edit``."""
        unknown = set(fields) - set(EDITABLE_FIELDS)
        if unknown:
            raise InstaXError(f"cannot edit {sorted(unknown)}; editable fields: {EDITABLE_FIELDS}")
        clean = {k: v for k, v in fields.items() if v is not None}
        if not clean:
            raise InstaXError("nothing to edit")
        return await self.client.account_edit(**clean)

    async def set_biography(self, text: str) -> bool:
        if len(text) > 150:
            raise InstaXError(f"biography has {len(text)} characters; Instagram allows 150")
        return await self.client.account_set_biography(text)

    async def change_picture(self, path: str | Path) -> UserSummary:
        from instax.media.validation import validate_photo

        report = validate_photo(path)
        problems = [p for p in report.problems if "aspect" not in p]
        if problems:
            raise InstaXError(f"profile picture invalid: {'; '.join(problems)}")
        return await self.client.account_change_picture(path)

    async def set_private(self, private: bool = True) -> bool:
        return await self.client.account_set_private(private)

    async def followers(self, amount: int = 50) -> list[UserSummary]:
        return await self.client.user_followers(self._uid(), amount=amount)

    async def following(self, amount: int = 50) -> list[UserSummary]:
        return await self.client.user_following(self._uid(), amount=amount)

    async def recent_media(self, amount: int = 12) -> list[MediaItem]:
        return await self.client.user_medias(self._uid(), amount)

    async def activity_summary(self, days: int = 7, *, media_amount: int = 30) -> ActivitySummary:
        """Summarize posting activity and engagement over the last ``days`` days."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        medias = [m for m in await self.recent_media(media_amount) if m.taken_at and m.taken_at >= cutoff]
        stats = await self.stats()
        likes = sum(m.like_count for m in medias)
        comments = sum(m.comment_count for m in medias)
        n = len(medias)
        engagement = None
        if n and stats.followers:
            engagement = round((likes + comments) / n / stats.followers * 100, 3)
        top = max(medias, key=lambda m: m.like_count + m.comment_count, default=None)
        weekdays = Counter(m.taken_at.strftime("%A") for m in medias if m.taken_at)
        kinds = Counter(m.kind for m in medias)
        tags = Counter(t for m in medias for t in m.hashtags)
        follower_change = None
        history = await self.snapshots(since=cutoff.timestamp())
        if history:
            follower_change = stats.followers - int(history[0]["followers"])
        return ActivitySummary(
            days=days,
            posts=n,
            likes=likes,
            comments=comments,
            avg_likes=round(likes / n, 2) if n else 0.0,
            avg_comments=round(comments / n, 2) if n else 0.0,
            engagement_rate=engagement,
            follower_change=follower_change,
            top_post={"pk": top.pk, "url": top.url, "likes": top.like_count, "comments": top.comment_count}
            if top
            else None,
            posts_by_weekday=dict(weekdays),
            posts_by_kind=dict(kinds),
            top_hashtags=tags.most_common(10),
        )


__all__ = ["EDITABLE_FIELDS", "AccountManager", "AccountStats", "ActivitySummary"]
