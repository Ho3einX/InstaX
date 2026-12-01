"""The ``instax`` command line interface."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.metadata
import json
import os
import platform
import runpy
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Coroutine
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from instax._version import __version__
from instax.config import InstaXConfig, load_config
from instax.exceptions import InstaXError

T = TypeVar("T")
console = Console()
err = Console(stderr=True)

app = typer.Typer(help="InstaX: async Instagram automation framework.", no_args_is_help=True, add_completion=False)
plugin_app = typer.Typer(help="Manage plugins.", no_args_is_help=True)
schedule_app = typer.Typer(help="Manage scheduled jobs.", no_args_is_help=True)
review_app = typer.Typer(help="Approve or reject queued replies.", no_args_is_help=True)
app.add_typer(plugin_app, name="plugin")
app.add_typer(schedule_app, name="schedule")
auth_app = typer.Typer(help="Store or remove credentials in the OS keyring.", no_args_is_help=True)
app.add_typer(review_app, name="review")
app.add_typer(auth_app, name="auth")

ConfigOpt = typer.Option(None, "--config", "-c", help="Path to instax.yaml (default: $INSTAX_CONFIG or ./instax.yaml)")
BotFileOpt = typer.Option(None, "--bot", "-b", help="Python file that defines `bot = Bot(...)` (default: ./bot.py)")


def run(coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def fail(message: str, code: int = 1) -> typer.Exit:
    err.print(f"[bold red]Error:[/] {escape(message)}")
    return typer.Exit(code)


def _config(path: Path | None) -> InstaXConfig:
    try:
        return load_config(path)
    except InstaXError as exc:
        raise fail(str(exc)) from exc


def load_bot(config: Path | None = None, bot_file: Path | None = None, *, login: bool = True) -> Any:
    """Load the user's bot.py (its `bot` object) or build a Bot from the config."""
    from instax.bot import Bot

    candidate = bot_file or Path("bot.py")
    if candidate.exists():
        if config is not None:
            os.environ["INSTAX_CONFIG"] = str(config)
        sys.path.insert(0, str(candidate.resolve().parent))
        namespace = runpy.run_path(str(candidate), run_name="instax_user_bot")
        bots = [v for v in namespace.values() if isinstance(v, Bot)]
        if not bots:
            raise fail(f"{candidate} does not define a Bot instance")
        bot = bots[0]
        bot.should_login = login
        return bot
    if bot_file is not None:
        raise fail(f"{bot_file} not found")
    return Bot(_config(config), login=login)


def _pid_file(cfg: InstaXConfig) -> Path:
    return cfg.resolve(cfg.bot.data_dir) / "instax.pid"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_pid(cfg: InstaXConfig) -> int | None:
    p = _pid_file(cfg)
    if not p.exists():
        return None
    try:
        pid = int(p.read_text().strip())
    except ValueError:
        return None
    return pid if _pid_alive(pid) else None


# --------------------------------------------------------------------------- init
BOT_TEMPLATE = '''"""{name}: an InstaX bot.

Credentials come from the environment (never from instax.yaml):
    export INSTAX_USERNAME=your_username
    export INSTAX_PASSWORD=your_password
    # optional, for accounts with 2FA:
    export INSTAX_TOTP_SEED=BASE32SEED

Run with:  instax start      (or: python bot.py)
"""

from instax import Bot

bot = Bot()  # reads ./instax.yaml


@bot.event
async def on_ready():
    profile = await bot.instagram.account_info()
    bot.log.info("logged in as %s", profile.username)


@bot.command("profile")
async def profile(ctx):
    """Show the account's profile and follower counts."""
    stats = await ctx.instagram.stats()
    await ctx.reply(f"@{{stats.username}}: {{stats.followers}} followers, {{stats.media_count}} posts")


@bot.task
async def publish_daily_post():
    """Publish media/daily.jpg if it exists (used by the schedule below)."""
    from pathlib import Path

    photo = Path("media/daily.jpg")
    if photo.exists():
        await bot.instagram.publish_photo(path=photo, caption="Daily post")


bot.scheduler.daily(time="18:00", task="publish_daily_post")


if __name__ == "__main__":
    bot.run()
'''


