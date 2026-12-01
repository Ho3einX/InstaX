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


def command(
    name: str,
    *,
    aliases: tuple[str, ...] = (),
    description: str = "",
    filters: list[Any] | None = None,
    cooldown: float = 0.0,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a plugin method as a command (needs the ``commands`` permission)."""
    return _mark(
        "command", name=name, aliases=aliases, description=description, filters=filters or [], cooldown=cooldown
    )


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
        dependencies: dict[str, Callable[[], Any]] | None = None,
        run_task: Callable[..., Any] | None = None,
        app_config: dict[str, Any] | None = None,
        base_dir: Path | None = None,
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
        self._dependencies = dependencies or {}
        self._run_task = run_task
        self.app_config = app_config or {}
        self.base_dir = base_dir or Path.cwd()

    def require(self, perm: Permission | str) -> None:
        value = perm.value if isinstance(perm, Permission) else perm
        if value not in self.granted:
            raise PluginPermissionError(f"plugin {self.name!r} lacks permission {value!r}")

    def has(self, perm: Permission | str) -> bool:
        return (perm.value if isinstance(perm, Permission) else perm) in self.granted


SCHEDULE_KINDS = ("daily", "weekly", "monthly", "cron", "every", "recurring", "once", "jalali_monthly", "jalali_once")


class PluginScheduler:
    """The scheduler as a plugin sees it (``scheduler`` permission).

    Jobs are tagged with the plugin as owner, and callables passed as ``task=`` are
    forgotten when the plugin unloads, so an unloaded plugin's code is never run.
    """

    def __init__(self, scheduler: Any, plugin: str, context: PluginContext) -> None:
        self._scheduler = scheduler
        self._plugin = plugin
        self._context = context

    def _declare(self, kind: str, *args: Any, **kwargs: Any) -> Job:
        self._context.require(Permission.SCHEDULER)
        if kind not in SCHEDULE_KINDS:
            raise PluginPermissionError(f"unknown schedule kind {kind!r}")
        kwargs["owner"] = self._plugin
        return getattr(self._scheduler, kind)(*args, **kwargs)

    def daily(self, time: str, task: Any, **kw: Any) -> Job:
        return self._declare("daily", time=time, task=task, **kw)

    def weekly(self, days: list[str] | str, time: str, task: Any, **kw: Any) -> Job:
        return self._declare("weekly", days=days, time=time, task=task, **kw)

    def monthly(self, day: int, time: str, task: Any, **kw: Any) -> Job:
        return self._declare("monthly", day=day, time=time, task=task, **kw)

    def cron(self, expr: str, task: Any, **kw: Any) -> Job:
        return self._declare("cron", expr=expr, task=task, **kw)

    def every(self, seconds: float, task: Any, **kw: Any) -> Job:
        return self._declare("every", seconds=seconds, task=task, **kw)

    recurring = every

    def once(self, at: Any, task: Any, **kw: Any) -> Job:
        return self._declare("once", at=at, task=task, **kw)

    def jalali_monthly(self, day: int, time: str, task: Any, **kw: Any) -> Job:
        return self._declare("jalali_monthly", day=day, time=time, task=task, **kw)

    def jalali_once(self, date: str, task: Any, **kw: Any) -> Job:
        return self._declare("jalali_once", date=date, task=task, **kw)

    async def jobs(self) -> list[Job]:
        """This plugin's jobs."""
        self._context.require(Permission.SCHEDULER)
        return [j for j in await self._scheduler.jobs() if j.owner == self._plugin]

    async def _own(self, job_id: str) -> Job:
        job: Job = await self._scheduler.get(job_id)
        if job.owner != self._plugin:
            raise PluginPermissionError(f"plugin {self._plugin!r} can only manage its own jobs")
        return job

    async def pause(self, job_id: str) -> None:
        self._context.require(Permission.SCHEDULER)
        await self._scheduler.pause((await self._own(job_id)).id)

    async def resume(self, job_id: str) -> None:
        self._context.require(Permission.SCHEDULER)
        await self._scheduler.resume((await self._own(job_id)).id)

    async def remove(self, job_id: str) -> bool:
        self._context.require(Permission.SCHEDULER)
        return bool(await self._scheduler.remove((await self._own(job_id)).id))


class PluginBotView:
    """``self.bot`` inside a plugin: the parts of the bot a plugin may use, permission checked.

    It mirrors the bot API (``self.bot.instagram.publish_photo(...)``,
    ``self.bot.scheduler.daily(time="18:00", task=self.publish)``) without handing
    the plugin the real bot object.
    """

    def __init__(self, plugin: Plugin) -> None:
        self._plugin = plugin

    @property
    def name(self) -> str:
        return str(self._plugin.context.app_config.get("bot", {}).get("name", "instax-bot"))

    @property
    def instagram(self) -> PermissionedInstagram:
        return self._plugin.instagram

    @property
    def scheduler(self) -> PluginScheduler:
        self._plugin.context.require(Permission.SCHEDULER)
        return PluginScheduler(self._plugin.context._scheduler, self._plugin.name, self._plugin.context)

    @property
    def log(self) -> logging.Logger:
        return self._plugin.log

    logger = log

    async def emit(self, event: str, data: Any = None) -> Any:
        return await self._plugin.emit(event, data)

    async def notify(self, title: str, message: str, *, level: str = "info") -> dict[str, Any]:
        return await self._plugin.notify(title, message, level=level)


class ReviewView:
    """Read/submit access to the review queue, without approve/reject/execute."""

    def __init__(self, queue: ReviewQueue, plugin: str) -> None:
        self._queue = queue
        self._plugin = plugin

    async def submit(self, kind: str, payload: dict[str, Any], **kwargs: Any) -> Any:
        if kind not in self._queue.kinds():
            raise PluginPermissionError(f"unknown review kind {kind!r}")
        kwargs.setdefault("source", f"plugin:{self._plugin}")
        return await self._queue.submit(kind, payload, **kwargs)

    async def list(self, status: str | None = "pending", **kwargs: Any) -> Any:
        return await self._queue.list(status, **kwargs)

    async def get(self, item_id: str) -> Any:
        return await self._queue.get(item_id)

    async def count(self, status: str = "pending") -> int:
        return await self._queue.count(status)


class Plugin:
    """Base class for InstaX plugins."""

    name: ClassVar[str] = ""
    version: ClassVar[str] = "0.0.0"
    description: ClassVar[str] = ""
    Config: ClassVar[type[BaseModel] | None] = None
    # Used when the plugin is registered in code (``bot.plugins.register(MyPlugin)``) instead of
    # installed from a directory with a plugin.json manifest.
    permissions: ClassVar[tuple[str, ...]] = ()
    dependencies: ClassVar[dict[str, str]] = {}
    author: ClassVar[str] = ""

    def __init__(self, context: PluginContext, config: BaseModel | dict[str, Any] | None = None) -> None:
        self.context = context
        self.config: Any = config if config is not None else {}
        self.errors = 0

    # ------------------------------------------------------------------ capabilities
    @property
    def log(self) -> logging.Logger:
        return self.context.log

    logger = log

    @property
    def bot(self) -> PluginBotView:
        """A permission-checked view of the bot (``instagram``, ``scheduler``, ``log``, ``emit``)."""
        return PluginBotView(self)

    @property
    def scheduler(self) -> PluginScheduler:
        """The scheduler, scoped to this plugin (``scheduler`` permission)."""
        return self.bot.scheduler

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
        p = Path(path).expanduser()
        resolved = (p if p.is_absolute() else self.context.base_dir / p).resolve()
        roots = [self.context._data_dir.resolve(), *[d.resolve() for d in self.context._media_dirs]]
        if not any(resolved == r or r in resolved.parents for r in roots):
            raise PluginPermissionError(f"plugin {self.name!r} may not access {resolved}")
        return resolved

    @property
    def review(self) -> ReviewView:
        """Submit and read review items. Plugins can never approve or reject: only the user can."""
        if not (
            self.context.has(Permission.REVIEW_READ)
            or self.context.has(Permission.COMMENTS_REPLY)
            or self.context.has(Permission.DIRECT_REPLY)
        ):
            raise PluginPermissionError(f"plugin {self.name!r} cannot access the review queue")
        return ReviewView(self.context._review, self.name)

    def dependency(self, name: str) -> Any:
        """Return a loaded plugin this plugin declared in its manifest ``dependencies``."""
        getter = self.context._dependencies.get(name)
        if getter is None:
            raise PluginPermissionError(f"plugin {self.name!r} did not declare a dependency on {name!r}")
        return getter()

    async def run_task(self, name: str, **kwargs: Any) -> Any:
        """Run a registered bot task by name (``tasks`` permission)."""
        self.context.require(Permission.TASKS)
        if self.context._run_task is None:
            raise PluginPermissionError("task runner unavailable")
        return await self.context._run_task(name, **kwargs)

    def add_notifier(self, notifier: Any) -> None:
        """Add a notification channel to the bot (``notifications`` permission)."""
        self.context.require(Permission.NOTIFICATIONS)
        self.context._notifications.add(notifier)

    def remove_notifier(self, name: str) -> None:
        self.context.require(Permission.NOTIFICATIONS)
        self.context._notifications.remove(name)

    async def notify(self, title: str, message: str, *, level: str = "info") -> dict[str, Any]:
        self.context.require(Permission.NOTIFICATIONS)
        return await self.context._notifications.send(title, message, level=level, source=self.name)

    async def emit(self, event: str, data: Any = None) -> Any:
        self.context.require(Permission.EVENTS)
        return await self.context._emit(f"plugin.{self.name}.{event}", data)

    def schedule(self, kind: str, *args: Any, **kwargs: Any) -> Job:
        """Declare a scheduled job, e.g. ``self.schedule("daily", "18:00", "analytics_snapshot")``.

        ``task`` may be a registered task name or a callable such as ``self.publish``.
        """
        self.context.require(Permission.SCHEDULER)
        if kind.startswith("_") or kind not in SCHEDULE_KINDS:
            raise PluginPermissionError(f"unknown schedule kind {kind!r}")
        kwargs["owner"] = self.name
        return getattr(self.context._scheduler, kind)(*args, **kwargs)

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


__all__ = [
    "Plugin",
    "PluginBotView",
    "PluginContext",
    "PluginScheduler",
    "ReviewView",
    "background",
    "command",
    "listen",
    "task",
]
