"""Testing helpers: an in-memory fake of instagrapi's ``Client``.

``FakeInstagrapi`` implements the subset of instagrapi methods InstaX uses, with
the same names and argument shapes, and returns real ``instagrapi.types``
objects. Use it to unit test bots and plugins without an Instagram account::

    from instax.testing import FakeInstagrapi
    bot = Bot(config=..., instagrapi_client=FakeInstagrapi())
"""

from __future__ import annotations

import itertools
import threading
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from instagrapi.types import (
    Account,
    Comment,
    DirectMessage,
    DirectThread,
    Location,
    Media,
    User,
    UserShort,
)

_PIC = "https://example.invalid/pic.jpg"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class FakeInstagrapi:
    """Thread-safe in-memory stand-in for ``instagrapi.Client``."""

    def __init__(self, username: str = "fake_account", user_id: str = "1000") -> None:
        self._ids = itertools.count(2000)
        self._lock = threading.Lock()
        self.username = username
        self.user_id: int | None = None
        self._own_id = user_id
        self.settings: dict[str, Any] = {}
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._failures: dict[str, list[BaseException]] = {}
        self.profile = {"full_name": "Fake Account", "biography": "", "external_url": None, "is_private": False}
        self.follower_ids: list[str] = []
        self.following_ids: list[str] = []
        self.users: dict[str, UserShort] = {}
        self.medias: list[Media] = []
        self.comments: dict[str, list[Comment]] = {}
        self.threads: dict[str, DirectThread] = {}
        self.delay = 0.0
        self.explore_medias: list[Media] = []

    # ------------------------------------------------------------------ test controls
    def fail_next(self, method: str, exc: BaseException, times: int = 1) -> None:
        self._failures.setdefault(method, []).extend([exc] * times)

    def _record(self, method: str, *args: Any, **kwargs: Any) -> None:
        with self._lock:
            self.calls.append((method, args, kwargs))
            queue = self._failures.get(method)
            exc = queue.pop(0) if queue else None
        if self.delay:
            import time

            time.sleep(self.delay)
        if exc is not None:
            raise exc

    def called(self, method: str) -> int:
        return sum(1 for c in self.calls if c[0] == method)

    def next_id(self) -> str:
        return str(next(self._ids))

    def add_user(self, username: str, pk: str | None = None) -> UserShort:
        pk = pk or self.next_id()
        user = UserShort(pk=pk, username=username, full_name=username.title(), profile_pic_url=_PIC)
        self.users[pk] = user
        return user

    def add_follower(self, username: str) -> UserShort:
        user = self.add_user(username)
        self.follower_ids.append(user.pk)
        return user

    def _me(self) -> UserShort:
        return UserShort(
            pk=self._own_id, username=self.username, full_name=self.profile["full_name"], profile_pic_url=_PIC
        )

    def add_media(
        self,
        caption: str = "",
        media_type: int = 1,
        like_count: int = 0,
        comment_count: int = 0,
        product_type: str = "",
        taken_at: datetime | None = None,
    ) -> Media:
        pk = self.next_id()
        media = Media(
            pk=pk,
            id=f"{pk}_{self._own_id}",
            code=f"C{pk}",
            taken_at=taken_at or _now(),
            media_type=media_type,
            product_type=product_type,
            user=self._me(),
            like_count=like_count,
            comment_count=comment_count,
            caption_text=caption,
            usertags=[],
            sponsor_tags=[],
        )
        self.medias.insert(0, media)
        return media

    def add_explore_media(
        self, owner: str, caption: str = "", like_count: int = 0, comment_count: int = 0, media_type: int = 1
    ) -> Media:
        """Add a post by another account to the fake Explore page."""
        user = next((u for u in self.users.values() if u.username == owner), None) or self.add_user(owner)
        pk = self.next_id()
        media = Media(
            pk=pk,
            id=f"{pk}_{user.pk}",
            code=f"E{pk}",
            taken_at=_now(),
            media_type=media_type,
            product_type="clips" if media_type == 2 else "",
            user=user,
            like_count=like_count,
            comment_count=comment_count,
            caption_text=caption,
            usertags=[],
            sponsor_tags=[],
        )
        self.explore_medias.append(media)
        return media

    def explore_page(self) -> dict[str, Any]:
        """Mimic the raw sectional ``discover/topical_explore/`` response."""
        self._record("explore_page")
        items = [{"media": _media_to_raw(m)} for m in self.explore_medias]
        return {
            "sectional_items": [
                {"layout_type": "media_grid", "layout_content": {"medias": items[i : i + 3]}}
                for i in range(0, len(items), 3)
            ],
            "status": "ok",
        }

    def explore_reels(self, amount: int = 10, last_media_pk: int = 0) -> list[Media]:
        self._record("explore_reels", amount)
        return [m for m in self.explore_medias if m.media_type == 2][: amount or None]

    def add_comment(self, media_id: str, username: str, text: str) -> Comment:
        user = next((u for u in self.users.values() if u.username == username), None) or self.add_user(username)
        comment = Comment(
            pk=self.next_id(), text=text, user=user, created_at_utc=_now(), content_type="comment", status="Active"
        )
        self.comments.setdefault(str(media_id), []).append(comment)
        return comment

    def add_incoming_dm(self, username: str, text: str, thread_id: str | None = None) -> DirectMessage:
        user = next((u for u in self.users.values() if u.username == username), None) or self.add_user(username)
        tid = (
            thread_id
            or next((t.id for t in self.threads.values() if any(u.pk == user.pk for u in t.users)), None)
            or self.next_id()
        )
        msg = DirectMessage(
            id=self.next_id(),
            user_id=user.pk,
            thread_id=int(tid),
            timestamp=_now(),
            item_type="text",
            text=text,
            is_sent_by_viewer=False,
        )
        thread = self.threads.get(tid)
        if thread is None:
            thread = DirectThread(
                pk=tid,
                id=tid,
                messages=[],
                users=[user],
                admin_user_ids=[],
                last_activity_at=_now(),
                muted=False,
                named=False,
                canonical=True,
                pending=False,
                archived=False,
                thread_type="private",
                thread_title=username,
                folder=0,
                vc_muted=False,
                is_group=False,
                mentions_muted=False,
                approval_required_for_new_members=False,
                input_mode=0,
            )
            self.threads[tid] = thread
        thread.messages.insert(0, msg)
        thread.last_activity_at = msg.timestamp
        return msg

    # ------------------------------------------------------------------ auth / settings
    def login(
        self,
        username: str | None = None,
        password: str | None = None,
        relogin: bool = False,
        verification_code: str = "",
    ) -> bool:
        self._record("login", username, relogin=relogin, verification_code=bool(verification_code))
        self.user_id = int(self._own_id)
        self.settings = {"authorization_data": {"ds_user_id": self._own_id}, "cookies": {"x": "y"}, "last_login": 1.0}
        return True

    def logout(self) -> bool:
        self._record("logout")
        self.user_id = None
        return True

    def get_settings(self) -> dict[str, Any]:
        return dict(self.settings)

    def set_settings(self, settings: dict[str, Any]) -> bool:
        self.settings = dict(settings)
        uid = settings.get("authorization_data", {}).get("ds_user_id")
        self.user_id = int(uid) if uid else None
        return True

    @staticmethod
    def totp_generate_code(seed: str) -> str:
        return "123456"

    # ------------------------------------------------------------------ account
    def account_info(self) -> Account:
        self._record("account_info")
        if self.user_id is None:
            from instagrapi.exceptions import LoginRequired

            raise LoginRequired("login_required")
        return Account(
            pk=self._own_id,
            username=self.username,
            profile_pic_url=_PIC,
            is_verified=False,
            is_business=False,
            **{k: v for k, v in self.profile.items()},
        )

    def user_info(self, user_id: str, use_cache: bool = True) -> User:
        self._record("user_info", user_id)
        if str(user_id) == self._own_id:
            return User(
                pk=self._own_id,
                username=self.username,
                full_name=self.profile["full_name"],
                is_private=self.profile["is_private"],
                profile_pic_url=_PIC,
                is_verified=False,
                media_count=len(self.medias),
                follower_count=len(self.follower_ids),
                following_count=len(self.following_ids),
                is_business=False,
                biography=self.profile["biography"],
            )
        u = self.users[str(user_id)]
        return User(
            pk=u.pk,
            username=u.username or "",
            full_name=u.full_name or "",
            is_private=False,
            profile_pic_url=_PIC,
            is_verified=False,
            media_count=0,
            follower_count=0,
            following_count=0,
            is_business=False,
        )

    def user_info_by_username(self, username: str, use_cache: bool = True) -> User:
        self._record("user_info_by_username", username)
        if username == self.username:
            return self.user_info(self._own_id)
        for u in self.users.values():
            if u.username == username:
                return self.user_info(u.pk)
        from instagrapi.exceptions import UserNotFound

        raise UserNotFound(f"user {username} not found")

    def user_id_from_username(self, username: str) -> str:
        return str(self.user_info_by_username(username).pk)

    def account_edit(self, **data: Any) -> Account:
        self._record("account_edit", **data)
        for key in ("full_name", "biography", "external_url"):
            if key in data:
                self.profile[key] = data[key]
        if "username" in data:
            self.username = data["username"]
        return self.account_info()

    def account_set_biography(self, biography: str) -> bool:
        self._record("account_set_biography", biography)
        self.profile["biography"] = biography
        return True

    def account_change_picture(self, path: Path) -> UserShort:
        self._record("account_change_picture", path)
        return self._me()

    def account_set_private(self) -> bool:
        self._record("account_set_private")
        self.profile["is_private"] = True
        return True

    def account_set_public(self) -> bool:
        self._record("account_set_public")
        self.profile["is_private"] = False
        return True

    def user_followers(self, user_id: str, use_cache: bool = True, amount: int = 0) -> dict[str, UserShort]:
        self._record("user_followers", user_id, amount=amount)
        ids = self.follower_ids[: amount or None]
        return {pk: self.users[pk] for pk in ids}

    def user_following(self, user_id: str, use_cache: bool = True, amount: int = 0) -> dict[str, UserShort]:
        self._record("user_following", user_id, amount=amount)
        ids = self.following_ids[: amount or None]
        return {pk: self.users[pk] for pk in ids}

    def user_medias(self, user_id: str, amount: int = 0, sleep: int = 0) -> list[Media]:
        self._record("user_medias", user_id, amount)
        return list(self.medias[: amount or None])

    def media_info(self, media_pk: str, use_cache: bool = True) -> Media:
        self._record("media_info", media_pk)
        for m in self.medias:
            if str(m.pk) == str(media_pk) or m.id == str(media_pk):
                return m
        from instagrapi.exceptions import MediaNotFound

        raise MediaNotFound(f"media {media_pk} not found")

    def insights_account(self) -> dict[str, Any]:
        self._record("insights_account")
        return {"followers_count": len(self.follower_ids), "account_insights_unit": {"impressions": 0}}

    def insights_media(self, media_pk: int) -> dict[str, Any]:
        self._record("insights_media", media_pk)
        m = self.media_info(str(media_pk))
        return {"like_count": m.like_count, "comment_count": m.comment_count, "impression_count": 0}

    def location_search_name(self, name: str) -> list[Location]:
        self._record("location_search_name", name)
        return [Location(pk=1, name=name, lat=0.0, lng=0.0)]

    # ------------------------------------------------------------------ uploads
    def _upload(
        self, method: str, caption: str, media_type: int, product_type: str = "", location: Location | None = None
    ) -> Media:
        media = self.add_media(caption=caption, media_type=media_type, product_type=product_type)
        if location is not None:
            media.location = location
        return media

    def photo_upload(
        self,
        path: Path,
        caption: str,
        upload_id: str = "",
        usertags: Any = (),
        location: Location | None = None,
        **kwargs: Any,
    ) -> Media:
        self._record("photo_upload", path, caption, location=location)
        return self._upload("photo_upload", caption, 1, location=location)

    def video_upload(
        self,
        path: Path,
        caption: str,
        thumbnail: Path | None = None,
        usertags: Any = (),
        location: Location | None = None,
        **kwargs: Any,
    ) -> Media:
        self._record("video_upload", path, caption, thumbnail=thumbnail, location=location)
        return self._upload("video_upload", caption, 2, location=location)

    def clip_upload(
        self,
        path: Path,
        caption: str,
        thumbnail: Path | None = None,
        usertags: Any = (),
        location: Location | None = None,
        **kwargs: Any,
    ) -> Media:
        self._record("clip_upload", path, caption, thumbnail=thumbnail, location=location)
        return self._upload("clip_upload", caption, 2, "clips", location=location)

    def album_upload(
        self, paths: list[Path], caption: str, usertags: Any = (), location: Location | None = None, **kwargs: Any
    ) -> Media:
        self._record("album_upload", paths, caption, location=location)
        return self._upload("album_upload", caption, 8, location=location)

    def media_edit(
        self, media_id: str, caption: str, title: str = "", usertags: Any = (), location: Any = None
    ) -> dict[str, Any]:
        self._record("media_edit", media_id, caption)
        for m in self.medias:
            if m.id == media_id or str(m.pk) == str(media_id):
                m.caption_text = caption
        return {"status": "ok"}

    def media_delete(self, media_id: str) -> bool:
        self._record("media_delete", media_id)
        before = len(self.medias)
        self.medias = [m for m in self.medias if m.id != media_id and str(m.pk) != str(media_id)]
        return len(self.medias) < before

    # ------------------------------------------------------------------ comments
    def media_comments(self, media_id: str, amount: int = 20) -> list[Comment]:
        self._record("media_comments", media_id, amount)
        key = str(media_id).split("_")[0]
        items = self.comments.get(str(media_id)) or self.comments.get(key) or []
        return list(items[: amount or None])

    def media_comment(self, media_id: str, text: str, replied_to_comment_id: int | None = None) -> Comment:
        self._record("media_comment", media_id, text, replied_to_comment_id=replied_to_comment_id)
        comment = Comment(
            pk=self.next_id(),
            text=text,
            user=self._me(),
            created_at_utc=_now(),
            content_type="comment",
            status="Active",
            replied_to_comment_id=str(replied_to_comment_id) if replied_to_comment_id else None,
        )
        self.comments.setdefault(str(media_id), []).append(comment)
        return comment

    # ------------------------------------------------------------------ direct
    def direct_threads(
        self,
        amount: int = 20,
        selected_filter: str | None = None,
        box: str | None = None,
        thread_message_limit: int | None = None,
    ) -> list[DirectThread]:
        self._record("direct_threads", amount, selected_filter=selected_filter)
        threads = sorted(self.threads.values(), key=lambda t: t.last_activity_at, reverse=True)
        return [t.model_copy(deep=True) for t in threads[:amount]]

    def direct_messages(self, thread_id: int, amount: int = 20) -> list[DirectMessage]:
        self._record("direct_messages", thread_id, amount)
        return list(self.threads[str(thread_id)].messages[:amount])

    def _append_own(self, thread_id: str, text: str) -> DirectMessage:
        msg = DirectMessage(
            id=self.next_id(),
            user_id=self._own_id,
            thread_id=int(thread_id),
            timestamp=_now(),
            item_type="text",
            text=text,
            is_sent_by_viewer=True,
        )
        if thread_id in self.threads:
            self.threads[thread_id].messages.insert(0, msg)
        return msg

    def direct_send(
        self,
        text: str,
        user_ids: Sequence[int] = (),
        thread_ids: Sequence[int] = (),
        **kwargs: Any,
    ) -> DirectMessage:
        self._record("direct_send", text, user_ids=list(user_ids), thread_ids=list(thread_ids))
        tid = str(thread_ids[0]) if thread_ids else self.next_id()
        return self._append_own(tid, text)

    def direct_answer(self, thread_id: int, text: str) -> DirectMessage:
        self._record("direct_answer", thread_id, text)
        return self._append_own(str(thread_id), text)

    def direct_send_seen(self, thread_id: int) -> bool:
        self._record("direct_send_seen", thread_id)
        return True


