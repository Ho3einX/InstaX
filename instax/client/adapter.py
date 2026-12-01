"""Async adapter around a synchronous instagrapi ``Client``.

Rules this adapter enforces for one account:

* exactly one instagrapi ``Client`` per account (connection and cookie reuse);
* calls are serialized by an ``asyncio.Lock`` and spaced by ``min_delay``
  seconds (plus a little jitter), so there are never parallel requests;
* blocking work runs in a bounded ``ThreadPoolExecutor`` and never on the loop;
* every call has a timeout; a timed-out call keeps the account locked until the
  worker thread really finishes, so the non thread-safe client is never shared;
* ``PleaseWaitFewMinutes`` / throttling / ``feedback_required`` put the account
  into a cooldown. During a cooldown no request is sent at all and callers get
  :class:`~instax.exceptions.RateLimitedError` with ``retry_after``;
* only read calls are retried automatically, and only on network errors.
  Writes (uploads, comments, DMs) are never blindly retried by the adapter.

Nothing here bypasses Instagram's security checks or rate limits.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import random
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from instax import exceptions as ex
from instax.client.credentials import Credentials
from instax.client.errors import map_exception
from instax.client.session import SessionStore
from instax.logging import AuditLog, get_logger
from instax.models import (
    CommentItem,
    DirectMessageItem,
    DirectThreadItem,
    MediaItem,
    Profile,
    UserSummary,
)
from instax.utils import new_id

READ_METHODS = frozenset(
    {
        "account_info",
        "user_info",
        "user_info_by_username",
        "user_id_from_username",
        "user_followers",
        "user_following",
        "user_medias",
        "media_info",
        "media_comments",
        "explore_page",
        "explore_reels",
        "direct_threads",
        "direct_thread",
        "direct_messages",
        "direct_pending_inbox",
        "insights_account",
        "insights_media",
        "location_search",
        "location_search_name",
    }
)
WRITE_METHODS = frozenset(
    {
        "account_edit",
        "account_set_biography",
        "account_change_picture",
        "account_set_private",
        "account_set_public",
        "photo_upload",
        "video_upload",
        "clip_upload",
        "album_upload",
        "media_edit",
        "media_delete",
        "media_comment",
        "direct_send",
        "direct_answer",
        "direct_send_seen",
    }
)

EventCallback = Callable[[str, dict[str, Any]], Any]


def _iter_explore_media(node: Any) -> Any:
    if isinstance(node, dict):
        media = node.get("media")
        if isinstance(media, dict) and media.get("pk") and media.get("code"):
            yield media
        for key, value in node.items():
            if key != "media":
                yield from _iter_explore_media(value)
    elif isinstance(node, list):
        for value in node:
            yield from _iter_explore_media(value)


def medias_from_explore_response(raw: Any, amount: int = 20) -> list[MediaItem]:
    """Extract unique ``MediaItem``s from a raw ``discover/topical_explore`` response."""
    from instagrapi.extractors import extract_media_v1

    out: list[MediaItem] = []
    seen: set[str] = set()
    for data in _iter_explore_media(raw):
        pk = str(data.get("pk"))
        if pk in seen:
            continue
        seen.add(pk)
        try:
            item = MediaItem.from_ig(extract_media_v1(data))
        except Exception as exc:  # one malformed entry must not hide the rest
            logging.getLogger("instax.client").debug("skipping explore entry %s: %s", pk, exc)
            continue
        out.append(item)
        if amount and len(out) >= amount:
            break
    return out


def default_client_factory(proxy: str | None = None, **kwargs: Any) -> Any:
    """Create a real instagrapi Client (imported lazily, it is a heavy import)."""
    from instagrapi import Client

    client = Client(proxy=proxy) if proxy else Client()
    locale = kwargs.get("locale")
    if locale:
        client.set_locale(locale)
    tz_offset = kwargs.get("timezone_offset")
    if tz_offset is not None:
        client.set_timezone_offset(tz_offset)
    return client


class InstagramClient:
    """Async, rate-aware wrapper for one Instagram account."""

    def __init__(
        self,
        *,
        profile: str = "default",
        session_file: str | Path | None = None,
        credentials: Credentials | None = None,
        credentials_loader: Callable[[], Credentials | None] | None = None,
        client: Any = None,
        client_factory: Callable[[], Any] | None = None,
        executor: ThreadPoolExecutor | None = None,
        max_workers: int = 2,
        min_delay: float = 2.0,
        request_timeout: float = 60.0,
        max_retries: int = 2,
        rate_limit_cooldown: float = 300.0,
        action_block_cooldown: float = 3600.0,
        auto_relogin: bool = True,
        dry_run: bool = False,
        audit: AuditLog | None = None,
        on_event: EventCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.profile = profile
        self.session = SessionStore(session_file) if session_file else None
        self._credentials = credentials
        self._credentials_loader = credentials_loader
        self._client = client
        self._client_factory = client_factory or default_client_factory
        self._own_executor = executor is None
        self._executor = executor
        self._max_workers = max_workers
        self.min_delay = min_delay
        self.request_timeout = request_timeout
        self.max_retries = max_retries
        self.rate_limit_cooldown = rate_limit_cooldown
        self.action_block_cooldown = action_block_cooldown
        self.auto_relogin = auto_relogin
        self.dry_run = dry_run
        self.audit = audit or AuditLog(None)
        self.on_event = on_event
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._last_call = 0.0
        self._cooldown_until = 0.0
        self._consecutive_limits = 0
        self._logged_in = False
        self._pending: asyncio.Future[Any] | None = None
        self.log = get_logger(f"client.{profile}")
        self.stats: dict[str, int] = {"calls": 0, "errors": 0, "rate_limited": 0, "retries": 0}

    # ------------------------------------------------------------------ plumbing
    @property
    def raw(self) -> Any:
        """The underlying instagrapi Client (created lazily)."""
        if self._client is None:
            self._client = self._client_factory()
        return self._client

    @property
    def logged_in(self) -> bool:
        return self._logged_in

    @property
    def user_id(self) -> str | None:
        uid = getattr(self._client, "user_id", None) if self._client is not None else None
        return str(uid) if uid else None

    @property
    def cooldown_remaining(self) -> float:
        return max(0.0, self._cooldown_until - self._clock())

    def _get_executor(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_workers, thread_name_prefix=f"instax-ig-{self.profile}"
            )
        return self._executor

    def _emit(self, name: str, **payload: Any) -> None:
        if self.on_event is None:
            return
        try:
            res = self.on_event(name, {"profile": self.profile, **payload})
            if asyncio.iscoroutine(res):
                task = asyncio.ensure_future(res)
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        except Exception:  # an event listener must never break a request
            self.log.exception("event callback failed for %s", name)

    def _credentials_or_none(self) -> Credentials | None:
        if self._credentials is None and self._credentials_loader is not None:
            self._credentials = self._credentials_loader()
        return self._credentials

    async def _run_in_thread(self, func: Callable[[], Any]) -> Any:
        """Run ``func`` on the executor. The caller holds the account lock."""
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(self._get_executor(), func)
        try:
            return await asyncio.wait_for(asyncio.shield(fut), self.request_timeout)
        except asyncio.TimeoutError:
            # The worker thread is still using the (non thread-safe) client.
            # Remember it so the next call waits for it before sending anything.
            self._pending = fut
            raise ex.RequestTimeoutError(f"Instagram call did not finish within {self.request_timeout:.0f}s") from None

    async def _wait_pending(self) -> None:
        pending = self._pending
        if pending is None:
            return
        if not pending.done():
            done, _ = await asyncio.wait({pending}, timeout=self.request_timeout * 4)
            if not done:
                raise ex.RequestTimeoutError(
                    "A previous Instagram call for this account is still running; not sending another one"
                )
        if not pending.cancelled():
            pending.exception()  # mark retrieved
        self._pending = None

    async def _throttle(self) -> None:
        await self._wait_pending()
        remaining = self.cooldown_remaining
        if remaining > 0:
            self.stats["rate_limited"] += 1
            raise ex.RateLimitedError(
                f"Account {self.profile!r} is cooling down after an Instagram rate limit; "
                f"{remaining:.0f}s remaining. No request was sent.",
                retry_after=remaining,
            )
        wait = self._last_call + self.min_delay - self._clock()
        if wait > 0:
            wait += wait * 0.2 * random.random()
            await self._sleep(wait)

    def _register_limit(self, err: ex.RateLimitedError) -> None:
        self._consecutive_limits += 1
        base = err.retry_after
        factor = 2 ** min(self._consecutive_limits - 1, 3)
        err.retry_after = min(base * factor, 6 * 3600.0)
        self._cooldown_until = self._clock() + err.retry_after
        self.log.warning("rate limited, cooling down for %.0fs", err.retry_after, extra={"profile": self.profile})
        self._emit("rate_limited", retry_after=err.retry_after, error=str(err))

    async def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """Call ``instagrapi.Client.<method>(*args, **kwargs)`` safely and asynchronously."""
        target = getattr(self.raw, method, None)
        if target is None or not callable(target):
            raise ex.UnsupportedOperationError(f"instagrapi Client has no method {method!r}")
        is_read = method in READ_METHODS
        attempts = 0
        relogged = False
        while True:
            attempts += 1
            async with self._lock:
                await self._throttle()
                self.stats["calls"] += 1
                try:
                    result = await self._run_in_thread(functools.partial(target, *args, **kwargs))
                except ex.RequestTimeoutError as err:
                    error: ex.InstaXError = err
                except Exception as raw_exc:
                    error = map_exception(
                        raw_exc,
                        rate_limit_cooldown=self.rate_limit_cooldown,
                        action_block_cooldown=self.action_block_cooldown,
                    )
                else:
                    self._consecutive_limits = 0
                    return result
                finally:
                    self._last_call = self._clock()
            self.stats["errors"] += 1
            if isinstance(error, ex.RateLimitedError):
                self._register_limit(error)
                raise error
            if (
                isinstance(error, ex.LoginRequiredError)
                and self.auto_relogin
                and not relogged
                and self._credentials_or_none() is not None
            ):
                relogged = True
                self.log.warning("session expired during %s, logging in again", method)
                await self.login(force=True)
                continue
            if isinstance(error, ex.NetworkError) and is_read and attempts <= self.max_retries:
                self.stats["retries"] += 1
                delay = min(60.0, 2.0 * 2 ** (attempts - 1)) * (1 + 0.2 * random.random())
                self.log.info("network error on %s, retry %d in %.1fs: %s", method, attempts, delay, error)
                await self._sleep(delay)
                continue
            self._emit("request_error", method=method, error=str(error), kind=type(error).__name__)
            raise error

    # ------------------------------------------------------------------ auth
    async def login(self, *, force: bool = False) -> bool:
        """Restore the saved session and validate it, logging in with credentials if needed."""
        client = self.raw
        creds = self._credentials_or_none()
        loaded = False
        if self.session is not None and not force:
            loaded = await asyncio.get_running_loop().run_in_executor(
                self._get_executor(), self.session.load_into, client
            )
        if creds is None:
            if not loaded:
                raise ex.CredentialsError(
                    f"No saved session for profile {self.profile!r} and no credentials in the environment"
                )
            await self.call("account_info")  # validates the restored session
        else:
            code = creds.totp_code or ""
            if not code and creds.totp_seed:
                code = await self._run_locked(functools.partial(client.totp_generate_code, creds.totp_seed))
            kwargs: dict[str, Any] = {"relogin": force}
            if code:
                kwargs["verification_code"] = code
            await self._run_locked(functools.partial(client.login, creds.username, creds.password, **kwargs))
        self._logged_in = True
        await self.save_session()
        self.audit.record("login", actor=self.profile, target=creds.username if creds else self.user_id)
        self._emit("login", user_id=self.user_id)
        return True

    async def _run_locked(self, func: Callable[[], Any]) -> Any:
        async with self._lock:
            await self._throttle()
            try:
                return await self._run_in_thread(func)
            except ex.InstaXError:
                raise
            except Exception as raw_exc:
                err = map_exception(raw_exc, rate_limit_cooldown=self.rate_limit_cooldown)
                if isinstance(err, ex.RateLimitedError):
                    self._register_limit(err)
                raise err from raw_exc
            finally:
                self._last_call = self._clock()

    async def save_session(self) -> None:
        if self.session is None or self._client is None:
            return
        session, client = self.session, self._client
        await asyncio.get_running_loop().run_in_executor(self._get_executor(), session.save_from, client)

    async def logout(self, *, forget_session: bool = False) -> None:
        if self._client is not None and self._logged_in and not self.dry_run:
            try:
                await self.call("logout")
            except ex.InstaXError as err:
                self.log.warning("logout failed: %s", err)
        self._logged_in = False
        if forget_session and self.session is not None:
            self.session.delete()
        self.audit.record("logout", actor=self.profile)

    async def close(self) -> None:
        """Persist the session and release the executor (does not log out)."""
        if self._logged_in:
            try:
                await self.save_session()
            except Exception:
                self.log.exception("could not save session on close")
        if self._own_executor and self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

    # ------------------------------------------------------------------ dry run
    def _dry(self, method: str, **details: Any) -> None:
        self.audit.record("dry_run", actor=self.profile, target=method, **details)
        self.log.info("dry-run: %s not sent", method, extra={"details": details})

    def _fake_media(self, media_type: int, caption: str, product_type: str = "") -> MediaItem:
        pk = new_id("dry")
        return MediaItem(pk=pk, id=pk, code=pk, media_type=media_type, product_type=product_type, caption=caption)

    # ------------------------------------------------------------------ account
    async def account_info(self) -> Profile:
        return Profile.from_ig(await self.call("account_info"))

    async def user_info(self, user_id: str | int) -> Profile:
        return Profile.from_ig(await self.call("user_info", str(user_id)))

    async def user_info_by_username(self, username: str) -> Profile:
        return Profile.from_ig(await self.call("user_info_by_username", username))

    async def user_id_from_username(self, username: str) -> str:
        return str(await self.call("user_id_from_username", username))

    async def account_edit(self, **fields: Any) -> Profile:
        if self.dry_run:
            self._dry("account_edit", fields=sorted(fields))
            return await self.account_info()
        return Profile.from_ig(await self.call("account_edit", **fields))

    async def account_set_biography(self, biography: str) -> bool:
        if self.dry_run:
            self._dry("account_set_biography")
            return True
        return bool(await self.call("account_set_biography", biography))

    async def account_change_picture(self, path: str | Path) -> UserSummary:
        if self.dry_run:
            self._dry("account_change_picture", path=str(path))
            return UserSummary(pk=self.user_id or "dry")
        return UserSummary.from_ig(await self.call("account_change_picture", Path(path)))

    async def account_set_private(self, private: bool) -> bool:
        method = "account_set_private" if private else "account_set_public"
        if self.dry_run:
            self._dry(method)
            return True
        return bool(await self.call(method))

    async def user_followers(self, user_id: str | int, amount: int = 50) -> list[UserSummary]:
        data = await self.call("user_followers", str(user_id), amount=amount)
        return [UserSummary.from_ig(u) for u in data.values()]

    async def user_following(self, user_id: str | int, amount: int = 50) -> list[UserSummary]:
        data = await self.call("user_following", str(user_id), amount=amount)
        return [UserSummary.from_ig(u) for u in data.values()]

    async def user_medias(self, user_id: str | int, amount: int = 20) -> list[MediaItem]:
        return [MediaItem.from_ig(m) for m in await self.call("user_medias", str(user_id), amount)]

    async def media_info(self, media_pk: str | int) -> MediaItem:
        return MediaItem.from_ig(await self.call("media_info", str(media_pk)))

    async def insights_account(self) -> dict[str, Any]:
        return dict(await self.call("insights_account"))

    async def insights_media(self, media_pk: str | int) -> dict[str, Any]:
        return dict(await self.call("insights_media", int(media_pk)))

    # ------------------------------------------------------------------ media
    async def location_search_name(self, name: str) -> list[Any]:
        """Return instagrapi ``Location`` objects (pass one to the upload methods)."""
        return list(await self.call("location_search_name", name))

    async def photo_upload(self, path: str | Path, caption: str, *, location: Any = None) -> MediaItem:
        if self.dry_run:
            self._dry("photo_upload", path=str(path))
            return self._fake_media(1, caption)
        return MediaItem.from_ig(await self.call("photo_upload", Path(path), caption, location=location))

    async def video_upload(
        self, path: str | Path, caption: str, *, thumbnail: str | Path | None = None, location: Any = None
    ) -> MediaItem:
        if self.dry_run:
            self._dry("video_upload", path=str(path))
            return self._fake_media(2, caption)
        thumb = Path(thumbnail) if thumbnail else None
        return MediaItem.from_ig(
            await self.call("video_upload", Path(path), caption, thumbnail=thumb, location=location)
        )

    async def clip_upload(
        self, path: str | Path, caption: str, *, thumbnail: str | Path | None = None, location: Any = None
    ) -> MediaItem:
        if self.dry_run:
            self._dry("clip_upload", path=str(path))
            return self._fake_media(2, caption, "clips")
        thumb = Path(thumbnail) if thumbnail else None
        return MediaItem.from_ig(
            await self.call("clip_upload", Path(path), caption, thumbnail=thumb, location=location)
        )

    async def album_upload(self, paths: list[str | Path], caption: str, *, location: Any = None) -> MediaItem:
        if self.dry_run:
            self._dry("album_upload", paths=[str(p) for p in paths])
            return self._fake_media(8, caption)
        return MediaItem.from_ig(await self.call("album_upload", [Path(p) for p in paths], caption, location=location))

    async def media_edit(self, media_id: str, caption: str) -> dict[str, Any]:
        if self.dry_run:
            self._dry("media_edit", media_id=media_id)
            return {"status": "ok", "dry_run": True}
        return dict(await self.call("media_edit", media_id, caption))

    async def media_delete(self, media_id: str) -> bool:
        if self.dry_run:
            self._dry("media_delete", media_id=media_id)
            return True
        return bool(await self.call("media_delete", media_id))

    # ------------------------------------------------------------------ explore (read-only)
    async def explore_page_medias(self, amount: int = 20) -> list[MediaItem]:
        """Posts from the logged-in account's Explore page (instagrapi ``explore_page``).

        ``explore_page`` returns Instagram's raw sectional response, whose layout changes
        between app versions, so every media object found anywhere in it is extracted.
        """
        raw = await self.call("explore_page")
        return medias_from_explore_response(raw, amount)

    async def explore_reels(self, amount: int = 10) -> list[MediaItem]:
        """Reels from the Explore reels tab (instagrapi ``explore_reels``)."""
        return [MediaItem.from_ig(m) for m in await self.call("explore_reels", amount)][:amount]

    # ------------------------------------------------------------------ comments
    async def media_comments(self, media_id: str, amount: int = 20) -> list[CommentItem]:
        return [CommentItem.from_ig(c, media_id) for c in await self.call("media_comments", media_id, amount)]

    async def media_comment(
        self, media_id: str, text: str, *, replied_to_comment_id: str | int | None = None
    ) -> CommentItem:
        """Post a comment (or a reply). Bots must route this through the review queue."""
        if self.dry_run:
            self._dry("media_comment", media_id=media_id, reply_to=replied_to_comment_id)
            return CommentItem(
                pk=new_id("dry"), text=text, user=UserSummary(pk=self.user_id or "dry"), media_id=media_id
            )
        reply_id = int(replied_to_comment_id) if replied_to_comment_id is not None else None
        comment = await self.call("media_comment", media_id, text, replied_to_comment_id=reply_id)
        self.audit.record("comment", actor=self.profile, target=media_id, reply_to=replied_to_comment_id)
        return CommentItem.from_ig(comment, media_id)

    # ------------------------------------------------------------------ direct
    async def direct_threads(
        self, amount: int = 20, *, selected_filter: str | None = None, thread_message_limit: int | None = None
    ) -> list[DirectThreadItem]:
        kwargs: dict[str, Any] = {}
        if selected_filter:
            kwargs["selected_filter"] = selected_filter
        if thread_message_limit:
            kwargs["thread_message_limit"] = thread_message_limit
        return [DirectThreadItem.from_ig(t) for t in await self.call("direct_threads", amount, **kwargs)]

    async def direct_messages(self, thread_id: str | int, amount: int = 20) -> list[DirectMessageItem]:
        msgs = await self.call("direct_messages", int(thread_id), amount)
        return [DirectMessageItem.from_ig(m, str(thread_id)) for m in msgs]

    async def direct_send(
        self, text: str, *, user_ids: list[str | int] | None = None, thread_ids: list[str | int] | None = None
    ) -> DirectMessageItem:
        if not user_ids and not thread_ids:
            raise ValueError("direct_send needs user_ids or thread_ids")
        if self.dry_run:
            self._dry("direct_send", user_ids=user_ids, thread_ids=thread_ids)
            return DirectMessageItem(
                id=new_id("dry"),
                thread_id=str(thread_ids[0]) if thread_ids else None,
                user_id=self.user_id,
                text=text,
                timestamp=None,
                is_sent_by_viewer=True,
            )
        msg = await self.call(
            "direct_send",
            text,
            user_ids=[int(u) for u in user_ids or []],
            thread_ids=[int(t) for t in thread_ids or []],
        )
        self.audit.record("direct_send", actor=self.profile, target=str(thread_ids or user_ids))
        return DirectMessageItem.from_ig(msg)

    async def direct_answer(self, thread_id: str | int, text: str) -> DirectMessageItem:
        if self.dry_run:
            self._dry("direct_answer", thread_id=str(thread_id))
            return DirectMessageItem(
                id=new_id("dry"),
                thread_id=str(thread_id),
                user_id=self.user_id,
                text=text,
                timestamp=None,
                is_sent_by_viewer=True,
            )
        msg = await self.call("direct_answer", int(thread_id), text)
        self.audit.record("direct_send", actor=self.profile, target=str(thread_id))
        return DirectMessageItem.from_ig(msg, str(thread_id))

    async def direct_send_seen(self, thread_id: str | int) -> bool:
        if self.dry_run:
            return True
        return bool(await self.call("direct_send_seen", int(thread_id)))