@app.command()
def init(
    directory: Path = typer.Argument(Path("."), help="Project directory to create"),
    name: str | None = typer.Option(None, help="Bot name"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Accept defaults without prompting"),
    force: bool = typer.Option(False, help="Overwrite existing instax.yaml / bot.py"),
) -> None:
    """Create a new InstaX project (interactive)."""
    from instax.config import config_from_dict

    directory = directory.expanduser()
    if (directory / "instax.yaml").exists() and not force:
        raise fail(f"{directory / 'instax.yaml'} already exists (use --force)")
    bot_name = name or (directory.resolve().name if yes else typer.prompt("Bot name", directory.resolve().name))
    prefix = "!" if yes else typer.prompt("DM command prefix", "!")
    owners_raw = (
        ""
        if yes
        else typer.prompt("Instagram usernames allowed to run DM commands (comma separated)", "", show_default=False)
    )
    tz = "UTC" if yes else typer.prompt("Timezone (IANA name)", "UTC")
    builtin_root = Path(importlib.import_module("instax.builtin_plugins").__file__ or ".").parent
    builtins = sorted(p.name for p in builtin_root.iterdir() if (p / "plugin.json").exists())
    enabled: list[str] = []
    if not yes:
        console.print(f"Built-in plugins: {', '.join(builtins)}")
        raw = typer.prompt("Plugins to enable (comma separated, empty for none)", "analytics", show_default=True)
        enabled = [p.strip() for p in raw.split(",") if p.strip()]
        unknown = set(enabled) - set(builtins)
        if unknown:
            raise fail(f"unknown plugins: {sorted(unknown)}")
    data = {
        "bot": {
            "name": bot_name,
            "timezone": tz,
            "prefix": prefix,
            "owners": [o.strip().lstrip("@") for o in owners_raw.split(",") if o.strip()],
        },
        "instagram": {
            "session_file": "data/sessions/default.json",
            "min_request_delay": 3.0,
            "dry_run": False,
            "dm_polling": {"enabled": True, "interval": 60},
        },
        "scheduler": {"enabled": True, "storage": {"backend": "sqlite", "path": "data/scheduler.db"}},
        "plugins": {
            "directory": "plugins",
            "auto_load": True,
            "state_file": "data/plugins.json",
            "enabled": enabled,
            "config": {},
        },
        "logging": {"level": "INFO", "format": "text", "file": "logs/instax.log", "audit_file": "logs/audit.jsonl"},
    }
    try:
        cfg = config_from_dict(data, base_dir=directory)
    except InstaXError as exc:
        raise fail(str(exc)) from exc
    for sub in ("data/sessions", "logs", "media", "plugins", "workflows"):
        (directory / sub).mkdir(parents=True, exist_ok=True)
    os.chmod(directory / "data", 0o700)
    os.chmod(directory / "data/sessions", 0o700)
    (directory / "instax.yaml").write_text(
        "# InstaX configuration. Never put passwords or tokens here: use environment variables.\n" + cfg.to_yaml(),
        encoding="utf-8",
    )
    if force or not (directory / "bot.py").exists():
        (directory / "bot.py").write_text(BOT_TEMPLATE.format(name=bot_name), encoding="utf-8")
    (directory / ".env.example").write_text(
        "INSTAX_USERNAME=\nINSTAX_PASSWORD=\n# INSTAX_TOTP_SEED=\n# INSTAX_TELEGRAM_TOKEN=\n", encoding="utf-8"
    )
    gi = directory / ".gitignore"
    if not gi.exists():
        gi.write_text("data/\nlogs/\n.env\n__pycache__/\n", encoding="utf-8")
    console.print(f"[green]Created InstaX project in {directory.resolve()}[/]")
    console.print(
        "Next: export INSTAX_USERNAME / INSTAX_PASSWORD, then run [bold]instax doctor[/] and [bold]instax start[/]."
    )


# --------------------------------------------------------------------------- start / stop / status
@app.command()
def start(
    config: Path | None = ConfigOpt,
    bot_file: Path | None = BotFileOpt,
    detach: bool = typer.Option(False, "--detach", "-d", help="Run in the background"),
) -> None:
    """Start the bot (foreground by default)."""
    cfg = _config(config)
    pid = _read_pid(cfg)
    if pid:
        raise fail(f"bot already running (pid {pid})")
    if detach:
        log = cfg.resolve("logs/instax.out")
        log.parent.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, "-m", "instax.cli.main", "start"]
        if config:
            cmd += ["--config", str(config)]
        if bot_file:
            cmd += ["--bot", str(bot_file)]
        with open(log, "ab") as out:
            proc = subprocess.Popen(cmd, stdout=out, stderr=out, start_new_session=True)
        console.print(f"Started in background (pid {proc.pid}); output in {log}")
        return
    bot = load_bot(config, bot_file)
    pid_path = _pid_file(bot.config)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(str(os.getpid()))
    os.chmod(pid_path, 0o600)
    try:
        bot.run()
    except InstaXError as exc:
        raise fail(str(exc)) from exc
    finally:
        with contextlib.suppress(OSError):
            pid_path.unlink()


