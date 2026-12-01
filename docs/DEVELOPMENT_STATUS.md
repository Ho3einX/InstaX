# Development status

Audit of InstaX against the project specification, done on 2026-12-01 at commit
`f649497` ("Docs: README, installation, quickstart, configuration"), and the state after
the follow-up work in this branch.

Legend: **done** = implemented and covered by tests; **partial** = implemented with a
stated limitation; **missing** = not implemented.

Baseline at audit (Python 3.12, fresh venv, `pip install -e '.[dev,all]'`):
`pytest -q` → 124 passed, 2 skipped (live Instagram, real PostgreSQL); `ruff check .` →
clean; `mypy instax` → clean (65 files); `ruff format --check .` → 3 Markdown files would
be reformatted.

## 1. Five independent systems

| Requirement | At audit | Now |
| --- | --- | --- |
| Instagram client: instagrapi adapter, bounded executor, per-account lock, no parallel requests, timeouts, safe retries (reads only), session reuse | done | done (+ tests that the loop is never blocked and calls never overlap) |
| Bot engine | done | done |
| Plugin engine | done | done |
| Scheduler | done | done |
| Algorithm engine | done | done |
| Each system usable and testable on its own | done | done |

## 2. Developer experience

| Requirement | At audit | Now |
| --- | --- | --- |
| `Bot()`, `@bot.event`, `@bot.command`, async handlers, middleware, listeners, custom filters | done | done |
| `ctx.instagram.account_info()`, `ctx.reply(...)` | done | done |
| Background tasks via `@bot.task` | partial (`@bot.task` registered named tasks; loops needed `@bot.background`) | done (`@bot.task(every=...)`) |
| `bot.scheduler.daily(time="18:00", task="publish_daily_post")` | done | done |
| `bot.scheduler.daily(..., task=self.publish)` with a callable | **missing** (string names only) | done |
| `bot.instagram.publish_photo(path=..., caption=...)` | done | done |
| `bot.plugins.install("analytics")`, `bot.plugins.enable("analytics")` | done | done (tested as written) |
| `from instax.plugins import Plugin` with name/version/on_load/on_ready | partial (needed a plugin.json directory) | done (also `bot.plugins.register(cls)`; `self.bot` view) |
| `from instax import Algorithm`, `async def execute(self, context)` | done | done |
| `context.instagram.get_recent_media()` with `.like_count`, `.id` | **missing** (only `recent_media`) | done |
| `context.logger` | **missing** | done |
| Reusable automation functions | done | done (+ `bot.run_task`) |
| Multiple independent Bot instances | partial (default scheduler DB and plugin state file were shared between profiles) | done (per-profile paths) |

## 3. Account management

| Requirement | At audit | Now |
| --- | --- | --- |
| Profile info, edit profile, profile picture, stats, followers/following, recent media, activity summary | done | done |
| Session management (reuse, 0600, relogin) | done | done |
| Credentials via env vars / keyring, never YAML | done (keyring only from Python) | done (+ `instax auth store/forget`) |
| Multiple account profiles, unified interface | done | done |

## 4. Content

| Requirement | At audit | Now |
| --- | --- | --- |
| Photo, video, reel, carousel; captions; hashtag collections; location; drafts; validation; history; error recovery; platform limits | done | done |
| Upload progress | partial: stage-level events (instagrapi has no byte-level callback) | partial (unchanged, documented) |

## 5. Scheduler

| Requirement | At audit | Now |
| --- | --- | --- |
| Daily, weekly, monthly, cron, one-time, recurring, timezones, Jalali | done | done (+ `recurring` alias, `bot.timezone` default) |
| SQLite storage, restart survival, missed-run policy, history, retries, pause/resume, priorities, duplicate prevention | done | done |
| PostgreSQL backend via asyncpg behind the store interface | partial: implemented, test only runs with a real server (skipped) | done for SQL/semantics via a fake asyncpg; **not verified against a real PostgreSQL server** (no server available) |

## 6. Plugins

| Requirement | At audit | Now |
| --- | --- | --- |
| install/remove/enable/disable/reload/update/configure/list | done (reload is API only: it only makes sense inside the running process) | done |
| Dependency resolution, metadata, versioning, config schema, lifecycle hooks, events, background tasks, logging, error isolation | done | done |
| Permission declarations approved before any code is imported | done | done (also for plugins defined in code) |
| Sources: builtin, local, Git, PyPI | done | done |
| User-created plugins, SDK, `instax plugin create` | done | done |

