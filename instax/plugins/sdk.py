"""Plugin SDK: subclass :class:`Plugin` and declare hooks with decorators.

.. code-block:: python

    from pydantic import BaseModel
    from instax.plugins import Plugin, listen, command, background

    class Config(BaseModel):
        greeting: str = "hi"

    class Hello(Plugin):
        name = "hello"
        version = "1.0.0"
        Config = Config

        async def on_load(self):
            self.log.info("loaded with %s", self.config.greeting)

        @command("hello")
        async def hello(self, ctx):
            await ctx.reply(self.config.greeting)

        @listen("publish.progress")
        async def progress(self, data):
            ...
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel

from instax.exceptions import PluginPermissionError
from instax.plugins.permissions import Permission, PermissionedInstagram

if TYPE_CHECKING:
    from instax.notifications import NotificationHub
    from instax.review import ReviewQueue
    from instax.scheduler import Job
    from instax.storage import KeyValueStore, RecordStore

HOOK_ATTR = "_instax_plugin_hooks"


def _mark(kind: str, **opts: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def deco(func: Callable[..., Any]) -> Callable[..., Any]:
        if not inspect.iscoroutinefunction(func):
            raise TypeError(f"{func.__qualname__} must be async")
        hooks = list(getattr(func, HOOK_ATTR, []))
        hooks.append((kind, opts))
        setattr(func, HOOK_ATTR, hooks)
        return func

    return deco


def listen(event: str, *, priority: int = 0) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Subscribe a plugin method to a bot event (needs the ``events`` permission)."""
    return _mark("listen", event=event, priority=priority)


def command(name: str, *, aliases: tuple[str, ...] = (), description: str = "",
            filters: list[Any] | None = None, cooldown: float = 0.0) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a plugin method as a command (needs the ``commands`` permission)."""
    return _mark("command", name=name, aliases=aliases, description=description, filters=filters or [],
                 cooldown=cooldown)


def task(name: str | None = None) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a plugin method as a named task usable by the scheduler (``tasks`` permission)."""
    return _mark("task", name=name)