@app.command()
def stop(
    config: Path | None = ConfigOpt, timeout: float = typer.Option(30.0, help="Seconds to wait for a graceful shutdown")
) -> None:
    """Stop a running bot (SIGTERM, graceful shutdown)."""
    cfg = _config(config)
    pid = _read_pid(cfg)
    if not pid:
        console.print("Bot is not running.")
        with contextlib.suppress(OSError):
            _pid_file(cfg).unlink()
        return
    os.kill(pid, signal.SIGTERM)
    deadline = time.time() + timeout
    while time.time() < deadline and _pid_alive(pid):
        time.sleep(0.2)
    if _pid_alive(pid):
        raise fail(f"pid {pid} did not exit within {timeout:.0f}s")
    console.print(f"Stopped (pid {pid}).")


@app.command()
def status(config: Path | None = ConfigOpt) -> None:
    """Show whether the bot runs, plus session, jobs and review queue."""
    from instax.client.session import SessionStore

    cfg = _config(config)
    pid = _read_pid(cfg)
    table = Table(show_header=False)
    table.add_row("Bot", cfg.bot.name)
    table.add_row("Running", f"yes (pid {pid})" if pid else "no")
    prof = cfg.instagram.profile_config()
    info = SessionStore(cfg.resolve(prof.session_file)).info()
    table.add_row("Session", f"{info['path']} ({'present' if info['exists'] else 'missing'})")
    sched_db = cfg.resolve(cfg.scheduler.storage.path)
    if sched_db.exists() and cfg.scheduler.storage.backend == "sqlite":
        with contextlib.closing(sqlite3.connect(sched_db)) as conn:
            try:
                rows = conn.execute("SELECT status, COUNT(*) FROM scheduler_jobs GROUP BY status").fetchall()
                table.add_row("Jobs", ", ".join(f"{s}: {n}" for s, n in rows) or "none")
            except sqlite3.Error:
                table.add_row("Jobs", "none")
    app_db = cfg.resolve(cfg.bot.data_dir) / f"{cfg.instagram.profile}.db"
    if app_db.exists():
        with contextlib.closing(sqlite3.connect(app_db)) as conn:
            try:
                n = conn.execute("SELECT COUNT(*) FROM review_items WHERE status='pending'").fetchone()[0]
                table.add_row("Pending reviews", str(n))
            except sqlite3.Error:
                table.add_row("Pending reviews", "0")
    table.add_row("Plugins enabled", ", ".join(cfg.plugins.enabled) or "-")
    console.print(table)


@app.command("run")
def run_command(
    command: list[str] = typer.Argument(..., help="Command and arguments, e.g. `instax run profile`"),
    config: Path | None = ConfigOpt,
    bot_file: Path | None = BotFileOpt,
    offline: bool = typer.Option(False, help="Do not log in to Instagram"),
) -> None:
    """Invoke a bot command locally and print its replies."""
    bot = load_bot(config, bot_file, login=not offline)
    bot.config.instagram.dm_polling.enabled = False
    bot.config.scheduler.enabled = False

    async def go() -> None:
        await bot.start()
        try:
            await bot.invoke(" ".join(command), source="cli", output=lambda t: console.print(t))
        finally:
            await bot.stop()

    try:
        run(go())
    except InstaXError as exc:
        raise fail(str(exc)) from exc


# --------------------------------------------------------------------------- plugins
def _plugin_manager(config: Path | None) -> Any:
    from instax.bot import Bot

    bot = Bot(_config(config), configure_logging=False, login=False)
    return bot


def _print_permissions(perms: list[str]) -> None:
    from instax.plugins.permissions import DESCRIPTIONS

    if not perms:
        console.print("  (no permissions)")
    for p in perms:
        console.print(f"  - [bold]{p}[/]: {DESCRIPTIONS.get(p, '')}")


@plugin_app.command("list")
def plugin_list(config: Path | None = ConfigOpt) -> None:
    """List built-in and installed plugins."""
    bot = _plugin_manager(config)
    table = Table("Name", "Version", "Source", "Enabled", "Approved", "Permissions", "Description")
    for info in bot.plugins.list_plugins():
        table.add_row(
            info.name,
            info.version,
            info.source,
            "yes" if info.enabled else "no",
            "yes" if info.approved else "[yellow]no[/]",
            ", ".join(info.permissions),
            escape(info.description),
        )
    console.print(table)


