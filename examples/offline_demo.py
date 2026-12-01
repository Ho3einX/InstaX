"""Runs end to end WITHOUT an Instagram account, using the in-memory fake client.

    python examples/offline_demo.py

Useful to try the framework and to write tests for your own bots.
"""

import asyncio
import tempfile
from pathlib import Path

from instax import Bot
from instax.client import Credentials
from instax.testing import FakeInstagrapi


async def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="instax-demo-"))
    fake = FakeInstagrapi(username="demo_account")
    fake.add_follower("alice")
    post = fake.add_media("Sunset #travel #sea", like_count=42, comment_count=3)
    fake.add_comment(post.id, "alice", "How much is the print?")

    bot = Bot(
        {
            "bot": {"name": "demo", "data_dir": str(tmp / "data"), "owners": ["owner"]},
            "instagram": {
                "session_file": str(tmp / "data/session.json"),
                "min_request_delay": 0,
                "dm_polling": {"enabled": False},
            },
            "scheduler": {"storage": {"path": str(tmp / "data/jobs.db")}},
            "plugins": {
                "directory": str(tmp / "plugins"),
                "state_file": str(tmp / "data/plugins.json"),
                "enabled": ["analytics", "smart_comments"],
                "config": {"analytics": {"snapshot_time": None}},
            },
            "logging": {"file": None, "audit_file": str(tmp / "audit.jsonl"), "level": "WARNING"},
        },
        instagrapi_client=fake,
    )
    bot.client._credentials = Credentials("demo_account", "not-a-real-password")

    @bot.command("profile")
    async def profile(ctx):
        user = await ctx.instagram.account_info()
        await ctx.reply(f"@{user.username}")

    await bot.start()
    for line in ("profile", "stats", "comments", "review"):
        ctx = await bot.invoke(line, output=print)
        assert ctx is not None
    pending = await bot.review.list()
    if pending:
        await bot.invoke(f"approve {pending[0].id}", output=print)
    print("comments posted by the bot:", fake.called("media_comment"))
    await bot.stop()


if __name__ == "__main__":
    asyncio.run(main())
