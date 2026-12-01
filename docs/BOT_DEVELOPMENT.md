# Bot development

A `Bot` ties the five systems together for one Instagram account: the Instagram client,
the bot engine (commands, events, middleware, tasks), the plugin engine, the scheduler
and the algorithm engine. Each `Bot` owns its own event bus, registries, database,
client and executor, so several bots can run in one process.

```python
from instax import Bot

bot = Bot()  # ./instax.yaml, $INSTAX_CONFIG, or defaults
bot = Bot("config/prod.yaml")  # explicit file
bot = Bot({"bot": {"name": "demo"}})  # a dict (validated the same way)
bot = Bot(profile="brand")  # another account profile from instagram.accounts
```

`bot.run()` starts the bot and blocks until SIGINT/SIGTERM, then shuts down gracefully.
In async code use `await bot.start()` / `await bot.stop()` or `await bot.run_until_stopped()`.

## Events

```python
@bot.event  # the function name picks the event: on_<event>
async def on_ready():
    profile = await bot.instagram.account_info()
    bot.log.info("ready as @%s", profile.username)


@bot.listen("publish.progress", priority=10)  # any event name; "job.*" and "*" wildcards work
async def progress(data):
    bot.log.info("stage %s", data["stage"])


await bot.emit("my_app.something", {"key": "value"})
```

Listeners run by priority (higher first). A listener that raises is logged and does not
stop the others. Listeners may accept `(data)` or `(data, event)`.

Events emitted by InstaX:

| Event | Data |
| --- | --- |
| `ready`, `shutdown` | `None` |
| `message` | `IncomingMessage` (new DM, from the poller) |
| `command_completed`, `command_denied`, `command_error`, `command_not_found` | dict |
| `publish.progress` | `{"stage": validating/uploading/verifying/published/failed, ...}` |
| `review.submitted`, `review.approved`, `review.rejected`, `review.executed`, `review.failed` | dict |
| `job.started`, `job.succeeded`, `job.failed`, `job.missed`, `job.paused` | dict with `job_id`, `name`, `task` |
| `plugin.loaded`, `plugin.unloaded`, `plugin.error`, `plugin.<name>.<event>` | dict |
| `client.login`, `client.rate_limited`, `client.request_error` | dict with `profile` |

## Commands

Commands run from DMs (with the prefix, default `!`), from `instax run <command>` and from
`await bot.invoke("profile")`.

```python
@bot.command("profile")
async def profile(ctx):
    user = await ctx.instagram.account_info()
    await ctx.reply(f"{user.username}: {user.full_name}")


@bot.command("recent", aliases=["r"], description="Your latest posts", cooldown=10)
async def recent(ctx, count: int = 3):  # arguments are converted from the annotations
    for m in await ctx.instagram.recent_media(count):
        await ctx.reply(f"{m.url} ({m.like_count} likes)")
```

`ctx` has `ctx.instagram`, `ctx.reply(text)`, `ctx.author`, `ctx.args`, `ctx.raw_args`,
`ctx.source` (`dm`, `local`, `cli`), `ctx.message`, `ctx.is_owner`, `ctx.replies` and a
per-invocation `ctx.state` dict. In a DM, `ctx.reply` answers in the same thread.

Who may run DM commands is `bot.command_access` (`owners` by default, with `bot.owners`
listing usernames). Built-in commands: `help`, and for owners `status`, `review`,
`approve`, `reject`.

## Filters

```python
from instax.commands import Filter, owner_only, from_users, text_matches

long_enough = Filter(lambda ctx: len(ctx.text) > 3, "long_enough")


@bot.command("secret", filters=[owner_only, long_enough | from_users("alice")])
async def secret(ctx): ...
```

Filters combine with `&`, `|` and `~`, and may be sync or async.

## Middleware

```python
from instax.middleware import logging_middleware, rate_limit_middleware

bot.use(logging_middleware())
bot.use(rate_limit_middleware(per_user_seconds=5))


@bot.use
async def timing(ctx, call_next):
    result = await call_next()
    ctx.bot.log.debug("%s done", ctx.command_name)
    return result
```