@plugin_app.command("install")
def plugin_install(
    source: str = typer.Argument(..., help="built-in name, local dir, git URL (git+https://...) or pypi:<req>"),
    config: Path | None = ConfigOpt,
    yes: bool = typer.Option(False, "--yes", "-y", help="Approve the declared permissions without prompting"),
) -> None:
    """Install a plugin. Its code is not imported until you approve its permissions."""
    bot = _plugin_manager(config)

    async def go() -> None:
        manifest = await bot.plugins.install(source)
        console.print(f"Installed [bold]{manifest.name}[/] {manifest.version}. It requests:")
        _print_permissions(manifest.permissions)
        if manifest.python_requires:
            console.print(f"  and will pip-install: {', '.join(manifest.python_requires)}")
        console.print("[yellow]Plugins are not sandboxed: approved code runs with your user's privileges.[/]")
        if bot.plugins.is_approved(manifest.name):
            console.print("Already approved (built-in).")
        elif yes or typer.confirm("Approve these permissions?", default=False):
            await bot.plugins.approve(manifest.name)
            console.print("[green]Approved.[/] Enable it with: instax plugin enable " + manifest.name)
        else:
            console.print("Not approved. The plugin stays installed but will not be loaded.")
        await bot.db.close()

    try:
        run(go())
    except InstaXError as exc:
        raise fail(str(exc)) from exc


def _simple_plugin_action(action: str, name: str, config: Path | None, yes: bool = False) -> None:
    from instax.exceptions import PluginApprovalRequired

    bot = _plugin_manager(config)

    async def go() -> None:
        pm = bot.plugins
        try:
            if action == "enable":
                try:
                    order = await pm.enable(name)
                except PluginApprovalRequired:
                    for dep in pm.resolve([name]):
                        if pm.is_approved(dep):
                            continue
                        m = pm.manifest(dep)
                        console.print(f"[bold]{dep}[/] {m.version} requests:")
                        _print_permissions(m.permissions)
                        if not (yes or typer.confirm(f"Approve {dep}?", default=False)):
                            raise fail("not enabled: approval declined") from None
                        await pm.approve(dep)
                    order = await pm.enable(name)
                console.print(f"Enabled: {', '.join(order)}. Restart the bot to load it.")
            elif action == "disable":
                await pm.disable(name)
                console.print(f"Disabled {name}.")
            elif action == "remove":
                await pm.remove(name)
                console.print(f"Removed {name}.")
            elif action == "approve":
                m = pm.manifest(name)
                _print_permissions(m.permissions)
                if yes or typer.confirm(f"Approve {name} {m.version}?", default=False):
                    await pm.approve(name)
                    console.print("Approved.")
            elif action == "update":
                m = await pm.update(name)
                console.print(f"Updated {name} to {m.version}. Approve again with: instax plugin approve {name}")
        finally:
            await bot.db.close()

    try:
        run(go())
    except InstaXError as exc:
        raise fail(str(exc)) from exc


@plugin_app.command("enable")
def plugin_enable(name: str, config: Path | None = ConfigOpt, yes: bool = typer.Option(False, "--yes", "-y")) -> None:
    """Enable a plugin (and its dependencies), asking for approval if needed."""
    _simple_plugin_action("enable", name, config, yes)


@plugin_app.command("disable")
def plugin_disable(name: str, config: Path | None = ConfigOpt) -> None:
    """Disable a plugin."""
    _simple_plugin_action("disable", name, config)


@plugin_app.command("remove")
def plugin_remove(name: str, config: Path | None = ConfigOpt) -> None:
    """Remove an installed plugin."""
    _simple_plugin_action("remove", name, config)


@plugin_app.command("approve")
def plugin_approve(name: str, config: Path | None = ConfigOpt, yes: bool = typer.Option(False, "--yes", "-y")) -> None:
    """Approve a plugin's declared permissions."""
    _simple_plugin_action("approve", name, config, yes)


@plugin_app.command("update")
def plugin_update(name: str, config: Path | None = ConfigOpt) -> None:
    """Re-fetch a plugin from its source (requires re-approval)."""
    _simple_plugin_action("update", name, config)