## 7. Built-in plugins

| Plugin | At audit | Now |
| --- | --- | --- |
| analytics (stats, growth, engagement, post performance, history, JSON/CSV) | done | done |
| daily_publisher (schedule, templates, presets, queue, calendar, folder selection, failure notifications) | done | done |
| content_manager | done | done |
| smart_comments (own media only, categorize, questions, suggestions, approval) | done | done |
| auto_reply (rules, keywords, classification, templates, approval mode) | done | done |
| notifications (Telegram, desktop, webhook) | done (Telegram/webhook tested with mocked HTTP; desktop needs `plyer` and a desktop session) | same |
| backup, workflow | done | done |

## 8. Algorithm engine

| Requirement | At audit | Now |
| --- | --- | --- |
| Custom algorithms, conditions, triggers, classification, keyword filters, hashtag and engagement analysis, chaining, priorities, history, metrics | done | done |
| Interactions with others only through review queues | partial: suggestions went to the review queue, but the facade handed to algorithms still exposed `send_message`/`send_to_user` | done (blocked for algorithms) |

## 9. CLI

| Requirement | At audit | Now |
| --- | --- | --- |
| init (interactive), start, stop, status, plugin list/install/enable/disable/create, schedule list/add, logs, doctor | done | done |
| Clear errors | partial: some `InstaXError`s (e.g. invalid timezone in `init`) surfaced as tracebacks | done (one-line errors; tests) |

## 10. Configuration

| Requirement | At audit | Now |
| --- | --- | --- |
| The spec YAML example loads | **missing**: `bot.timezone`, `scheduler.storage: "sqlite"` and `plugins.auto_load` were rejected | done |
| Secrets only via env/keyring | done | done |

## 11–13. Structure, performance, reliability, security

| Requirement | At audit | Now |
| --- | --- | --- |
| Structure per spec; builtin plugin location documented | partial (not documented) | done (README "Project layout") |
| Lazy plugin loading, efficient dispatch, persistent queues, structured logging, configurable workers, graceful shutdown | done | done |
| Session protection, clear auth errors (challenge/2FA surfaced), timeouts, backoff honouring rate limits, persistent state, duplicate prevention, audit log, plugin permission checks | done | done |
| No bypassing of Instagram security, no spam/mass actions | done | done |

## 14. Documentation and examples

| Requirement | At audit | Now |
| --- | --- | --- |
| README, INSTALLATION, QUICKSTART, CONFIGURATION | done (README linked to docs that did not exist) | updated |
| API_REFERENCE, BOT_DEVELOPMENT, PLUGIN_DEVELOPMENT, SCHEDULER, ALGORITHMS, TROUBLESHOOTING, CHANGELOG | **missing** | done |
| README states instagrapi uses unofficial, potentially unstable interfaces and may lead to restrictions | partial (said "private, undocumented"; restrictions mentioned) | done (explicit notice) |
| Offline demo that runs without an account, tested | done | done (+ `spec_quickstart.py --offline`) |
| Examples exercised by tests | partial (only compiled, except the offline demo) | done (each example runs against the fake client) |

## Remaining limitations (not fixable in this environment, or by design)

* **No live Instagram testing.** All tests use `instax.testing.FakeInstagrapi`; live tests are
  skipped unless `INSTAX_LIVE_TESTS=1`. Never log in to a real account from CI.
* **PostgreSQL** is verified only through a fake asyncpg running the SQL on SQLite.
  Run `INSTAX_TEST_POSTGRES_DSN=... pytest tests/test_scheduler.py -k postgres` against a
  real server before relying on it. Several profiles on one PostgreSQL database share jobs.
* **Upload progress** is per stage, not per byte. **DMs** are polled, not pushed.
* **Plugins are not sandboxed**: permissions scope the API they receive; approved code runs
  with the user's OS privileges.
* **Carousel size** defaults to Instagram's long-standing 10-item limit; raise
  `MediaLimits.carousel_max_items` if your account supports more and instagrapi accepts it.
* `instax stop` and PID checks are POSIX-oriented.
