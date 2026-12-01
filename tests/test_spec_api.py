"""The exact developer-facing API from the specification, exercised end to end on the fake client."""

from __future__ import annotations

import asyncio
import threading

import pytest
import yaml

from instax.exceptions import AlgorithmError, PluginApprovalRequired, PluginPermissionError, TaskNotRegisteredError
from instax.scheduler import Scheduler, SQLiteJobStore
from tests.helpers import bot_config, make_bot, make_jpeg
from tests.test_scheduler import Clock, drain

SPEC_YAML = """
bot:
  name: "My Instagram Bot"
  timezone: "Asia/Tehran"
instagram:
  session_file: "sessions/account.json"
scheduler:
  enabled: true
  storage: "sqlite"
plugins:
  directory: "plugins"
  auto_load: true
logging:
  level: "INFO"
  file: "logs/instax.log"
"""


async def wait_until(pred, timeout=3.0):
    for _ in range(int(timeout / 0.02)):
        if pred():
            return True
        await asyncio.sleep(0.02)
    return pred()


# --------------------------------------------------------------------------- config
def test_spec_config_example_loads(tmp_path):
    from instax.config import load_config

    path = tmp_path / "instax.yaml"
    path.write_text(SPEC_YAML)
    cfg = load_config(path)
    assert cfg.bot.name == "My Instagram Bot"
    assert cfg.bot.timezone == "Asia/Tehran"
    assert cfg.scheduler.timezone == "Asia/Tehran"  # inherited from bot.timezone
    assert cfg.timezone == "Asia/Tehran"
    assert cfg.scheduler.storage.backend == "sqlite"
    assert cfg.plugins.auto_load is True
    assert cfg.resolve(cfg.instagram.session_file) == tmp_path / "sessions/account.json"
    assert cfg.logging.file == "logs/instax.log"


def test_config_timezone_precedence_and_validation():
    from instax.config import config_from_dict
    from instax.exceptions import ConfigError

    cfg = config_from_dict({"bot": {"timezone": "Asia/Tehran"}, "scheduler": {"timezone": "Europe/Berlin"}})
    assert cfg.scheduler.timezone == "Europe/Berlin"
    assert config_from_dict({}).scheduler.timezone == "UTC"
    assert config_from_dict({"scheduler": {"storage": "postgres"}}).scheduler.storage.backend == "postgres"
    with pytest.raises(ConfigError):
        config_from_dict({"bot": {"timezone": "Mars/Olympus"}})
    with pytest.raises(ConfigError):
        config_from_dict({"scheduler": {"storage": "mongodb"}})


def test_config_yaml_roundtrip_still_rejects_secrets(tmp_path):
    from instax.config import load_config
    from instax.exceptions import ConfigError

    data = yaml.safe_load(SPEC_YAML)
    data["instagram"]["password"] = "hunter2"
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ConfigError, match=r"instagram\.password"):
        load_config(path)


async def test_auto_load_false_defers_plugins(tmp_path):
    _fake, bot = make_bot(tmp_path, plugins={"enabled": ["analytics"], "auto_load": False})
    await bot.start()
    assert "analytics" not in bot.plugins.loaded
    await bot.plugins.enable("analytics")
    assert "analytics" in bot.plugins.loaded
    await bot.stop()


# --------------------------------------------------------------------------- scheduler: string and callable tasks
async def test_scheduler_daily_with_task_name_and_callable(tmp_path):
    _fake, bot = make_bot(tmp_path)
    calls: list[str] = []

    @bot.task
    async def publish_daily_post():
        calls.append("named")

    async def publish():
        calls.append("callable")

    by_name = bot.scheduler.daily(time="18:00", task="publish_daily_post")
    by_func = bot.scheduler.daily(time="18:00", task=publish)
    assert by_name.task == "publish_daily_post"
    assert by_func.task.endswith("test_scheduler_daily_with_task_name_and_callable.<locals>.publish")
    assert by_name.name != by_func.name
    await bot.start()
    await bot.scheduler.run_now(by_name.name)
    await bot.scheduler.run_now(by_func.name)
    assert await wait_until(lambda: sorted(calls) == ["callable", "named"])
    history = await bot.scheduler.history(by_func.name)
    assert history and history[0].status == "success"
    await bot.stop()