@plugin_app.command("configure")
def plugin_configure(
    name: str,
    settings: list[str] = typer.Argument(..., help="key=value (value parsed as JSON)"),
    config: Path | None = ConfigOpt,
) -> None:
    """Store plugin settings (validated against the plugin's schema when it loads)."""
    values: dict[str, Any] = {}
    for item in settings:
        key, sep, raw = item.partition("=")
        if not sep:
            raise fail(f"expected key=value, got {item!r}")
        try:
            values[key] = json.loads(raw)
        except json.JSONDecodeError:
            values[key] = raw
    bot = _plugin_manager(config)
    try:
        run(bot.plugins.configure(name, values))
    except InstaXError as exc:
        raise fail(str(exc)) from exc
    console.print(f"Configured {name}: {', '.join(values)}")


@plugin_app.command("create")
def plugin_create(name: str, directory: Path = typer.Option(Path("plugins"), help="Where to create it")) -> None:
    """Scaffold a new plugin package."""
    from instax.plugins.manager import PluginManager

    try:
        path = PluginManager.scaffold(name, directory)
    except InstaXError as exc:
        raise fail(str(exc)) from exc
    console.print(f"Created {path}. Install it with: instax plugin install {path}")


# --------------------------------------------------------------------------- schedule
def _scheduler(config: Path | None) -> Any:
    from instax.scheduler import Scheduler, create_store

    cfg = _config(config)
    sc = cfg.scheduler
    store = create_store(
        sc.storage.backend, sqlite_path=cfg.resolve(sc.storage.path), dsn=os.environ.get(sc.storage.dsn_env)
    )

    def resolver(name: str) -> Any:
        raise InstaXError("tasks only run inside the bot process")

    return Scheduler(store, resolver, timezone=sc.timezone)


@schedule_app.command("list")
def schedule_list(config: Path | None = ConfigOpt) -> None:
    """List scheduled jobs."""
    sched = _scheduler(config)

    async def go() -> list[Any]:
        await sched.setup()
        jobs = await sched.jobs()
        await sched.store.close()
        return jobs

    jobs = run(go())
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(sched.timezone)
    table = Table(
        "Name", "Task", "Owner", "Trigger", "Status", "Priority", f"Next run ({sched.timezone})", "Runs", "Last"
    )
    for j in jobs:
        nxt = datetime.fromtimestamp(j.next_run, tz).strftime("%Y-%m-%d %H:%M") if j.next_run else "-"
        trig = ", ".join(f"{k}={v}" for k, v in j.trigger.items() if v is not None)
        table.add_row(
            j.name,
            j.task,
            j.owner or "-",
            trig,
            j.status,
            str(j.priority),
            nxt,
            str(j.run_count),
            j.last_status or "-",
        )
    console.print(table)


@schedule_app.command("add")
def schedule_add(
    task: str = typer.Argument(..., help="Registered task name"),
    daily: str | None = typer.Option(None, help="HH:MM"),
    weekly: str | None = typer.Option(None, help="mon,fri@HH:MM"),
    monthly: str | None = typer.Option(None, help="DAY@HH:MM (DAY=-1 for last day)"),
    cron: str | None = typer.Option(None, help="5-field cron expression"),
    every: float | None = typer.Option(None, help="Interval in seconds"),
    once: str | None = typer.Option(None, help="ISO datetime (scheduler timezone if naive)"),
    jalali_monthly: str | None = typer.Option(None, help="DAY@HH:MM on the Jalali calendar"),
    name: str | None = typer.Option(None),
    priority: int = typer.Option(0),
    tz: str | None = typer.Option(None, help="IANA timezone (default from config)"),
    kwargs: str = typer.Option("{}", help="JSON object passed to the task"),
    config: Path | None = ConfigOpt,
) -> None:
    """Add a persistent job. The task is resolved by name when the bot runs."""
    sched = _scheduler(config)
    tz_name = tz or sched.timezone
    opts: dict[str, Any] = {"name": name, "priority": priority, "kwargs": json.loads(kwargs)}
    chosen = [x for x in (daily, weekly, monthly, cron, every, once, jalali_monthly) if x is not None]
    if len(chosen) != 1:
        raise fail("give exactly one of --daily/--weekly/--monthly/--cron/--every/--once/--jalali-monthly")
    from instax.scheduler.triggers import (
        CronTrigger,
        DailyTrigger,
        IntervalTrigger,
        JalaliMonthlyTrigger,
        MonthlyTrigger,
        OnceTrigger,
        WeeklyTrigger,
    )

    try:
        if daily:
            trig: Any = DailyTrigger(daily, tz_name)
        elif weekly:
            days, _, at = weekly.partition("@")
            trig = WeeklyTrigger(days.split(","), at, tz_name)
        elif monthly:
            day, _, at = monthly.partition("@")
            trig = MonthlyTrigger(int(day), at, tz_name)
        elif cron:
            trig = CronTrigger(cron, tz_name)
        elif every is not None:
            trig = IntervalTrigger(every)
        elif jalali_monthly:
            day, _, at = jalali_monthly.partition("@")
            trig = JalaliMonthlyTrigger(int(day), at, tz or "Asia/Tehran")
        else:
            from zoneinfo import ZoneInfo

            assert once is not None
            when = datetime.fromisoformat(once)
            trig = OnceTrigger(when if when.tzinfo else when.replace(tzinfo=ZoneInfo(tz_name)))

        async def go() -> Any:
            await sched.setup()
            job = await sched.add_job(task, trig, **opts)
            await sched.store.close()
            return job

        job = run(go())
    except (InstaXError, ValueError) as exc:
        raise fail(str(exc)) from exc
    nxt = datetime.fromtimestamp(job.next_run, timezone.utc).isoformat() if job.next_run else "never"
    console.print(f"Added job [bold]{job.name}[/] -> {task}, next run {nxt}")


