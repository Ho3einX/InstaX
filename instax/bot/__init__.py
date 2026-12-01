"""The ``Bot``: commands, events, middleware, tasks, background loops and lifecycle.

Every ``Bot`` instance owns its own event bus, registries, database, client
and executor. There is no module level state, so several bots (for example one
per Instagram account) can run in the same process.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import os
import signal
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from instax.algorithms import AlgorithmEngine
from instax.bot.tasks import BackgroundTask, TaskFunc, TaskRegistry
from instax.client import build_client
from instax.client.adapter import InstagramClient
from instax.commands import Command, CommandRegistry, Context, Filter, as_filter
from instax.config import InstaXConfig, config_from_dict, load_config
from instax.events import EventBus
from instax.exceptions import BotError, CheckFailure, CommandError, InstaXError
from instax.instagram import Instagram
from instax.logging import AuditLog, get_logger, setup_logging
from instax.messaging import DMPoller, IncomingMessage
from instax.middleware import Middleware, MiddlewareChain
from instax.notifications import LogNotifier, NotificationHub
from instax.plugins.manager import PluginManager
from instax.scheduler import Scheduler, create_store
from instax.storage import KeyValueStore, RecordStore, SQLiteDatabase

AsyncFunc = Callable[..., Any]


class Bot:
    """An Instagram automation bot.

    >>> bot = Bot()                       # reads ./instax.yaml if present
    >>> @bot.event
    ... async def on_ready(): ...
    >>> @bot.command("profile")
    ... async def profile(ctx):
    ...     user = await ctx.instagram.account_info()
    ...     await ctx.reply(f"{user.username}: {user.full_name}")
    >>> bot.run()
    """

    def __init__(
        self,
        config: InstaXConfig | dict[str, Any] | str | os.PathLike[str] | None = None,
        *,
        profile: str | None = None,
        instagrapi_client: Any = None,
        client: InstagramClient | None = None,
        configure_logging: bool = True,
        login: bool = True,
    ) -> None:
        if isinstance(config, InstaXConfig):
            self.config = config
        elif isinstance(config, dict):
            self.config = config_from_dict(config)
        else:
            self.config = load_config(config)
        self.name = self.config.bot.name
        self.profile = profile or self.config.instagram.profile
        self.should_login = login
        if configure_logging:
            lc = self.config.logging
            setup_logging(lc.level, lc.format, self.config.resolve(lc.file) if lc.file else None)
        self.log = get_logger(f"bot.{self.name}")
        self.audit = AuditLog(self.config.resolve(self.config.logging.audit_file))
        self.data_dir = self.config.resolve(self.config.bot.data_dir)
        self.db = SQLiteDatabase(self.data_dir / f"{self.profile}.db")

        self.events = EventBus(name=self.name)
        self.commands = CommandRegistry(case_insensitive=self.config.bot.case_insensitive)
        self.middleware = MiddlewareChain()
        self.tasks = TaskRegistry(self)
        self.background_tasks: dict[str, BackgroundTask] = {}
        self.client = client or build_client(
            self.config, self.profile, audit=self.audit, client=instagrapi_client, on_event=self._client_event
        )
        if client is not None and client.on_event is None:
            client.on_event = self._client_event
        self.instagram = Instagram(self.client, self.db, audit=self.audit, emit=self._emit_from_service)
        self.review = self.instagram.review

        self._workers = asyncio.Semaphore(self.config.bot.workers)
        self._inflight: set[asyncio.Task[Any]] = set()
        self._stop_event: asyncio.Event | None = None
        self._poller: DMPoller | None = None
        self._poller_task: asyncio.Task[Any] | None = None
        self.started = False
        self.started_at: float | None = None
        self._init_subsystems()
        self._register_core_commands()

    # ------------------------------------------------------------------ subsystem hooks
    def _init_subsystems(self) -> None:
        """Create the scheduler, plugin manager and algorithm engine for this bot."""
        sc = self.config.scheduler
        dsn = os.environ.get(sc.storage.dsn_env) if sc.storage.backend == "postgres" else None
        store = create_store(
            sc.storage.backend, sqlite_path=self.config.profile_path(sc.storage.path, self.profile), dsn=dsn
        )
        self.scheduler = Scheduler(
            store,
            self._resolve_task,
            timezone=sc.timezone,
            poll_interval=sc.poll_interval,
            max_workers=sc.max_workers,
            misfire_grace=sc.misfire_grace_seconds,
            lock_timeout=sc.lock_timeout_seconds,
            emit=self._emit_from_service,
        )
        self.notifications = NotificationHub([LogNotifier()])
        self.plugins = PluginManager(self)
        self.algorithms = AlgorithmEngine(instagram=self.instagram, records=RecordStore(self.db))

    def _resolve_task(self, name: str) -> Callable[..., Any]:
        return functools.partial(self.tasks.run, name)

    async def _start_subsystems(self) -> None:
        """Start the subsystems after login."""
        if self.config.plugins.auto_load:
            await self.plugins.load_enabled()
        else:
            self.log.info("plugins.auto_load is off: enabled plugins load only when enable() is called")
        self.algorithms.attach(self.events)
        if self.config.scheduler.enabled:
            await self.scheduler.start()

    async def _stop_subsystems(self) -> None:
        """Stop the subsystems before the client closes."""
        await self.plugins.unload_all()
        self.algorithms.detach(self.events)
        if self.scheduler.running:
            await self.scheduler.stop(self.config.bot.shutdown_timeout)

    def _register_core_commands(self) -> None:
        """help/status for everyone allowed to use commands; review decisions for owners only."""
        from instax.commands import owner_only

        async def help_cmd(ctx: Context, name: str = "") -> None:
            """List commands or show one command's usage."""
            if name:
                cmd = self.commands.get(name)
                await ctx.reply(f"{cmd.name} {cmd.usage}: {cmd.description}" if cmd else f"Unknown command: {name}")
                return
            lines = [
                f"{c.name} {c.usage}".strip() + (f" - {c.description}" if c.description else "")
                for c in self.commands.all()
            ]
            await ctx.reply("\n".join(lines))

        async def status_cmd(ctx: Context) -> None:
            """Show bot status."""
            st = self.status()
            pending = await self.review.count()
            await ctx.reply(
                f"{st['name']} ({st['profile']}) up {int(st['uptime'])}s, plugins: {', '.join(st['plugins']) or '-'}, "
                f"pending reviews: {pending}, cooldown: {st['client']['cooldown']}s"
            )

        async def review_cmd(ctx: Context, limit: int = 10) -> None:
            """List pending review items (replies waiting for your approval)."""
            items = await self.review.list(limit=limit)
            if not items:
                await ctx.reply("Nothing waiting for review.")
                return
            await ctx.reply(
                "\n".join(
                    f"{i.id} [{i.kind}] {i.payload.get('username') or i.target}: {i.payload.get('text', '')!r}"
                    for i in items
                )
            )

        async def approve_cmd(ctx: Context, item_id: str, *text: str) -> None:
            """Approve a review item, optionally replacing its text, and execute it."""
            if text:
                await self.review.edit(item_id, text=" ".join(text))
            item = await self.review.approve(item_id, by=ctx.author or ctx.source)
            await ctx.reply(f"{item.id}: {item.status}" + (f" ({item.error})" if item.error else ""))

        async def reject_cmd(ctx: Context, item_id: str) -> None:
            """Reject a review item."""
            item = await self.review.reject(item_id, by=ctx.author or ctx.source)
            await ctx.reply(f"{item.id}: {item.status}")

        for name, func, flt in (
            ("help", help_cmd, []),
            ("status", status_cmd, [owner_only]),
            ("review", review_cmd, [owner_only]),
            ("approve", approve_cmd, [owner_only]),
            ("reject", reject_cmd, [owner_only]),
        ):
            self.commands.add(Command(name=name, callback=func, filters=list(flt), owner="core"))

    # ------------------------------------------------------------------ decorators
    def event(self, func: AsyncFunc) -> AsyncFunc:
        """Register ``async def on_<name>(...)`` as a listener for event ``<name>``."""
        name = func.__name__
        if not name.startswith("on_"):
            raise BotError(f"@bot.event handlers must be named on_<event>, got {name!r}")
        self.events.on(name[3:], func)
        return func

    def listen(
        self, event: str, *, priority: int = 0, filter: Any = None, once: bool = False, owner: str | None = None
    ) -> Callable[[AsyncFunc], AsyncFunc]:
        """Register a listener for an event name (supports ``prefix.*`` and ``*``)."""

        def deco(func: AsyncFunc) -> AsyncFunc:
            self.events.on(event, func, priority=priority, filter=filter, once=once, owner=owner)
            return func

        return deco

    def command(
        self,
        name: str | None = None,
        *,
        aliases: tuple[str, ...] | list[str] = (),
        description: str = "",
        filters: list[Filter | Callable[[Any], Any]] | Filter | None = None,
        cooldown: float = 0.0,
        hidden: bool = False,
        owner: str | None = None,
    ) -> Callable[[AsyncFunc], AsyncFunc]:
        if isinstance(filters, Filter):
            filters = [filters]

        def deco(func: AsyncFunc) -> AsyncFunc:
            self.commands.add(
                Command(
                    name=name or func.__name__,
                    callback=func,
                    aliases=tuple(aliases),
                    description=description,
                    filters=[as_filter(f) for f in (filters or [])],
                    cooldown=cooldown,
                    hidden=hidden,
                    owner=owner,
                )
            )
            return func

        return deco

    def use(self, mw: Middleware) -> Middleware:
        """Add command middleware: ``async def mw(ctx, call_next)``."""
        return self.middleware.add(mw)

    def task(
        self,
        func: TaskFunc | None = None,
        *,
        name: str | None = None,
        owner: str | None = None,
        every: float | None = None,
        run_immediately: bool = True,
    ) -> Any:
        """Register a reusable, named task (used by the scheduler, workflows and ``bot.run_task``).

        ``@bot.task(every=300)`` additionally runs it as a background task every 300 seconds
        while the bot is running (the same as ``@bot.background(300)``).
        """

        def deco(f: TaskFunc) -> TaskFunc:
            spec = self.tasks.register(f, name, owner=owner)
            if every is not None:
                self.background(every, name=spec.name, run_immediately=run_immediately, owner=owner)(
                    functools.partial(self.tasks.run, spec.name) if spec.wants_bot else f
                )
            return f

        return deco(func) if func is not None else deco

    def background(
        self, interval: float, *, name: str | None = None, run_immediately: bool = True, owner: str | None = None
    ) -> Callable[[TaskFunc], TaskFunc]:
        """Run the function every ``interval`` seconds while the bot is running."""
        if interval <= 0:
            raise ValueError("interval must be positive")

        def deco(func: TaskFunc) -> TaskFunc:
            if not inspect.iscoroutinefunction(func):
                raise TypeError("background tasks must be async")
            bname = name or func.__name__
            if bname in self.background_tasks:
                raise BotError(f"background task {bname!r} already exists")
            bt = BackgroundTask(bname, func, interval, run_immediately, owner)
            self.background_tasks[bname] = bt
            if self.started and self._stop_event is not None:
                bt.start(self._stop_event)
            return func

        return deco

    async def run_task(self, name: str, **kwargs: Any) -> Any:
        """Run a registered task by name now (reusable automation function)."""
        return await self.tasks.run(name, **kwargs)

    # ------------------------------------------------------------------ events
    async def emit(self, name: str, data: Any = None) -> list[Any]:
        return await self.events.emit(name, data, source=self.name)

    def _emit_from_service(self, name: str, data: dict[str, Any]) -> Any:
        return self.events.emit(name, data, source="service")

    def _client_event(self, name: str, data: dict[str, Any]) -> Any:
        return self.events.emit(f"client.{name}", data, source="client")

    # ------------------------------------------------------------------ commands
    def _command_allowed_from_dm(self, ctx: Context) -> bool:
        if self.config.bot.command_access == "anyone":
            return True
        return ctx.is_owner

    async def invoke(
        self,
        text: str,
        *,
        source: str = "local",
        author: str | None = None,
        message: IncomingMessage | None = None,
        output: Callable[[str], Any] | None = None,
        prefix: str | None = None,
    ) -> Context | None:
        """Run a command from text. Used for DMs (with prefix) and the CLI/local calls (prefix optional)."""
        if prefix is None:
            prefix = self.config.bot.prefix if source == "dm" else ""
        if source != "dm" and prefix == "" and text.startswith(self.config.bot.prefix):
            text = text[len(self.config.bot.prefix) :]
        parsed = CommandRegistry.parse(text, prefix)
        if parsed is None:
            return None
        name, args, raw = parsed
        cmd = self.commands.get(name)
        ctx = Context(
            bot=self,
            command_name=name,
            args=args,
            raw_args=raw,
            source=source,
            message=message,
            author=author,
            output=output,
        )
        if cmd is None:
            await self.emit("command_not_found", {"name": name, "source": source, "author": ctx.author})
            if source != "dm":
                await ctx.reply(f"Unknown command: {name}")
            return ctx
        if source == "dm" and not self._command_allowed_from_dm(ctx):
            self.audit.record("command_denied", actor=ctx.author or "?", target=cmd.name)
            await self.emit("command_denied", {"name": cmd.name, "author": ctx.author})
            return ctx

        async def final() -> Any:
            for flt in cmd.filters:
                if not await flt(ctx):
                    raise CheckFailure(f"filter {flt.name} rejected the command")
            remaining = cmd.check_cooldown(ctx.author or "local")
            if remaining > 0:
                raise CommandError(f"command {cmd.name} is on cooldown for {remaining:.0f}s")
            positional, kw = cmd.convert_args(args)
            return await cmd.callback(ctx, *positional, **kw)

        async with self._workers:
            try:
                await self.middleware.run(ctx, final)
                await self.emit("command_completed", {"name": cmd.name, "author": ctx.author, "source": source})
            except CheckFailure as err:
                await self.emit("command_denied", {"name": cmd.name, "author": ctx.author, "reason": str(err)})
            except CommandError as err:
                await ctx.reply(str(err))
                await self.emit("command_error", {"name": cmd.name, "error": err, "author": ctx.author})
            except Exception as err:
                self.log.exception("command %s failed", cmd.name)
                await self.emit("command_error", {"name": cmd.name, "error": err, "author": ctx.author})
                with contextlib.suppress(Exception):
                    msg = str(err) if isinstance(err, InstaXError) else "internal error"
                    await ctx.reply(f"Command failed: {msg}")
        return ctx

    async def handle_message(self, incoming: IncomingMessage) -> None:
        """Entry point for every new incoming DM (from the poller or tests)."""
        await self.emit("message", incoming)
        if incoming.text.startswith(self.config.bot.prefix):
            task = asyncio.create_task(self.invoke(incoming.text, source="dm", message=incoming))
            self._inflight.add(task)
            task.add_done_callback(self._inflight.discard)
            await asyncio.shield(task)

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self.started:
            return
        self._stop_event = asyncio.Event()
        await self.db.open()
        if self.should_login:
            await self.instagram.login()
        await self._start_subsystems()
        dm = self.config.instagram.dm_polling
        if dm.enabled and self.should_login:
            self._poller = DMPoller(
                self.client,
                KeyValueStore(self.db, f"dm:{self.profile}"),
                self.handle_message,
                interval=dm.interval,
                thread_amount=dm.thread_amount,
                message_amount=dm.message_amount,
            )
            self._poller_task = asyncio.create_task(self._poller.run(), name="instax-dm-poller")
        for bt in self.background_tasks.values():
            bt.start(self._stop_event)
        self.started = True
        self.started_at = time.time()
        self.audit.record("bot_started", actor=self.name, profile=self.profile)
        await self.emit("ready", None)
        await self.plugins.ready_all()

    async def stop(self) -> None:
        if not self.started:
            await self.db.close()
            return
        self.log.info("shutting down")
        assert self._stop_event is not None
        self._stop_event.set()
        if self._poller is not None:
            self._poller.stop()
        await self.emit("shutdown", None)
        if self._poller_task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self._poller_task, self.config.bot.shutdown_timeout)
        if self._inflight:
            await asyncio.wait(list(self._inflight), timeout=self.config.bot.shutdown_timeout)
        for bt in self.background_tasks.values():
            await bt.cancel()
        await self._stop_subsystems()
        await self.events.drain(self.config.bot.shutdown_timeout)
        await self.client.close()
        await self.db.close()
        self.started = False
        self.audit.record("bot_stopped", actor=self.name)

    async def run_until_stopped(self) -> None:
        await self.start()
        assert self._stop_event is not None
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, self._stop_event.set)
        try:
            await self._stop_event.wait()
        finally:
            await self.stop()

    def run(self) -> None:
        """Start the bot and block until SIGINT/SIGTERM."""
        asyncio.run(self.run_until_stopped())

    def request_stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "profile": self.profile,
            "started": self.started,
            "uptime": time.time() - self.started_at if self.started_at else 0,
            "logged_in": self.client.logged_in,
            "dry_run": self.client.dry_run,
            "commands": [c.name for c in self.commands.all(include_hidden=True)],
            "tasks": self.tasks.names(),
            "background": {
                n: {"runs": b.runs, "failures": b.failures, "running": b.running}
                for n, b in self.background_tasks.items()
            },
            "client": dict(self.client.stats, cooldown=round(self.client.cooldown_remaining)),
            "dm_polls": self._poller.polls if self._poller else 0,
            "scheduler_running": self.scheduler.running,
            "plugins": sorted(self.plugins.loaded),
            "algorithms": [a.name for a in self.algorithms.all()],
        }

    def path(self, *parts: str) -> Path:
        return self.data_dir.joinpath(*parts)


__all__ = ["Bot"]