def use_fake_client(bot: Any, fake: FakeInstagrapi | None = None, *, min_delay: float = 0.0) -> FakeInstagrapi:
    """Swap a bot's Instagram connection for an in-memory :class:`FakeInstagrapi`.

    Call it before ``bot.start()``. Nothing is sent to Instagram afterwards: logins,
    uploads, comments and DMs all go to the fake, which records every call
    (``fake.called("photo_upload")``). Handy for trying an example or a bot script
    without an account, and for tests::

        from instax.testing import use_fake_client
        fake = use_fake_client(bot)
        fake.add_media("hello", like_count=5)
    """
    from instax.client.credentials import Credentials

    if bot.started:
        raise RuntimeError("use_fake_client() must be called before bot.start()")
    fake = fake or FakeInstagrapi()
    client = bot.client
    client._client = fake
    client._credentials = Credentials(fake.username, "fake-password")
    client._credentials_loader = None
    client.min_delay = min_delay
    if client.session is not None:
        client.session = None  # never read or write a real session file for a fake account
    return fake


__all__ = ["FakeInstagrapi", "use_fake_client"]


def _media_to_raw(m: Media) -> dict[str, Any]:
    """Shape a Media like the private API's media dict, so ``extract_media_v1`` accepts it."""
    return {
        "pk": int(m.pk),
        "id": m.id,
        "code": m.code,
        "taken_at": int(m.taken_at.timestamp()),
        "media_type": m.media_type,
        "product_type": m.product_type,
        "user": {"pk": str(m.user.pk), "username": m.user.username, "full_name": m.user.full_name or ""},
        "like_count": m.like_count,
        "comment_count": m.comment_count,
        "caption": {"text": m.caption_text} if m.caption_text else None,
        "usertags": {"in": []},
        "image_versions2": {"candidates": [{"url": "https://example.invalid/thumb.jpg", "width": 640, "height": 640}]},
    }
