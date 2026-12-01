from __future__ import annotations

import asyncio

import pytest

from instax import Bot
from instax.commands import from_users, private_only
from instax.events import EventBus
from instax.exceptions import BotError
from instax.messaging import IncomingMessage
from instax.models import DirectMessageItem, DirectThreadItem, UserSummary
from tests.helpers import make_bot


def incoming(text, username="owner", group=False):
    user = UserSummary(pk="55", username=username)
    thread = DirectThreadItem(id="900", pk="900", is_group=group, users=[user])
    msg = DirectMessageItem(id="1", thread_id="900", user_id="55", text=text, timestamp=None)
    return IncomingMessage(msg, thread, user)


async def test_event_bus_priorities_filters_wildcards_isolation():
    bus = EventBus()
    order = []

    async def low(data):
        order.append("low")

    async def high(data):
        order.append("high")

    async def broken(data):
        raise RuntimeError("boom")

    async def any_publish(data, event):
        order.append(event.name)

    errors = []

    async def on_error(data):
        errors.append(data["event"])

    bus.on("x", low, priority=0)
    bus.on("x", high, priority=10)
    bus.on("x", broken, priority=5)
    bus.on("publish.*", any_publish)
    bus.on("error", on_error)
    bus.on("y", low, filter=lambda d: d == "keep")
    await bus.emit("x", 1)
    assert order == ["high", "low"] and errors == ["x"]
    await bus.emit("publish.progress", {})
    assert order[-1] == "publish.progress"
    order.clear()
    await bus.emit("y", "drop")
    await bus.emit("y", "keep")
    assert order == ["low"]


async def test_event_once_and_wait_for():
    bus = EventBus()
    hits = []

    async def h():
        hits.append(1)

    bus.on("ready", h, once=True)
    waiter = asyncio.create_task(bus.wait_for("ready", timeout=1))
    await asyncio.sleep(0)
    await bus.emit("ready")
    await bus.emit("ready")
    assert hits == [1]
    assert (await waiter) is None


async def test_spec_example_profile_command(tmp_path):
    fake, bot = make_bot(tmp_path)
    ready = []

    @bot.event
    async def on_ready():
        ready.append(True)

    @bot.command("profile")
    async def profile(ctx):
        user = await ctx.instagram.account_info()
        await ctx.reply(f"{user.username} ({user.full_name})")

    await bot.start()
    assert ready == [True]
    ctx = await bot.invoke("profile")
    assert ctx.replies == ["fake_account (Fake Account)"]
    await bot.stop()


async def test_dm_commands_access_and_args(tmp_path):
    fake, bot = make_bot(tmp_path)

    @bot.command("add", aliases=["plus"])
    async def add(ctx, a: int, b: int = 1):
        await ctx.reply(str(a + b))

    @bot.command("echo", filters=[private_only])
    async def echo(ctx, *words: str):
        await ctx.reply(" ".join(words))

    await bot.start()
    await bot.handle_message(incoming("!plus 2 3"))
    assert fake.calls[-1][0] == "direct_answer" and fake.calls[-1][1][1] == "5"
    sent_before = fake.called("direct_answer")
    await bot.handle_message(incoming("!add 2", username="stranger"))
    assert fake.called("direct_answer") == sent_before, "non-owners are ignored by default"
    ctx = await bot.invoke("add x")
    assert "must be int" in ctx.replies[0]
    ctx = await bot.invoke("echo 'a b' c")
    assert ctx.replies == ["a b c"]
    denied = []

    @bot.listen("command_denied")
    async def d(data):
        denied.append(data["name"])

    await bot.handle_message(incoming("!echo hi", group=True))
    assert denied == ["echo"]
    ctx = await bot.invoke("nope")
    assert ctx.replies == ["Unknown command: nope"]
    await bot.stop()


async def test_middleware_and_custom_filter(tmp_path):
    fake, bot = make_bot(tmp_path, bot={"command_access": "anyone"})
    trail = []

    @bot.use
    async def first(ctx, call_next):
        trail.append("before")
        result = await call_next()
        trail.append("after")
        return result

    @bot.use
    async def block_bob(ctx, call_next):
        if ctx.author == "bob":
            await ctx.reply("no")
            return None
        return await call_next()

    @bot.command("vip", filters=from_users("alice") | from_users("carol"))
    async def vip(ctx):
        await ctx.reply("welcome")

    await bot.start()
    ctx = await bot.invoke("vip", author="alice", source="local")
    assert ctx.replies == ["welcome"] and trail == ["before", "after"]
    ctx = await bot.invoke("vip", author="bob")
    assert ctx.replies == ["no"]
    ctx = await bot.invoke("vip", author="dave")
    assert ctx.replies == []
    await bot.stop()


async def test_tasks_and_background(tmp_path):
    fake, bot = make_bot(tmp_path)
    runs = []

    @bot.task
    async def publish_daily_post():
        runs.append("task")
        return "ok"

    @bot.task(name="with_bot")
    async def wb(bot, x=1):
        return bot.name, x

    @bot.background(interval=0.02)
    async def tick():
        runs.append("tick")

    await bot.start()
    assert await bot.tasks.run("publish_daily_post") == "ok"
    assert await bot.tasks.run("with_bot", x=5) == ("testbot", 5)
    await asyncio.sleep(0.07)
    await bot.stop()
    assert runs.count("tick") >= 2
    assert not bot.background_tasks["tick"].running


async def test_background_errors_isolated(tmp_path):
    fake, bot = make_bot(tmp_path)
    calls = []

    @bot.background(interval=0.01)
    async def flaky():
        calls.append(1)
        raise RuntimeError("x")

    await bot.start()
    await asyncio.sleep(0.05)
    await bot.stop()
    assert len(calls) >= 2 and bot.background_tasks["flaky"].failures >= 2


async def test_dm_poller_integration(tmp_path):
    fake, bot = make_bot(tmp_path, instagram={"dm_polling": {"enabled": True, "interval": 15}})

    @bot.command("ping")
    async def ping(ctx):
        await ctx.reply("pong")

    await bot.start()
    await asyncio.sleep(0.05)  # first poll: baseline
    fake.add_incoming_dm("owner", "!ping")
    await bot._poller.poll_once()
    assert fake.calls[-1][0] == "direct_answer" and fake.calls[-1][1][1] == "pong"
    await bot.stop()


async def test_multiple_independent_bots(tmp_path):
    f1, b1 = make_bot(tmp_path / "one")
    f2, b2 = make_bot(tmp_path / "two")

    @b1.command("who")
    async def who(ctx):
        await ctx.reply("one")

    assert "who" in b1.commands and "who" not in b2.commands
    await asyncio.gather(b1.start(), b2.start())
    assert (await b1.invoke("who")).replies == ["one"]
    assert (await b2.invoke("who")).replies == ["Unknown command: who"]
    await asyncio.gather(b1.stop(), b2.stop())


def test_decorator_validation(tmp_path):
    _, bot = make_bot(tmp_path)
    with pytest.raises(BotError):

        @bot.event
        async def ready():
            pass

    with pytest.raises(TypeError):

        @bot.command("sync")
        def sync_cmd(ctx):
            pass


def test_bot_accepts_config_path(tmp_path):
    p = tmp_path / "instax.yaml"
    p.write_text("bot:\n  name: fromfile\nlogging:\n  file: null\n")
    bot = Bot(p, configure_logging=False)
    assert bot.name == "fromfile"
