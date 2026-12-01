"""Plain InstaX data models.

They decouple bot and plugin code from instagrapi's pydantic types (which change
between instagrapi releases). Each model has ``from_ig`` to convert an
instagrapi object and ``to_dict`` for JSON export.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


def _s(value: Any) -> str | None:
    return None if value is None else str(value)


def _dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    return None


def _jsonable(data: Any) -> Any:
    if isinstance(data, datetime):
        return data.isoformat()
    if isinstance(data, dict):
        return {k: _jsonable(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_jsonable(v) for v in data]
    return data


class _Base:
    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))  # type: ignore[call-overload]


@dataclass
class UserSummary(_Base):
    pk: str
    username: str | None = None
    full_name: str | None = None
    is_private: bool | None = None
    is_verified: bool | None = None
    profile_pic_url: str | None = None

    @classmethod
    def from_ig(cls, u: Any) -> UserSummary:
        return cls(
            pk=str(getattr(u, "pk", "")),
            username=getattr(u, "username", None),
            full_name=getattr(u, "full_name", None),
            is_private=getattr(u, "is_private", None),
            is_verified=getattr(u, "is_verified", None),
            profile_pic_url=_s(getattr(u, "profile_pic_url", None)),
        )


@dataclass
class Profile(_Base):
    pk: str
    username: str
    full_name: str = ""
    biography: str = ""
    external_url: str | None = None
    is_private: bool = False
    is_verified: bool = False
    is_business: bool = False
    profile_pic_url: str | None = None
    email: str | None = None
    phone_number: str | None = None
    follower_count: int | None = None
    following_count: int | None = None
    media_count: int | None = None

    @classmethod
    def from_ig(cls, u: Any) -> Profile:
        return cls(
            pk=str(u.pk),
            username=u.username,
            full_name=getattr(u, "full_name", "") or "",
            biography=getattr(u, "biography", "") or "",
            external_url=getattr(u, "external_url", None),
            is_private=bool(getattr(u, "is_private", False)),
            is_verified=bool(getattr(u, "is_verified", False)),
            is_business=bool(getattr(u, "is_business", False)),
            profile_pic_url=_s(getattr(u, "profile_pic_url_hd", None) or getattr(u, "profile_pic_url", None)),
            email=getattr(u, "email", None) or getattr(u, "public_email", None),
            phone_number=getattr(u, "phone_number", None) or getattr(u, "public_phone_number", None),
            follower_count=getattr(u, "follower_count", None),
            following_count=getattr(u, "following_count", None),
            media_count=getattr(u, "media_count", None),
        )


MEDIA_KINDS = {1: "photo", 2: "video", 8: "carousel"}


@dataclass
class MediaItem(_Base):
    pk: str
    id: str
    code: str
    media_type: int
    product_type: str = ""
    caption: str = ""
    taken_at: datetime | None = None
    like_count: int = 0
    comment_count: int = 0
    play_count: int | None = None
    view_count: int | None = None
    thumbnail_url: str | None = None
    location_name: str | None = None
    owner_pk: str | None = None
    owner_username: str | None = None

    @property
    def kind(self) -> str:
        if self.media_type == 2 and self.product_type == "clips":
            return "reel"
        return MEDIA_KINDS.get(self.media_type, "unknown")

    @property
    def url(self) -> str:
        return f"https://www.instagram.com/p/{self.code}/"

    @property
    def hashtags(self) -> list[str]:
        from instax.utils import extract_hashtags

        return extract_hashtags(self.caption)

    @classmethod
    def from_ig(cls, m: Any) -> MediaItem:
        loc = getattr(m, "location", None)
        user = getattr(m, "user", None)
        return cls(
            pk=str(m.pk),
            id=str(getattr(m, "id", m.pk)),
            code=str(getattr(m, "code", "")),
            media_type=int(getattr(m, "media_type", 0) or 0),
            product_type=getattr(m, "product_type", "") or "",
            caption=getattr(m, "caption_text", "") or "",
            taken_at=_dt(getattr(m, "taken_at", None)),
            like_count=int(getattr(m, "like_count", 0) or 0),
            comment_count=int(getattr(m, "comment_count", 0) or 0),
            play_count=getattr(m, "play_count", None),
            view_count=getattr(m, "view_count", None),
            thumbnail_url=_s(getattr(m, "thumbnail_url", None)),
            location_name=getattr(loc, "name", None) if loc else None,
            owner_pk=str(user.pk) if user is not None and getattr(user, "pk", None) else None,
            owner_username=getattr(user, "username", None) if user is not None else None,
        )


@dataclass
class CommentItem(_Base):
    pk: str
    text: str
    user: UserSummary
    created_at: datetime | None = None
    media_id: str | None = None
    replied_to_comment_id: str | None = None
    like_count: int = 0

    @classmethod
    def from_ig(cls, c: Any, media_id: str | None = None) -> CommentItem:
        return cls(
            pk=str(c.pk),
            text=getattr(c, "text", "") or "",
            user=UserSummary.from_ig(c.user),
            created_at=_dt(getattr(c, "created_at_utc", None)),
            media_id=media_id,
            replied_to_comment_id=_s(getattr(c, "replied_to_comment_id", None)),
            like_count=int(getattr(c, "like_count", 0) or 0),
        )


@dataclass
class DirectMessageItem(_Base):
    id: str
    thread_id: str | None
    user_id: str | None
    text: str | None
    timestamp: datetime | None
    item_type: str | None = None
    is_sent_by_viewer: bool = False

    @classmethod
    def from_ig(cls, m: Any, thread_id: str | None = None) -> DirectMessageItem:
        return cls(
            id=str(m.id),
            thread_id=_s(getattr(m, "thread_id", None)) or thread_id,
            user_id=_s(getattr(m, "user_id", None)),
            text=getattr(m, "text", None),
            timestamp=_dt(getattr(m, "timestamp", None)),
            item_type=getattr(m, "item_type", None),
            is_sent_by_viewer=bool(getattr(m, "is_sent_by_viewer", False)),
        )


@dataclass
class DirectThreadItem(_Base):
    id: str
    pk: str
    title: str = ""
    is_group: bool = False
    pending: bool = False
    users: list[UserSummary] = field(default_factory=list)
    messages: list[DirectMessageItem] = field(default_factory=list)
    last_activity_at: datetime | None = None

    @classmethod
    def from_ig(cls, t: Any) -> DirectThreadItem:
        tid = str(t.id)
        return cls(
            id=tid,
            pk=str(getattr(t, "pk", tid)),
            title=getattr(t, "thread_title", "") or "",
            is_group=bool(getattr(t, "is_group", False)),
            pending=bool(getattr(t, "pending", False)),
            users=[UserSummary.from_ig(u) for u in getattr(t, "users", []) or []],
            messages=[DirectMessageItem.from_ig(m, tid) for m in getattr(t, "messages", []) or []],
            last_activity_at=_dt(getattr(t, "last_activity_at", None)),
        )

    def user(self, pk: str | None) -> UserSummary | None:
        for u in self.users:
            if u.pk == pk:
                return u
        return None