def _job_action(action: str, name: str, config: Path | None) -> None:
    sched = _scheduler(config)

    async def go() -> None:
        await sched.setup()
        try:
            await getattr(sched, action)(name)
        finally:
            await sched.store.close()

    try:
        run(go())
    except InstaXError as exc:
        raise fail(str(exc)) from exc
    console.print(f"{action}: {name}")


@schedule_app.command("pause")
def schedule_pause(name: str, config: Path | None = ConfigOpt) -> None:
    """Pause a job."""
    _job_action("pause", name, config)


@schedule_app.command("resume")
def schedule_resume(name: str, config: Path | None = ConfigOpt) -> None:
    """Resume a paused job."""
    _job_action("resume", name, config)


@schedule_app.command("remove")
def schedule_remove(name: str, config: Path | None = ConfigOpt) -> None:
    """Delete a job."""
    _job_action("remove", name, config)


@schedule_app.command("run-now")
def schedule_run_now(name: str, config: Path | None = ConfigOpt) -> None:
    """Mark a job due now (the running bot picks it up)."""
    _job_action("run_now", name, config)


@schedule_app.command("history")
def schedule_history(name: str | None = typer.Argument(None), limit: int = 20, config: Path | None = ConfigOpt) -> None:
    """Show recent job runs."""
    sched = _scheduler(config)

    async def go() -> list[Any]:
        await sched.setup()
        rows = await sched.history(name, limit)
        await sched.store.close()
        return rows

    table = Table("Job", "Attempt", "Status", "Started (UTC)", "Duration", "Error")
    for r in run(go()):
        table.add_row(
            r.job_id,
            str(r.attempt),
            r.status,
            datetime.fromtimestamp(r.started_at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            f"{r.duration:.2f}s" if r.duration else "-",
            (r.error or "")[:60],
        )
    console.print(table)


# --------------------------------------------------------------------------- review
@review_app.command("list")
def review_list(config: Path | None = ConfigOpt, status_: str = typer.Option("pending", "--status")) -> None:
    """List review items."""
    from instax.review import ReviewQueue
    from instax.storage import SQLiteDatabase

    cfg = _config(config)

    async def go() -> list[Any]:
        async with SQLiteDatabase(cfg.resolve(cfg.bot.data_dir) / f"{cfg.instagram.profile}.db") as db:
            return await ReviewQueue(db).list(status_ if status_ != "all" else None)

    table = Table("ID", "Kind", "Who/Target", "Text", "Source", "Status")
    for i in run(go()):
        table.add_row(
            i.id,
            i.kind,
            str(i.payload.get("username") or i.target),
            str(i.payload.get("text", ""))[:80],
            i.source or "-",
            i.status,
        )
    console.print(table)


def _review_decision(item_id: str, approve: bool, text: str | None, config: Path | None, bot_file: Path | None) -> None:
    bot = load_bot(config, bot_file, login=approve)

    async def go() -> Any:
        await bot.db.open()
        try:
            if approve:
                if text:
                    await bot.review.edit(item_id, text=text)
                await bot.instagram.login()
                return await bot.review.approve(item_id, by="cli")
            return await bot.review.reject(item_id, by="cli")
        finally:
            await bot.client.close()
            await bot.db.close()

    try:
        item = run(go())
    except InstaXError as exc:
        raise fail(str(exc)) from exc
    console.print(f"{item.id}: {item.status}" + (f" ({item.error})" if item.error else ""))


@review_app.command("approve")
def review_approve(
    item_id: str,
    text: str | None = typer.Option(None, help="Replace the reply text"),
    config: Path | None = ConfigOpt,
    bot_file: Path | None = BotFileOpt,
) -> None:
    """Approve an item and execute it (logs in to Instagram)."""
    _review_decision(item_id, True, text, config, bot_file)


@review_app.command("reject")
def review_reject(item_id: str, config: Path | None = ConfigOpt, bot_file: Path | None = BotFileOpt) -> None:
    """Reject an item."""
    _review_decision(item_id, False, None, config, bot_file)


# --------------------------------------------------------------------------- logs
@app.command()
def logs(
    config: Path | None = ConfigOpt,
    lines: int = typer.Option(50, "-n"),
    audit: bool = typer.Option(False, help="Show the audit log instead"),
    follow: bool = typer.Option(False, "-f", help="Keep printing new lines"),
) -> None:
    """Show the bot log (or the audit log)."""
    cfg = _config(config)
    path = cfg.resolve(cfg.logging.audit_file if audit else (cfg.logging.file or "logs/instax.log"))
    if not path.exists():
        raise fail(f"{path} does not exist yet")
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh.readlines()[-lines:]:
            console.print(line.rstrip("\n"), markup=False, highlight=False)
        while follow:
            line = fh.readline()
            if line:
                console.print(line.rstrip("\n"), markup=False, highlight=False)
            else:
                time.sleep(0.5)


# --------------------------------------------------------------------------- doctor
@app.command()
def doctor(config: Path | None = ConfigOpt) -> None:
    """Check environment, dependencies, credentials, session, config, database and plugins."""
    results: list[tuple[str, str, str]] = []

    def add(check: str, ok: bool | None, detail: str) -> None:
        results.append((check, "ok" if ok else ("warn" if ok is None else "FAIL"), detail))

    add("python", sys.version_info >= (3, 10), f"{platform.python_version()} ({sys.executable})")
    add("instax", True, __version__)
    for dist, required in (
        ("instagrapi", True),
        ("pydantic", True),
        ("typer", True),
        ("rich", True),
        ("httpx", True),
        ("packaging", True),
        ("PyYAML", True),
        ("Pillow", False),
        ("keyring", False),
        ("jdatetime", False),
        ("asyncpg", False),
        ("plyer", False),
        ("moviepy", False),
    ):
        try:
            add(f"dep {dist}", True, importlib.metadata.version(dist))
        except importlib.metadata.PackageNotFoundError:
            hint = {"moviepy": "needed only to auto-generate video thumbnails (or pass thumbnail=...)"}.get(
                dist, "optional extra"
            )
            add(f"dep {dist}", False if required else None, "missing" if required else f"not installed ({hint})")

    cfg: InstaXConfig | None = None
    try:
        cfg = load_config(config)
        src = config or os.environ.get("INSTAX_CONFIG") or ("instax.yaml" if Path("instax.yaml").exists() else None)
        add("config", True, f"{src or 'defaults (no instax.yaml found)'} is valid, contains no inline secrets")
    except InstaXError as exc:
        add("config", False, str(exc).splitlines()[0])

    if cfg is not None:
        from instax.client import keyring_available, load_credentials
        from instax.client.session import SessionStore
        from instax.scheduler.triggers import get_tz

        prof = cfg.instagram.profile_config()
        creds = load_credentials(prof.env_prefix, required=False)
        add(
            "credentials",
            True if creds else None,
            f"{prof.env_prefix}USERNAME/PASSWORD found (source: {creds.source})"
            if creds
            else f"{prof.env_prefix}USERNAME/{prof.env_prefix}PASSWORD not set (a saved session can still work)",
        )
        add(
            "keyring",
            True if keyring_available() else None,
            "available" if keyring_available() else "not installed (pip install 'instax[keyring]')",
        )
        info = SessionStore(cfg.resolve(prof.session_file)).info()
        if not info["exists"]:
            add(
                "session",
                None if creds else False,
                f"no session yet at {info['path']} (created on first login)"
                if creds
                else f"no session at {info['path']} and no credentials: the bot cannot log in until "
                f"{prof.env_prefix}USERNAME and {prof.env_prefix}PASSWORD are set",
            )
        elif "error" in info:
            add("session", False, info["error"])
        else:
            add(
                "session",
                info["secure"],
                f"{info['path']} mode {info['mode']}" + ("" if info["secure"] else " (should be 0600: chmod 600)"),
            )
        data_dir = cfg.resolve(cfg.bot.data_dir)
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            probe = data_dir / ".doctor"
            probe.write_text("x")
            probe.unlink()
            add("data dir", True, f"{data_dir} writable")
        except OSError as exc:
            add("data dir", False, f"{data_dir}: {exc}")
        for label, db_path in (
            ("app db", data_dir / f"{cfg.instagram.profile}.db"),
            ("scheduler db", cfg.resolve(cfg.scheduler.storage.path)),
        ):
            if cfg.scheduler.storage.backend == "postgres" and label == "scheduler db":
                dsn = os.environ.get(cfg.scheduler.storage.dsn_env)
                add(
                    label,
                    bool(dsn),
                    f"postgres DSN in ${cfg.scheduler.storage.dsn_env}"
                    if dsn
                    else f"${cfg.scheduler.storage.dsn_env} not set",
                )
                continue
            if not db_path.exists():
                add(label, None, f"{db_path} not created yet (created on first start)")
                continue
            try:
                with contextlib.closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
                    res = conn.execute("PRAGMA integrity_check").fetchone()[0]
                add(label, res == "ok", f"{db_path}: integrity {res}")
            except sqlite3.Error as exc:
                add(label, False, f"{db_path}: {exc}")
        try:
            get_tz(cfg.scheduler.timezone)
            add("timezone", True, cfg.scheduler.timezone)
        except InstaXError as exc:
            add("timezone", False, str(exc))
        try:
            bot = _plugin_manager(config)
            for name in bot.plugins.state["enabled"]:
                if not bot.plugins.is_installed(name):
                    add(f"plugin {name}", False, "enabled but not installed")
                elif not bot.plugins.is_approved(name):
                    add(f"plugin {name}", False, "enabled but permissions not approved")
                else:
                    add(f"plugin {name}", True, f"{bot.plugins.manifest(name).version}, approved")
            try:
                bot.plugins.resolve(list(bot.plugins.state["enabled"]))
                add("plugin dependencies", True, "resolvable")
            except InstaXError as exc:
                add("plugin dependencies", False, str(exc))
        except Exception as exc:
            add("plugins", False, str(exc))
        if cfg.instagram.dry_run:
            add("dry run", None, "instagram.dry_run is on: nothing will be published or sent")

    table = Table("Check", "Result", "Details")
    colors = {"ok": "green", "warn": "yellow", "FAIL": "red"}
    for check, state, detail in results:
        table.add_row(escape(check), f"[{colors[state]}]{state}[/]", escape(detail))
    console.print(table)
    console.print("Note: instagrapi uses Instagram's private API; doctor cannot verify that a login will succeed.")
    if any(s == "FAIL" for _, s, _ in results):
        raise typer.Exit(1)


@app.command()
def version() -> None:
    """Print the InstaX and instagrapi versions."""
    try:
        ig = importlib.metadata.version("instagrapi")
    except importlib.metadata.PackageNotFoundError:
        ig = "not installed"
    console.print(f"instax {__version__} (instagrapi {ig})")


# --------------------------------------------------------------------------- auth (OS keyring)
@auth_app.command("store")
def auth_store(
    username: str = typer.Argument(..., help="Instagram username"),
    totp: bool = typer.Option(False, "--totp", help="Also store an authenticator (TOTP) seed for 2FA"),
) -> None:
    """Save the password (and optional TOTP seed) in the OS keyring instead of an env var.

    Then set only INSTAX_USERNAME; InstaX reads the password from the keyring at login.
    """
    from instax.client import store_in_keyring

    password = typer.prompt("Password", hide_input=True, confirmation_prompt=True)
    seed = typer.prompt("TOTP seed", hide_input=True) if totp else None
    try:
        store_in_keyring(username.lstrip("@"), password, seed)
    except InstaXError as exc:
        raise fail(str(exc)) from exc
    console.print(f"[green]Stored credentials for {username.lstrip('@')} in the OS keyring (service 'instax').[/]")


@auth_app.command("forget")
def auth_forget(username: str = typer.Argument(..., help="Instagram username")) -> None:
    """Remove stored keyring credentials for a username."""
    from instax.client import forget_keyring

    try:
        removed = forget_keyring(username.lstrip("@"))
    except InstaXError as exc:
        raise fail(str(exc)) from exc
    console.print(f"Removed {removed} keyring entr{'y' if removed == 1 else 'ies'} for {username.lstrip('@')}.")


def main() -> None:
    """Console entry point: InstaX errors are shown as one clear message, not a traceback."""
    try:
        app()
    except InstaXError as exc:
        err.print(f"[red]Error:[/] {exc}")
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        err.print("[yellow]Interrupted[/]")
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
