# InstaX

InstaX is an async-first Instagram automation framework for Python, built on top of
[instagrapi](https://github.com/subzeroid/instagrapi). It gives you a bot engine with
commands, events and middleware, a persistent scheduler, a plugin system with permission
approval, a rule and workflow engine, and eight ready-to-use plugins.

```python
from instax import Bot

bot = Bot()  # reads ./instax.yaml


@bot.event
async def on_ready():
    print("ready")


@bot.command("profile")
async def profile(ctx):
    user = await ctx.instagram.account_info()
    await ctx.reply(f"@{user.username}: {user.full_name}")


@bot.task
async def publish_daily_post():
    await bot.instagram.publish_photo(path="media/daily.jpg", caption="Daily post")


bot.scheduler.daily(time="18:00", task="publish_daily_post")
bot.run()
```

## Important: read this first

> **InstaX is built on instagrapi, which uses unofficial, potentially unstable interfaces
> to Instagram. Using it may lead to account restrictions** (challenges, temporary blocks
> or permanent bans). It is not affiliated with or endorsed by Instagram or Meta.

* **instagrapi uses Instagram's private, undocumented mobile API.** It is not an official
  API. Instagram changes it without notice, and any change can break login, publishing or
  messaging until instagrapi is updated.
* **Automating a personal account may violate Instagram's Terms of Use** and can get the
  account challenged, rate limited, temporarily blocked or permanently restricted. You use
  InstaX at your own risk and are responsible for complying with Instagram's terms and the
  law where you live.
* InstaX deliberately **does not** bypass challenges, captchas, two-factor checks or rate
  limits, and it ships **no** mass-follow, mass-like, mass-comment or bulk-DM features.
  Replies to other people (comments or DMs) produced by automation go through a
  **human review queue** and are sent only after you approve them.
* This release has been tested against a fake in-memory instagrapi client only.
  It has **not** been verified against a live Instagram account. See
  [Limitations](#limitations).

## Features

| System | What it does |
| --- | --- |
| Instagram client | Async adapter over instagrapi: one client per account, bounded thread executor, per-account lock and minimum delay, timeouts, read-only retries, cooldowns that honour `PleaseWaitFewMinutes` / `feedback_required`, session files with mode 0600, an InstaX exception hierarchy, a dry-run mode |
| Account | Profile, edit profile, profile picture, stats, followers/following, recent media, activity summaries, stat snapshots, multiple account profiles, credentials from env vars or the OS keyring |
| Content | Photo, video, reel and carousel publishing; caption templates; hashtag collections; locations; drafts; validation of format, size, aspect ratio and duration; publishing history; stage progress events; duplicate prevention; recovery when an upload "fails" but the post exists |
| Bot engine | Commands from DMs (polling) and the CLI, events with priorities and wildcards, middleware, custom filters, background tasks (`@bot.task(every=...)`), reusable named tasks, multiple independent bots per process, graceful shutdown |
| Scheduler | Tasks by name or as callables; daily, weekly, monthly, cron, one-time, interval and Jalali (Persian) triggers; IANA timezones; SQLite or PostgreSQL storage; missed-job recovery; retry policies; pause/resume; priorities; execution history; duplicate prevention by DB lock and unique run key |
| Plugin engine | Install from built-in names, local dirs, Git or PyPI, or register a class from your own code; explicit permission approval before any code is imported; enable/disable/reload/update/configure; version-aware dependency resolution; pydantic config schemas; scoped logger and storage; error isolation |
| Algorithm engine | `Algorithm` classes with event triggers, conditions, priorities, chaining, timing metrics and history; content classification, keyword filters, hashtag and engagement analysis |
| Workflows | Event to condition to action workflows in YAML or JSON, with named Python functions |
| CLI | `instax init/start/stop/status/run/logs/doctor`, `plugin ...`, `schedule ...`, `review ...`, `auth ...` |

Built-in plugins: `analytics`, `daily_publisher`, `content_manager`, `smart_comments`,
`auto_reply`, `notifications`, `backup`, `workflow`.

## Install

```bash
pip install instax                   # once published; for now: pip install .
pip install "instax[keyring,jalali]" # optional extras: keyring, jalali, postgres, media, desktop, all
```

Python 3.10 or newer. Video and reel uploads either need a `thumbnail=` file or MoviePy
(see [docs/INSTALLATION.md](docs/INSTALLATION.md)).

## Quick start

```bash
instax init mybot && cd mybot
export INSTAX_USERNAME=your_username
export INSTAX_PASSWORD='your password'
instax doctor
instax start
```

Then send `!profile` to the account in a DM from a username listed under `bot.owners`.
Full walkthrough: [docs/QUICKSTART.md](docs/QUICKSTART.md).

## Documentation

* [Installation](docs/INSTALLATION.md)
* [Quick start](docs/QUICKSTART.md)
* [Configuration](docs/CONFIGURATION.md)
* [Bot development](docs/BOT_DEVELOPMENT.md)
* [Plugin development](docs/PLUGIN_DEVELOPMENT.md)
* [Scheduler](docs/SCHEDULER.md)
* [Algorithms and workflows](docs/ALGORITHMS.md)
* [API reference](docs/API_REFERENCE.md)
* [Troubleshooting](docs/TROUBLESHOOTING.md)
* [Changelog](CHANGELOG.md)

## Plugins and algorithms

```python
from instax import Algorithm
from instax.plugins import Plugin


class DailyReport(Plugin):
    name = "daily_report"
    version = "1.0.0"
    permissions = ("account.read", "scheduler")  # approved by you before any code runs

    async def on_load(self):
        self.bot.scheduler.daily(time="21:00", task=self.report)

    async def report(self):
        self.log.info("followers: %s", (await self.bot.instagram.stats()).followers)


class EngagementAlgorithm(Algorithm):
    async def execute(self, context):
        for post in await context.instagram.get_recent_media():
            if post.like_count > 100:
                context.logger.info("High engagement post: %s", post.id)


bot.plugins.register(DailyReport, approve=True, enable=True)
bot.algorithms.register(EngagementAlgorithm)
# built-in plugins: await bot.plugins.install("analytics"); await bot.plugins.enable("analytics")
```

## Examples

| File | Shows |
| --- | --- |
| [offline_demo.py](examples/offline_demo.py) | the whole stack against the fake client, no account needed |
| [explore_viewer.py](examples/explore_viewer.py) | log in, show your Explore posts with their comments, log them to JSONL (read-only) |
| [spec_quickstart.py](examples/spec_quickstart.py) | every API from the specification; `--offline` runs it without an account |
| [basic_bot.py](examples/basic_bot.py) | commands, events, middleware, custom filters |
| [scheduled_publisher.py](examples/scheduled_publisher.py) | a daily publishing job with caption templates and hashtags |
| [algorithm_example.py](examples/algorithm_example.py) | a comment classification chain that queues replies for review |
| [multi_account.py](examples/multi_account.py) | two independent bots in one process |
| [plugins/hello_world](examples/plugins/hello_world) | an installable third-party plugin |
| [workflows/dm_keywords.yaml](examples/workflows/dm_keywords.yaml) | no-code workflows |

```bash
python examples/offline_demo.py
python examples/spec_quickstart.py --offline
```

Every example is executed against the fake client by the test suite.

## Project layout

```
instax/
  client/          async instagrapi adapter, sessions, credentials, error mapping
  account/         profile, stats, followers, activity summaries
  media/           validation, captions, hashtags, drafts, publisher
  comments/        comments on your own media, review-gated replies
  messaging/       DM service and inbox poller
  review.py        human approval queue
  instagram.py     the facade exposed as bot.instagram / ctx.instagram
  bot/  commands/  events/  middleware/
  scheduler/       triggers, job stores, scheduler
  plugins/         SDK, manifests, permissions, manager
  builtin_plugins/ the eight bundled plugins (shipped inside the wheel)
  algorithms/  workflows/  notifications/  storage/  logging/  utils/
  testing/         FakeInstagrapi for tests and offline demos
  cli/             the `instax` command
examples/  tests/  docs/
```

The five systems are separate packages that only meet in `Bot`: `client/` (plus the
`instagram.py` facade), `bot/` (with `commands/`, `events/`, `middleware/`),
`plugins/`, `scheduler/` and `algorithms/`. Each can be constructed and tested on its own
(for example `Scheduler(SQLiteJobStore(...), resolver)` without a bot). Built-in plugins
live in `instax/builtin_plugins/` rather than a top-level `plugins/` folder so they ship
inside the wheel, are importable as a normal package, and cannot be confused with (or
shadowed by) the user's own `plugins/` directory, where third-party plugins are installed.

## Limitations

* No live Instagram testing has been done. Everything is tested against
  `instax.testing.FakeInstagrapi`, which mirrors instagrapi 3.2.24 method names and
  returns real instagrapi model objects. Live tests exist but are skipped unless
  `INSTAX_LIVE_TESTS=1`.
* DMs are received by polling `direct_threads` (minimum interval 15 s, default 60 s), not
  by push. instagrapi's realtime (MQTT) client is not used.
* Upload progress events are stage-level (validating, uploading, verifying, published,
  failed). instagrapi exposes no byte-level progress callback.
* Account insights work only for business/creator accounts.
* Python plugins are not sandboxed. Permissions limit the API a plugin receives, but an
  approved plugin's code runs with your user's OS privileges.

## License

MIT, copyright (c) 2026 Cipher X. instagrapi is also MIT licensed.
