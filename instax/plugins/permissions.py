"""Plugin permissions and the permission-checked Instagram facade.

A plugin declares permissions in its manifest. The user approves them once
(recorded in the plugin state file). At runtime the plugin only receives a
:class:`PermissionedInstagram`, which exposes exactly the methods its approved
permissions allow, and a context whose capabilities (storage, events,
scheduler, notifications, network) are gated the same way.

This is capability scoping, not a sandbox: Python code can still import
anything. Only install plugins you trust.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from instax.exceptions import PluginPermissionError


class Permission(str, Enum):
    ACCOUNT_READ = "account.read"
    ACCOUNT_WRITE = "account.write"
    MEDIA_READ = "media.read"
    MEDIA_PUBLISH = "media.publish"
    COMMENTS_READ = "comments.read"
    COMMENTS_REPLY = "comments.reply"  # submit replies to the review queue (never posted directly)
    DIRECT_READ = "direct.read"
    DIRECT_REPLY = "direct.reply"  # reply in an existing thread (commands) or via the review queue
    REVIEW_READ = "review.read"
    STORAGE = "storage"
    EVENTS = "events"
    COMMANDS = "commands"
    TASKS = "tasks"
    SCHEDULER = "scheduler"
    NOTIFICATIONS = "notifications"
    NETWORK = "network"
    FILESYSTEM = "filesystem"


DESCRIPTIONS: dict[str, str] = {
    "account.read": "Read your profile, stats, followers and following lists",
    "account.write": "Change your profile (name, bio, website, picture)",
    "media.read": "Read your posts, drafts and publishing history",
    "media.publish": "Publish posts, reels and carousels and manage drafts",
    "comments.read": "Read comments on your own posts",
    "comments.reply": "Propose comment replies (sent only after you approve them)",
    "direct.read": "Read your direct message threads",
    "direct.reply": "Reply in existing DM threads (automatic replies need your approval)",
    "review.read": "See the review queue",
    "storage": "Store its own data in the InstaX database",
    "events": "Listen to and emit bot events",
    "commands": "Register DM/CLI commands",
    "tasks": "Register named tasks and background loops",
    "scheduler": "Create and manage scheduled jobs",
    "notifications": "Send notifications (Telegram, webhook, desktop)",
    "network": "Make outbound HTTP requests",
    "filesystem": "Read and write files in its own data directory and configured media folders",
}

# facade method -> required permission
FACADE_METHODS: dict[str, Permission] = {
    "account_info": Permission.ACCOUNT_READ,
    "user_info": Permission.ACCOUNT_READ,
    "user_info_by_username": Permission.ACCOUNT_READ,
    "stats": Permission.ACCOUNT_READ,
    "followers": Permission.ACCOUNT_READ,
    "following": Permission.ACCOUNT_READ,
    "activity_summary": Permission.ACCOUNT_READ,
    "insights": Permission.ACCOUNT_READ,
    "edit_profile": Permission.ACCOUNT_WRITE,
    "set_biography": Permission.ACCOUNT_WRITE,
    "change_profile_picture": Permission.ACCOUNT_WRITE,
    "recent_media": Permission.MEDIA_READ,
    "get_recent_media": Permission.MEDIA_READ,
    "publish_history": Permission.MEDIA_READ,
    "publish_photo": Permission.MEDIA_PUBLISH,
    "publish_video": Permission.MEDIA_PUBLISH,
    "publish_reel": Permission.MEDIA_PUBLISH,
    "publish_carousel": Permission.MEDIA_PUBLISH,
    "publish_draft": Permission.MEDIA_PUBLISH,
    "edit_caption": Permission.MEDIA_PUBLISH,
    "media_comments": Permission.COMMENTS_READ,
    "new_comments": Permission.COMMENTS_READ,
    "request_comment_reply": Permission.COMMENTS_REPLY,
    "direct_threads": Permission.DIRECT_READ,
    "send_message": Permission.DIRECT_REPLY,
    "request_dm_reply": Permission.DIRECT_REPLY,
}
# facade attributes (sub-services) -> required permission
FACADE_ATTRS: dict[str, Permission] = {
    "drafts": Permission.MEDIA_PUBLISH,
    "user_id": Permission.ACCOUNT_READ,
    "profile_name": Permission.ACCOUNT_READ,
    "dry_run": Permission.MEDIA_READ,
}


def normalize_permissions(values: list[str] | tuple[str, ...]) -> list[str]:
    out: list[str] = []
    valid = {p.value for p in Permission}
    for v in values:
        if v not in valid:
            raise PluginPermissionError(f"unknown permission {v!r}; valid: {sorted(valid)}")
        if v not in out:
            out.append(v)
    return out


class PermissionedInstagram:
    """Proxy over :class:`instax.instagram.Instagram` that enforces a plugin's permissions."""

    __slots__ = ("_granted", "_ig", "_plugin")

    def __init__(self, instagram: Any, granted: set[str], plugin: str) -> None:
        object.__setattr__(self, "_ig", instagram)
        object.__setattr__(self, "_granted", frozenset(granted))
        object.__setattr__(self, "_plugin", plugin)

    def _require(self, perm: Permission, what: str) -> None:
        if perm.value not in self._granted:
            raise PluginPermissionError(
                f"plugin {self._plugin!r} needs permission {perm.value!r} to use {what}; "
                "declare it in plugin.json and approve it"
            )

    def __getattr__(self, name: str) -> Any:
        perm = FACADE_METHODS.get(name) or FACADE_ATTRS.get(name)
        if perm is None:
            raise PluginPermissionError(f"plugin {self._plugin!r}: {name!r} is not available to plugins")
        self._require(perm, name)
        return getattr(self._ig, name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise PluginPermissionError("the Instagram facade is read-only for plugins")

    def can(self, permission: str | Permission) -> bool:
        value = permission.value if isinstance(permission, Permission) else permission
        return value in self._granted

    def __dir__(self) -> list[str]:
        names = [n for n, p in {**FACADE_METHODS, **FACADE_ATTRS}.items() if p.value in self._granted]
        return [*sorted(names), "can"]
