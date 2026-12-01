"""Run every example script against the in-memory fake client (no Instagram account, no network).

Each example is executed with ``runpy`` (so its ``if __name__ == "__main__"`` block does
not run), its Bot is switched to :func:`instax.testing.use_fake_client`, started, used
the way the example intends, and stopped.
"""

from __future__ import annotations

import asyncio
import logging
import runpy
from pathlib import Path

import pytest

from instax import Bot
from instax.testing import FakeInstagrapi, use_fake_client
from tests.helpers import make_jpeg

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@pytest.fixture
def in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("INSTAX_CONFIG", raising=False)
    yield tmp_path
    # examples configure logging to a file inside tmp_path; detach it again
    root = logging.getLogger("instax")
    for h in list(root.handlers):
        if isinstance(h, logging.FileHandler):
            root.removeHandler(h)
            h.close()


def load(name: str) -> dict:
    return runpy.run_path(str(EXAMPLES / name), run_name="instax_example")


async def wait_until(pred, timeout=3.0):
    for _ in range(int(timeout / 0.02)):
        if await pred():
            return True
        await asyncio.sleep(0.02)
    return await pred()


async def test_basic_bot_example(in_tmp):
    ns = load("basic_bot.py")
    bot: Bot = ns["bot"]
    fake = use_fake_client(bot, FakeInstagrapi(username="your_username"))
    fake.add_media("first post", like_count=10)
    await bot.start()
    ctx = await bot.invoke("profile")
    assert ctx is not None and ctx.replies and ctx.replies[0].startswith("@your_username")
    ctx = await bot.invoke("recent 2", author="your_username")
    assert ctx is not None and "likes" in ctx.replies[0]
    # DM commands are limited to the configured owners: a stranger gets nothing
    ctx = await bot.invoke("!recent 2", source="dm", author="stranger")
    assert ctx is not None and ctx.replies == []
    await bot.stop()


async def test_scheduled_publisher_example(in_tmp):
    (in_tmp / "media").mkdir()
    make_jpeg(in_tmp / "media" / "daily.jpg")
    ns = load("scheduled_publisher.py")
    bot: Bot = ns["bot"]
    fake = use_fake_client(bot)
    await bot.start()
    jobs = {j.task for j in await bot.scheduler.jobs()}
    assert jobs == {"publish_daily_post"}
    daily = next(j for j in await bot.scheduler.jobs() if j.name.startswith("publish_daily_post@daily"))
    assert "Asia/Tehran" in daily.name
    await bot.scheduler.run_now(daily.name)

    async def published():
        return fake.called("photo_upload") == 1

    assert await wait_until(published)
    history = await bot.instagram.publish_history()
    assert history[0]["status"] == "published"
    assert "#" in fake.medias[-1].caption_text
    await bot.stop()


async def test_algorithm_example_queues_review_only(in_tmp):
    ns = load("algorithm_example.py")
    bot: Bot = ns["bot"]
    fake = use_fake_client(bot)
    post = fake.add_media("New print #art", like_count=5)
    fake.add_comment(post.id, "alice", "Is this available in A3?")
    await bot.start()

    async def queued():
        return await bot.review.count() == 1

    assert await wait_until(queued)
    item = (await bot.review.list())[0]
    assert item.kind == "comment_reply"
    assert fake.called("media_comment") == 0  # nothing posted without approval
    await bot.stop()


async def test_multi_account_example_isolated(in_tmp):
    ns = load("multi_account.py")
    brand: Bot = ns["brand"]
    personal: Bot = ns["personal"]
    use_fake_client(brand, FakeInstagrapi(username="brand"))
    use_fake_client(personal, FakeInstagrapi(username="personal"))
    assert brand.db.path != personal.db.path
    assert brand.plugins.state_path != personal.plugins.state_path
    await asyncio.gather(brand.start(), personal.start())
    assert (await brand.invoke("who")).replies == ["brand account bot"]
    assert (await personal.invoke("who")).replies == ["personal account bot"]
    assert (await brand.instagram.account_info()).username == "brand"
    assert (await personal.instagram.account_info()).username == "personal"
    await asyncio.gather(brand.stop(), personal.stop())


async def test_spec_quickstart_example(in_tmp):
    ns = load("spec_quickstart.py")
    bot: Bot = ns["bot"]
    fake = use_fake_client(bot)
    (in_tmp / "media").mkdir()
    make_jpeg(in_tmp / "media" / "daily.jpg")
    await bot.start()
    assert "analytics" in bot.plugins.loaded
    ctx = await bot.invoke("profile")
    assert ctx.replies and fake.username in ctx.replies[0]
    job = await bot.scheduler.get(ns["daily_job"].name)
    await bot.scheduler.run_now(job.name)

    async def published():
        return fake.called("photo_upload") == 1

    assert await wait_until(published)
    result = await bot.algorithms.run("EngagementAlgorithm")
    assert result.status == "ok"
    await bot.stop()


def test_use_fake_client_refuses_running_bot(in_tmp):
    ns = load("basic_bot.py")
    bot: Bot = ns["bot"]
    bot.started = True
    with pytest.raises(RuntimeError):
        use_fake_client(bot)
    bot.started = False


def test_spec_quickstart_offline_cli(tmp_path):
    """`python examples/spec_quickstart.py --offline` works in a fresh directory without an account."""
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if not k.startswith("INSTAX_")}
    proc = subprocess.run(
        [sys.executable, str(EXAMPLES / "spec_quickstart.py"), "--offline"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert proc.returncode == 0, proc.stderr
    assert "@fake_account" in proc.stdout
    assert "high engagement: [" in proc.stdout
