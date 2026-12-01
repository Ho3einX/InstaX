"""The ``Instagram`` facade that bots, commands and plugins use (``bot.instagram``).

It bundles the account, content, comments, direct and review services for one
account profile on top of a single :class:`~instax.client.InstagramClient`.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from instax.account import AccountManager, AccountStats, ActivitySummary
from instax.client.adapter import InstagramClient
from instax.comments import CommentService
from instax.logging import AuditLog
from instax.media.drafts import DraftStore
from instax.media.publisher import Publisher, PublishResult
from instax.media.validation import DEFAULT_LIMITS, MediaLimits
from instax.messaging import DirectService
from instax.models import CommentItem, DirectMessageItem, DirectThreadItem, MediaItem, Profile, UserSummary
from instax.review import ReviewItem, ReviewQueue
from instax.storage import KeyValueStore, RecordStore, SQLiteDatabase

EmitFn = Callable[[str, dict[str, Any]], Any]


class Instagram:
    def __init__(
        self,
        client: InstagramClient,
        db: SQLiteDatabase,
        *,
        review: ReviewQueue | None = None,
        audit: AuditLog | None = None,
        emit: EmitFn | None = None,
        limits: MediaLimits = DEFAULT_LIMITS,
    ) -> None:
        self.client = client
        self.db = db
        self.audit = audit or client.audit
        self.records = RecordStore(db)
        self.review = review or ReviewQueue(db, audit=self.audit, emit=emit)
        self.account = AccountManager(client, self.records)
        self.drafts = DraftStore(db)
        self.publisher = Publisher(client, db, emit=emit, limits=limits, audit=self.audit, drafts=self.drafts)
        self.comments = CommentService(client, KeyValueStore(db, f"comments:{client.profile}"), self.review)
        self.direct = DirectService(client, self.review)

    # ------------------------------------------------------------------ session
    @property
    def profile_name(self) -> str:
        return self.client.profile

    @property
    def user_id(self) -> str | None:
        return self.client.user_id

    @property
    def dry_run(self) -> bool:
        return self.client.dry_run

    async def login(self) -> bool:
        return await self.client.login()

    async def logout(self, *, forget_session: bool = False) -> None:
        await self.client.logout(forget_session=forget_session)

    # ------------------------------------------------------------------ account
    async def account_info(self) -> Profile:
        return await self.account.profile()

    async def user_info(self, user_id: str) -> Profile:
        return await self.client.user_info(user_id)

    async def user_info_by_username(self, username: str) -> Profile:
        return await self.client.user_info_by_username(username)

    async def stats(self) -> AccountStats:
        return await self.account.stats()

    async def followers(self, amount: int = 50) -> list[UserSummary]:
        return await self.account.followers(amount)

    async def following(self, amount: int = 50) -> list[UserSummary]:
        return await self.account.following(amount)

    async def recent_media(self, amount: int = 12) -> list[MediaItem]:
        return await self.account.recent_media(amount)

    async def get_recent_media(self, amount: int = 12) -> list[MediaItem]:
        """Your most recent posts (``MediaItem`` with ``.id``, ``.like_count``, ``.comment_count`` ...)."""
        return await self.account.recent_media(amount)

    async def edit_profile(self, **fields: Any) -> Profile:
        return await self.account.edit_profile(**fields)

    async def set_biography(self, text: str) -> bool:
        return await self.account.set_biography(text)

    async def change_profile_picture(self, path: str | Path) -> UserSummary:
        return await self.account.change_picture(path)

    async def activity_summary(self, days: int = 7) -> ActivitySummary:
        return await self.account.activity_summary(days)

    async def insights(self) -> dict[str, Any]:
        """Account insights (business/creator accounts only)."""
        return await self.client.insights_account()

    # ------------------------------------------------------------------ content
    async def publish_photo(self, path: str | Path, caption: str = "", **kw: Any) -> PublishResult:
        return await self.publisher.publish_photo(path, caption, **kw)

    async def publish_video(self, path: str | Path, caption: str = "", **kw: Any) -> PublishResult:
        return await self.publisher.publish_video(path, caption, **kw)

    async def publish_reel(self, path: str | Path, caption: str = "", **kw: Any) -> PublishResult:
        return await self.publisher.publish_reel(path, caption, **kw)

    async def publish_carousel(self, paths: list[str | Path], caption: str = "", **kw: Any) -> PublishResult:
        return await self.publisher.publish_carousel(paths, caption, **kw)

    async def publish_draft(self, draft_id: str) -> PublishResult:
        return await self.publisher.publish_draft(draft_id)

    async def publish_history(self, limit: int = 50) -> list[dict[str, Any]]:
        return await self.publisher.history(limit=limit)

    async def edit_caption(self, media_id: str, caption: str) -> dict[str, Any]:
        return await self.client.media_edit(media_id, caption)

    # ------------------------------------------------------------------ explore (read-only)
    async def explore(self, amount: int = 20, *, source: str = "feed") -> list[MediaItem]:
        """Read what Instagram shows this account on Explore.

        ``source="feed"`` reads the Explore grid, ``"reels"`` the Explore reels tab.
        Read-only: nothing here likes, follows or comments.
        """
        if source == "reels":
            return await self.client.explore_reels(amount)
        if source != "feed":
            raise ValueError("source must be 'feed' or 'reels'")
        return await self.client.explore_page_medias(amount)

    # ------------------------------------------------------------------ comments
    async def media_comments(self, media_id: str, amount: int = 50) -> list[CommentItem]:
        return await self.comments.comments(media_id, amount)

    async def new_comments(self, media_amount: int = 5) -> list[CommentItem]:
        return await self.comments.fetch_new(media_amount=media_amount)

    async def request_comment_reply(self, comment: CommentItem, text: str, **kw: Any) -> ReviewItem:
        return await self.comments.request_reply(comment, text, **kw)

    # ------------------------------------------------------------------ direct
    async def direct_threads(self, amount: int = 20) -> list[DirectThreadItem]:
        return await self.direct.threads(amount)

    async def send_message(self, thread_id: str, text: str) -> DirectMessageItem:
        return await self.direct.reply(thread_id, text)

    async def request_dm_reply(self, thread_id: str, text: str, **kw: Any) -> ReviewItem:
        """Queue a DM reply for human approval."""
        return await self.direct.request_reply(thread_id, text, **kw)

    async def send_to_user(self, username: str, text: str) -> DirectMessageItem:
        return await self.direct.send_to_user(username, text)


__all__ = ["Instagram"]