async def test_callable_job_survives_restart_when_redeclared(tmp_path):
    ran: list[int] = []

    async def snapshot():
        ran.append(1)

    clock = Clock()
    s1 = Scheduler(SQLiteJobStore(tmp_path / "jobs.db"), lambda n: (_ for _ in ()).throw(KeyError(n)), clock=clock)
    s1.every(60, task=snapshot, name="snap")
    await s1.setup()
    await s1.stop()

    # "restart": a new scheduler on the same database; the code declares the job again.
    s2 = Scheduler(SQLiteJobStore(tmp_path / "jobs.db"), lambda n: (_ for _ in ()).throw(KeyError(n)), clock=clock)
    s2.every(60, task=snapshot, name="snap")
    await s2.setup()
    clock.advance(61)
    assert await s2.tick() == 1
    await drain(s2)
    assert ran == [1]
    assert (await s2.get("snap")).run_count == 1
    await s2.stop()


async def test_unknown_callable_after_restart_fails_cleanly(tmp_path):
    async def gone():
        return None

    clock = Clock()
    s1 = Scheduler(SQLiteJobStore(tmp_path / "jobs.db"), lambda n: (_ for _ in ()).throw(KeyError(n)), clock=clock)
    s1.every(60, task=gone, name="gone")
    await s1.setup()
    await s1.stop()

    def resolver(name):
        raise TaskNotRegisteredError(name)

    s2 = Scheduler(SQLiteJobStore(tmp_path / "jobs.db"), resolver, clock=clock)
    await s2.setup()
    clock.advance(61)
    await s2.tick()
    await drain(s2)
    run = (await s2.history("gone"))[0]
    assert run.status == "failed" and "TaskNotRegisteredError" in (run.error or "")
    await s2.stop()


async def test_sync_callable_runs_off_the_event_loop(tmp_path):
    loop_thread = threading.get_ident()
    seen: list[int] = []

    def blocking_job():
        seen.append(threading.get_ident())

    clock = Clock()
    s = Scheduler(SQLiteJobStore(tmp_path / "jobs.db"), lambda n: None, clock=clock)
    s.once("2026-12-01T10:00:30+00:00", task=blocking_job, name="sync")
    await s.setup()
    clock.advance(31)
    await s.tick()
    await drain(s)
    assert seen and seen[0] != loop_thread
    await s.stop()


def test_scheduler_rejects_bad_task_refs(tmp_path):
    from instax.exceptions import SchedulerError

    s = Scheduler(SQLiteJobStore(tmp_path / "jobs.db"), lambda n: None)
    with pytest.raises(SchedulerError):
        s.daily(time="18:00", task="")
    with pytest.raises(SchedulerError):
        s.daily(time="18:00", task=42)  # type: ignore[arg-type]
    job = s.recurring(30, task="x")
    assert job.trigger["kind"] == "interval"


# --------------------------------------------------------------------------- bot.task(every=...)
async def test_bot_task_every_runs_in_background(tmp_path):
    _fake, bot = make_bot(tmp_path)
    ticks: list[int] = []

    @bot.task(every=0.05)
    async def heartbeat():
        ticks.append(1)
        return len(ticks)

    assert "heartbeat" in bot.tasks and "heartbeat" in bot.background_tasks
    await bot.start()
    assert await wait_until(lambda: len(ticks) >= 2)
    assert await bot.run_task("heartbeat") >= 3
    await bot.stop()


# --------------------------------------------------------------------------- plugins in code (spec Plugin example)
def make_publisher_plugin(photo_path):
    from instax.plugins import Plugin

    class MyPublisher(Plugin):
        name = "my_publisher"
        version = "1.0.0"
        permissions = ("media.publish", "media.read", "scheduler")
        events: list[str] = []

        async def on_load(self):
            self.events.append("load")
            self.job = self.bot.scheduler.daily(time="18:00", task=self.publish)

        async def on_ready(self):
            self.events.append("ready")

        async def publish(self):
            result = await self.bot.instagram.publish_photo(path=photo_path, caption="Daily post #instax")
            self.events.append(f"published:{result.kind}")
            return result.media_pk

    return MyPublisher


async def test_plugin_defined_in_code_needs_approval(tmp_path):
    _fake, bot = make_bot(tmp_path)
    cls = make_publisher_plugin(make_jpeg(tmp_path / "p.jpg"))
    manifest = bot.plugins.register(cls)
    assert manifest.permissions == ["media.publish", "media.read", "scheduler"]
    assert "my_publisher" in [p.name for p in bot.plugins.list_plugins()]
    with pytest.raises(PluginApprovalRequired):
        await bot.plugins.enable("my_publisher")
    await bot.plugins.approve("my_publisher")
    assert bot.plugins.info("my_publisher").approved
    await bot.stop()