def background(interval: float, *, run_immediately: bool = False) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Run a plugin method periodically while the plugin is loaded (``tasks`` permission)."""
    return _mark("background", interval=interval, run_immediately=run_immediately)


class PluginContext:
    """Capabilities handed to a plugin, each gated by an approved permission."""

    def __init__(
        self,
        *,
        name: str,
        granted: set[str],
        instagram: PermissionedInstagram,
        logger: logging.Logger,
        data_dir: Path,
        storage: KeyValueStore,
        records: RecordStore,
        review: ReviewQueue,
        notifications: NotificationHub,
        emit: Callable[[str, Any], Any],
        scheduler: Any,
        media_dirs: list[Path],
    ) -> None:
        self.name = name
        self.granted = frozenset(granted)
        self.instagram = instagram
        self.log = logger
        self._data_dir = data_dir
        self._storage = storage
        self._records = records
        self._review = review
        self._notifications = notifications
        self._emit = emit
        self._scheduler = scheduler
        self._media_dirs = media_dirs

    def require(self, perm: Permission | str) -> None:
        value = perm.value if isinstance(perm, Permission) else perm
        if value not in self.granted:
            raise PluginPermissionError(f"plugin {self.name!r} lacks permission {value!r}")

    def has(self, perm: Permission | str) -> bool:
        return (perm.value if isinstance(perm, Permission) else perm) in self.granted


class Plugin:
    """Base class for InstaX plugins."""

    name: ClassVar[str] = ""
    version: ClassVar[str] = "0.0.0"
    description: ClassVar[str] = ""
    Config: ClassVar[type[BaseModel] | None] = None

    def __init__(self, context: PluginContext, config: BaseModel | dict[str, Any] | None = None) -> None:
        self.context = context
        self.config: Any = config if config is not None else {}
        self.errors = 0

    # ------------------------------------------------------------------ capabilities
    @property
    def log(self) -> logging.Logger:
        return self.context.log

    @property
    def instagram(self) -> PermissionedInstagram:
        return self.context.instagram

    @property
    def storage(self) -> KeyValueStore:
        self.context.require(Permission.STORAGE)
        return self.context._storage

    @property
    def records(self) -> RecordStore:
        self.context.require(Permission.STORAGE)
        return self.context._records

    @property
    def data_dir(self) -> Path:
        """A private directory for this plugin (``filesystem`` permission)."""
        self.context.require(Permission.FILESYSTEM)
        self.context._data_dir.mkdir(parents=True, exist_ok=True)
        return self.context._data_dir

    def check_path(self, path: str | Path) -> Path:
        """Resolve ``path`` and ensure it is inside the plugin data dir or a configured media folder."""
        self.context.require(Permission.FILESYSTEM)
        resolved = Path(path).expanduser().resolve()
        roots = [self.context._data_dir.resolve(), *[d.resolve() for d in self.context._media_dirs]]
        if not any(resolved == r or r in resolved.parents for r in roots):
            raise PluginPermissionError(f"plugin {self.name!r} may not access {resolved}")
        return resolved

    @property
    def review(self) -> ReviewQueue:
        if not (self.context.has(Permission.REVIEW_READ) or self.context.has(Permission.COMMENTS_REPLY)
                or self.context.has(Permission.DIRECT_REPLY)):
            raise PluginPermissionError(f"plugin {self.name!r} cannot access the review queue")
        return self.context._review

    async def notify(self, title: str, message: str, *, level: str = "info") -> dict[str, Any]:
        self.context.require(Permission.NOTIFICATIONS)
        return await self.context._notifications.send(title, message, level=level, source=self.name)

    async def emit(self, event: str, data: Any = None) -> Any:
        self.context.require(Permission.EVENTS)
        return await self.context._emit(f"plugin.{self.name}.{event}", data)

    def schedule(self, kind: str, *args: Any, **kwargs: Any) -> Job:
        """Declare a scheduled job, e.g. ``self.schedule("daily", "18:00", "analytics_snapshot")``."""
        self.context.require(Permission.SCHEDULER)
        kwargs.setdefault("owner", self.name)
        method = getattr(self.context._scheduler, kind, None)
        if method is None or kind.startswith("_") or kind not in (
            "daily", "weekly", "monthly", "cron", "every", "once", "jalali_monthly", "jalali_once"
        ):
            raise PluginPermissionError(f"unknown schedule kind {kind!r}")
        return method(*args, **kwargs)  # type: ignore[no-any-return]

    def http(self, **kwargs: Any) -> Any:
        """An ``httpx.AsyncClient`` (``network`` permission). Use as ``async with self.http() as c``."""
        self.context.require(Permission.NETWORK)
        import httpx

        kwargs.setdefault("timeout", 20.0)
        return httpx.AsyncClient(**kwargs)

    # ------------------------------------------------------------------ lifecycle hooks
    async def on_load(self) -> None:
        """Called after the plugin is instantiated and its hooks are registered."""

    async def on_ready(self) -> None:
        """Called once the bot is started and logged in."""

    async def on_unload(self) -> None:
        """Called before the plugin is unloaded (disable, reload, shutdown)."""

    async def on_config_change(self, old: Any, new: Any) -> None:
        """Called after ``instax plugin configure`` changed this plugin's config."""

    async def on_error(self, error: BaseException, where: str) -> None:
        """Called when one of this plugin's hooks raised. Must not raise."""

    @classmethod
    def hooks(cls) -> list[tuple[str, str, dict[str, Any]]]:
        out: list[tuple[str, str, dict[str, Any]]] = []
        for attr_name, value in inspect.getmembers(cls):
            for kind, opts in getattr(value, HOOK_ATTR, []):
                out.append((attr_name, kind, opts))
        return out


__all__ = ["Plugin", "PluginContext", "background", "command", "listen", "task"]
