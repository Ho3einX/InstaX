"""Every snippet from the InstaX specification in one runnable bot.

    export INSTAX_USERNAME=... INSTAX_PASSWORD=...
    python examples/spec_quickstart.py

To try it without an account, run ``python examples/spec_quickstart.py --offline``:
the bot then talks to the in-memory fake client and nothing reaches Instagram.
"""

import asyncio
import sys

from instax import Algorithm, Bot
from instax.plugins import Plugin

bot = Bot()  # reads ./instax.yaml if present, otherwise uses defaults


# ---------------------------------------------------------------- events and commands
@bot.event
async def on_ready():
    # built-in plugins: install (no-op for built-ins) and enable
    await bot.plugins.install("analytics")
    await bot.plugins.enable("analytics")
    bot.log.info("ready")


@bot.command("profile")
async def profile(ctx):
    user = await ctx.instagram.account_info()
    await ctx.reply(f"@{user.username}: {user.full_name}")


# ---------------------------------------------------------------- tasks and scheduling
@bot.task
async def publish_daily_post():
    return await bot.instagram.publish_photo(path="media/daily.jpg", caption="Daily post #instax")


daily_job = bot.scheduler.daily(time="18:00", task="publish_daily_post")


# ---------------------------------------------------------------- a plugin defined in code
class DailyReport(Plugin):
    name = "daily_report"
    version = "1.0.0"
    permissions = ("account.read", "scheduler")

    async def on_load(self):
        # a callable works as well as a task name
        self.bot.scheduler.daily(time="21:00", task=self.report)

    async def on_ready(self):
        self.log.info("daily_report ready")

    async def report(self):
        stats = await self.bot.instagram.stats()
        self.log.info("followers today: %s", stats.followers)
        return stats.followers


# You are approving the permissions DailyReport declares (account.read, scheduler).
bot.plugins.register(DailyReport, approve=True, enable=True)


# ---------------------------------------------------------------- an algorithm
class EngagementAlgorithm(Algorithm):
    async def execute(self, context):
        media = await context.instagram.get_recent_media()
        for post in media:
            if post.like_count > 100:
                context.logger.info("High engagement post: %s", post.id)
        return [p.id for p in media if p.like_count > 100]


bot.algorithms.register(EngagementAlgorithm)


async def offline() -> None:
    from instax.testing import use_fake_client

    fake = use_fake_client(bot)
    fake.add_media("A popular post", like_count=250)
    await bot.start()
    await bot.invoke("profile", output=print)
    print("high engagement:", (await bot.algorithms.run("EngagementAlgorithm")).output)
    await bot.stop()


if __name__ == "__main__":
    if "--offline" in sys.argv:
        asyncio.run(offline())
    else:
        bot.run()
