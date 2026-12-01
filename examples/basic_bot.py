"""Minimal bot: DM commands, an event, middleware and a custom filter.

export INSTAX_USERNAME=... INSTAX_PASSWORD=...
python examples/basic_bot.py
"""

from instax import Bot
from instax.commands import Filter, owner_only
from instax.middleware import logging_middleware, rate_limit_middleware

bot = Bot(
    {
        "bot": {"name": "basic", "prefix": "!", "owners": ["your_username"]},
        "instagram": {"session_file": "data/sessions/basic.json", "min_request_delay": 3},
    }
)
bot.use(logging_middleware())
bot.use(rate_limit_middleware(per_user_seconds=5))

# A custom filter: only messages that are longer than 3 characters.
long_enough = Filter(lambda ctx: len(ctx.text) > 3, "long_enough")


@bot.event
async def on_ready():
    profile = await bot.instagram.account_info()
    bot.log.info("ready as @%s", profile.username)


@bot.command("profile")
async def profile(ctx):
    """Show profile information."""
    user = await ctx.instagram.account_info()
    stats = await ctx.instagram.stats()
    await ctx.reply(f"@{user.username} ({user.full_name}): {stats.followers} followers, {stats.media_count} posts")


@bot.command("recent", filters=[owner_only, long_enough])
async def recent(ctx, count: int = 3):
    """List your most recent posts."""
    medias = await ctx.instagram.recent_media(count)
    await ctx.reply("\n".join(f"{m.kind} {m.url} ({m.like_count} likes)" for m in medias) or "No posts")


@bot.listen("message")
async def log_messages(message):
    bot.log.info("DM from %s: %s", message.username, message.text)


if __name__ == "__main__":
    bot.run()
