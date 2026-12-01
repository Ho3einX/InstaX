# Changelog

All notable changes to InstaX. The format follows [Keep a Changelog](https://keepachangelog.com/)
and the project uses [semantic versioning](https://semver.org/).

## [Unreleased]

### Added
- Configuration: the specification's YAML layout is accepted as written: `bot.timezone`
  (the scheduler's default timezone), `scheduler.storage: sqlite|postgres` shorthand and
  `plugins.auto_load`.
- Scheduler: `task=` accepts a callable as well as a registered task name
  (`bot.scheduler.daily(time="18:00", task=self.publish)`); sync callables run in a worker
  thread; `recurring()` alias for `every()`.
- Bot: `@bot.task(every=...)` runs a named task as a background loop; `bot.run_task()`.
- Plugins: `Plugin.bot` (a permission-checked view with `instagram`, `scheduler`, `log`),
  `Plugin.scheduler` scoped to the plugin, plugins defined in code with
  `bot.plugins.register(cls, approve=..., enable=...)` behind the same approval gate
  (approval bound to a hash of the class source), class-level `permissions` and
  `dependencies`. Callables of unloaded plugins are removed from the scheduler.
- Algorithms: `context.instagram.get_recent_media()`, `context.logger`; the facade given to
  algorithms refuses direct messaging (use `context.suggest_dm_reply`).
- `instax.testing.use_fake_client(bot)` to run any bot against the in-memory fake.
- CLI: `instax auth store/forget` for OS keyring credentials; `schedule list` shows the job
  owner and times in the scheduler timezone; InstaX errors are printed as one clear message
  instead of a traceback; `init` writes `bot.timezone` and `plugins.auto_load`.
- Non-default account profiles get their own job store and plugin state file, so several
  bots in one process never share them.
- `examples/spec_quickstart.py` (every snippet from the specification, with `--offline`).
- Tests: every example is executed against the fake client; the PostgreSQL job store is
  tested against a fake asyncpg; event-loop and per-account serialization tests.
- Docs: API reference, bot, plugin, scheduler and algorithm guides, troubleshooting,
  development status.

## [0.1.0] - unreleased

Initial implementation (phases 1–9):
- Async instagrapi adapter (bounded executor, per-account lock and delay, timeouts,
  read-only retries, rate-limit cooldowns, session files with mode 0600, exception mapping,
  dry run).
- Account, content (photo/video/reel/carousel, validation, captions, hashtags, locations,
  drafts, history, progress events, duplicate prevention, recovery), comments, DMs and the
  human review queue.
- Bot engine: events, commands, filters, middleware, tasks, background loops, DM polling,
  graceful shutdown, multiple bots per process.
- Persistent scheduler: daily/weekly/monthly/cron/once/interval/Jalali triggers, SQLite and
  PostgreSQL stores, misfire handling, retries, pause/resume, priorities, history,
  duplicate prevention.
- Plugin engine: manifests, permission approval before import, built-in/local/Git/PyPI
  sources, dependencies, config schemas, error isolation.
- Algorithm engine and YAML/JSON workflows.
- Eight built-in plugins: analytics, daily_publisher, content_manager, smart_comments,
  auto_reply, notifications, backup, workflow.
- `instax` CLI and the first documentation.