async def test_plugin_schedules_its_own_method_and_publishes(tmp_path):
    fake, bot = make_bot(tmp_path)
    cls = make_publisher_plugin(make_jpeg(tmp_path / "p.jpg"))
    bot.plugins.register(cls, approve=True, enable=True)
    await bot.start()
    plugin = bot.plugins.loaded["my_publisher"]
    assert plugin.events[:2] == ["load", "ready"]
    job = await bot.scheduler.get(plugin.job.name)
    assert job.task == "my_publisher.publish" and job.owner == "my_publisher"
    await bot.scheduler.run_now(job.name)
    assert await wait_until(lambda: "published:photo" in plugin.events)
    assert fake.called("photo_upload") == 1

    # unloading the plugin forgets its callable: a later run cannot execute unloaded code
    await bot.plugins.disable("my_publisher")
    assert "my_publisher.publish" not in bot.scheduler._callables
    await bot.stop()


async def test_plugin_bot_view_is_permission_checked(tmp_path):
    from instax.plugins import Plugin

    class NoPerms(Plugin):
        name = "no_perms"
        version = "0.1.0"
        permissions = ()

        async def on_load(self):
            self.errors_seen = []
            for attempt in (lambda: self.bot.scheduler, lambda: self.bot.instagram.publish_photo):
                try:
                    attempt()
                except PluginPermissionError as exc:
                    self.errors_seen.append(str(exc))

    _fake, bot = make_bot(tmp_path)
    bot.plugins.register(NoPerms, approve=True, enable=True)
    await bot.start()
    assert len(bot.plugins.loaded["no_perms"].errors_seen) == 2
    await bot.stop()


async def test_changed_inline_plugin_code_needs_new_approval(tmp_path):
    from instax.plugins import Plugin

    _fake, bot = make_bot(tmp_path)

    class First(Plugin):
        name = "inline_x"
        version = "1.0.0"

    bot.plugins.register(First, approve=True)
    assert bot.plugins.is_approved("inline_x")
    bot.plugins.inline.pop("inline_x")

    class Second(Plugin):  # same name/version, different code
        name = "inline_x"
        version = "1.0.0"

        async def on_load(self):
            raise RuntimeError("different code")

    bot.plugins.register(Second)
    assert not bot.plugins.is_approved("inline_x")
    await bot.db.close()


async def test_builtin_install_and_enable_as_in_spec(tmp_path):
    _fake, bot = make_bot(tmp_path)
    await bot.plugins.install("analytics")
    await bot.plugins.enable("analytics")
    await bot.start()
    assert "analytics" in bot.plugins.loaded
    ctx = await bot.invoke("stats")
    assert ctx is not None and ctx.replies
    await bot.stop()


# --------------------------------------------------------------------------- algorithms (spec example)
async def test_spec_algorithm_example(tmp_path):
    from instax import Algorithm

    fake, bot = make_bot(tmp_path)
    fake.add_media("low", like_count=3)
    best = fake.add_media("high", like_count=99)

    class TopPost(Algorithm):
        async def execute(self, context):
            media = await context.instagram.get_recent_media()
            top = max(media, key=lambda m: m.like_count)
            context.logger.info("top post %s with %d likes", top.id, top.like_count)
            return top.id

    bot.algorithms.register(TopPost)
    await bot.start()
    result = await bot.algorithms.run("TopPost")
    assert result.status == "ok"
    assert result.output == str(best.id)
    await bot.stop()


async def test_algorithms_cannot_message_people_directly(tmp_path):
    from instax import Algorithm

    _fake, bot = make_bot(tmp_path)

    class Spammy(Algorithm):
        async def execute(self, context):
            await context.instagram.send_to_user("someone", "hi")

    bot.algorithms.register(Spammy)
    await bot.start()
    result = await bot.algorithms.run("Spammy")
    assert result.status == "error" and "suggest_dm_reply" in (result.error or "")
    with pytest.raises(AlgorithmError):
        from instax.algorithms import AlgorithmInstagram

        AlgorithmInstagram(bot.instagram).dry_run = True
    await bot.stop()


def test_bot_config_helper_is_valid(tmp_path):
    from instax.config import config_from_dict

    assert config_from_dict(bot_config(tmp_path)).bot.name == "testbot"