## Tasks: reusable automation functions

```python
@bot.task  # registered by name, used by the scheduler and workflows
async def publish_daily_post():
    return await bot.instagram.publish_photo(path="media/daily.jpg", caption="Daily post")


@bot.task(name="cleanup")
async def cleanup_drafts(bot, older_than_days: int = 30):  # a first parameter named bot receives the Bot
    ...


@bot.task(every=900)  # also runs as a background task every 15 minutes
async def watch_comments():
    for comment in await bot.instagram.new_comments(media_amount=5):
        await bot.emit("comment.new", comment)


await bot.run_task("cleanup", older_than_days=7)
```

`@bot.background(interval)` is the same as `@bot.task(every=...)` without registering a
named task. Background tasks start with the bot, honour `RateLimitedError.retry_after`,
keep running when one iteration fails, and are cancelled on shutdown.

## Scheduling

```python
bot.scheduler.daily(time="18:00", task="publish_daily_post")  # by name (survives restarts)
bot.scheduler.daily(time="09:00", task=cleanup_drafts)  # or a callable
```

See [SCHEDULER.md](SCHEDULER.md).

## Publishing and the account

```python
await bot.instagram.publish_photo(path="a.jpg", caption="Hi", hashtags=["travel"], location="Tehran")
await bot.instagram.publish_video(path="v.mp4", caption="...", thumbnail="cover.jpg")
await bot.instagram.publish_reel(path="r.mp4", caption="...")
await bot.instagram.publish_carousel(paths=["1.jpg", "2.jpg"], caption="...")
draft = await bot.instagram.drafts.create("photo", "a.jpg", "Later", category="travel")
await bot.instagram.publish_draft(draft.id)
await bot.instagram.publish_history()

await bot.instagram.account_info()
await bot.instagram.stats()  # followers, following, media_count
await bot.instagram.followers(50)
await bot.instagram.get_recent_media(12)
await bot.instagram.activity_summary(days=7)
await bot.instagram.edit_profile(biography="New bio")
await bot.instagram.change_profile_picture("me.jpg")
```

Every upload is validated first (format, size, aspect ratio, duration, caption length,
hashtag and mention counts, carousel size), recorded in the publishing history, protected
against duplicate publication, and recovered if instagrapi raises after the post was in
fact created. See [API_REFERENCE.md](API_REFERENCE.md).

## Replies to other people need your approval

Comment replies and automated DM replies are queued:

```python
item = await bot.instagram.request_comment_reply(comment, "Thanks!")
await bot.review.list()
await bot.review.approve(item.id)  # sends it
await bot.review.reject(item.id)
```

Owners can also use `!review`, `!approve <id> [new text]`, `!reject <id>` or
`instax review ...`. `ctx.reply` inside a command (answering the person who wrote the
command) is sent directly.

## Several accounts in one process

```python
config = {
    "instagram": {
        "accounts": {
            "brand": {"session_file": "data/sessions/brand.json", "env_prefix": "BRAND_"},
            "personal": {"session_file": "data/sessions/personal.json", "env_prefix": "PERSONAL_"},
        }
    }
}
brand = Bot(config, profile="brand")
personal = Bot(config, profile="personal")
await asyncio.gather(brand.start(), personal.start())
```

Each bot has its own client, lock and executor, its own database (`data/<profile>.db`),
and, for profiles other than the default, its own job store (`data/instax.<profile>.db`)
and plugin state file. With the PostgreSQL job store, give each profile its own
database or schema (one DSN per bot), because jobs in one database are shared.

## Testing your bot without an account

```python
from instax.testing import use_fake_client

fake = use_fake_client(bot)  # before bot.start(); nothing reaches Instagram
fake.add_media("hello", like_count=5)
fake.add_comment(fake.medias[0].id, "alice", "Price?")
await bot.start()
ctx = await bot.invoke("profile")
assert ctx.replies
assert fake.called("photo_upload") == 0
await bot.stop()
```

`examples/` contains complete bots; `tests/test_examples_run.py` runs each of them this way.
