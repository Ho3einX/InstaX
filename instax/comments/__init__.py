"""Comments on the user's OWN media: monitoring and review-gated replies.

InstaX never comments on other people's media and never posts a reply
without a human approving it in the review queue.
"""

from __future__ import annotations

from typing import Any

from instax.client.adapter import InstagramClient
from instax.exceptions import AuthError, InstaXError
from instax.models import CommentItem
from instax.review import ReviewItem, ReviewQueue
from instax.storage import KeyValueStore

REVIEW_KIND = "comment_reply"


class CommentService:
    def __init__(self, client: InstagramClient, kv: KeyValueStore, review: ReviewQueue) -> None:
        self.client = client
        self.kv = kv
        self.review = review
        review.register_executor(REVIEW_KIND, self._execute_reply)

    async def comments(self, media_id: str, amount: int = 50) -> list[CommentItem]:
        return await self.client.media_comments(media_id, amount)

    async def own_media_ids(self, media_amount: int) -> list[str]:
        uid = self.client.user_id
        if not uid:
            raise AuthError("Not logged in")
        return [m.id for m in await self.client.user_medias(uid, media_amount)]

    async def fetch_new(
        self, *, media_amount: int = 5, comments_per_media: int = 30, mark_seen: bool = True
    ) -> list[CommentItem]:
        """Comments on the user's latest media that were not returned before."""
        uid = self.client.user_id
        new: list[CommentItem] = []
        for media_id in await self.own_media_ids(media_amount):
            seen: list[str] = await self.kv.get(f"seen:{media_id}", [])
            seen_set = set(seen)
            for c in await self.client.media_comments(media_id, comments_per_media):
                if c.pk in seen_set or c.user.pk == uid:
                    continue
                new.append(c)
                seen.append(c.pk)
            if mark_seen:
                await self.kv.set(f"seen:{media_id}", seen[-2000:])
        return new

    async def request_reply(
        self, comment: CommentItem, text: str, *, source: str = "user", reason: str | None = None
    ) -> ReviewItem:
        """Queue a reply to a comment on the user's own media. It is posted only after approval."""
        if not comment.media_id:
            raise InstaXError("comment has no media_id")
        if not text.strip():
            raise InstaXError("reply text is empty")
        return await self.review.submit(
            REVIEW_KIND,
            {
                "media_id": comment.media_id,
                "comment_pk": comment.pk,
                "text": text,
                "comment_text": comment.text,
                "username": comment.user.username,
            },
            target=comment.media_id,
            source=source,
            reason=reason,
            dedupe_key=f"{REVIEW_KIND}:{comment.pk}",
        )

    async def _execute_reply(self, payload: dict[str, Any]) -> Any:
        uid = self.client.user_id
        if uid and not str(payload["media_id"]).endswith(f"_{uid}") and "_" in str(payload["media_id"]):
            raise InstaXError("refusing to reply on media that does not belong to this account")
        return await self.client.media_comment(
            payload["media_id"], payload["text"], replied_to_comment_id=payload["comment_pk"]
        )


__all__ = ["REVIEW_KIND", "CommentService"]
