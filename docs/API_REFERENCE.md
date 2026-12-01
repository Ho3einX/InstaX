# API reference

The public API, grouped by system. Everything listed here is importable as shown; names
not listed (leading underscore, internal helpers) may change between releases.
Docstrings in the source carry the details.

## `instax`

```python
from instax import Bot, Algorithm, AlgorithmContext, Plugin, Scheduler, Instagram, InstagramClient
from instax import InstaXConfig, load_config, ReviewQueue, RetryPolicy, Context, __version__
```

Names are imported lazily, so `import instax` is cheap and each system can be used alone.

## Bot — `instax.bot.Bot`

| Member | Description |
| --- | --- |
| `Bot(config=None, *, profile=None, instagrapi_client=None, client=None, configure_logging=True, login=True)` | `config`: `InstaXConfig`, dict, path, or `None` (`$INSTAX_CONFIG`, `./instax.yaml`, defaults) |
| `bot.instagram` | `Instagram` facade for this account |
| `bot.scheduler` | `Scheduler` |
| `bot.plugins` | `PluginManager` |
| `bot.algorithms` | `AlgorithmEngine` (also a class decorator) |
| `bot.review` | `ReviewQueue` |
| `bot.events`, `bot.commands`, `bot.tasks`, `bot.middleware` | registries |
| `bot.notifications` | `NotificationHub` |
| `bot.log`, `bot.audit` | logger, `AuditLog` |
| `@bot.event` | listener for `on_<event>` |
| `@bot.listen(event, priority=0, filter=None, once=False)` | listener for any event / wildcard |
| `@bot.command(name=None, aliases=(), description="", filters=None, cooldown=0, hidden=False)` | command |
| `bot.use(middleware)` | `async def mw(ctx, call_next)` |
| `@bot.task` / `@bot.task(name=None, every=None, run_immediately=True)` | named task, optionally also a background loop |
| `@bot.background(interval, name=None, run_immediately=True)` | background loop |
| `await bot.run_task(name, **kwargs)` | run a task now |
| `await bot.emit(event, data)` | emit an event; returns listener results |
| `await bot.invoke(text, source="local", author=None, output=None)` | run a command, returns its `Context` |
| `await bot.start()`, `await bot.stop()`, `await bot.run_until_stopped()`, `bot.run()` | lifecycle |
| `bot.request_stop()` | ask a running bot to stop |
| `bot.status()` | dict: uptime, plugins, tasks, client stats, cooldown, ... |

## Commands — `instax.commands`

* `Context`: `instagram`, `reply(text)`, `author`, `args`, `raw_args`, `source`, `message`,
  `thread_id`, `text`, `is_owner`, `replies`, `state`, `bot`, `command_name`.
* `Filter(func, name)`, combinable with `&`, `|`, `~`; `owner_only`, `from_users(*names)`,
  `in_threads(*ids)`, `text_matches(pattern)`.
* `Command`, `CommandRegistry` (used internally by the bot).

## Middleware — `instax.middleware`

`logging_middleware()`, `rate_limit_middleware(per_user_seconds=5.0, message=...)`,
`MiddlewareChain`.

## Events — `instax.events`

`EventBus.on(name, func, priority=0, filter=None, once=False, owner=None)`, `off(listener)`,
`emit(name, data, source=None)`, `emit_nowait(...)`, `wait_for(name, ...)`, `listen(...)`, `listeners(...)`,
`remove_owner(owner)`, `drain(timeout)`. `Event(name, data, source, ...)`.

## Instagram facade — `instax.instagram.Instagram`

Account: `account_info()`, `user_info(user_id)`, `user_info_by_username(name)`, `stats()`
(`AccountStats`), `followers(amount)`, `following(amount)`, `recent_media(amount)`,
`get_recent_media(amount)`, `edit_profile(**fields)`, `set_biography(text)`,
`change_profile_picture(path)`, `activity_summary(days)` (`ActivitySummary`),
`insights()` (business/creator accounts).

Content: `publish_photo(path, caption="", **kw)`, `publish_video(path, caption, thumbnail=...)`,
`publish_reel(path, caption, thumbnail=...)`, `publish_carousel(paths, caption)`,
`publish_draft(draft_id)`, `publish_history(limit)`, `edit_caption(media_id, caption)`,
`drafts` (`DraftStore`). Publish keyword arguments: `hashtags`, `location` (name or
instagrapi `Location`), `thumbnail`, `validate=True`, `allow_duplicate=False`. Returns
`PublishResult(kind, media, history_id, key, attempts, duplicate, recovered, warnings)`;
`result.media_pk`.

Comments: `media_comments(media_id, amount)`, `new_comments(media_amount)`,
`request_comment_reply(comment, text, reason=...)` → `ReviewItem`.

Direct: `direct_threads(amount)`, `send_message(thread_id, text)` (reply in an existing
thread), `request_dm_reply(thread_id, text)` → `ReviewItem`, `send_to_user(username, text)`.

Session: `login()`, `logout(forget_session=False)`, `profile_name`, `user_id`, `dry_run`.

Models (`instax.models`): `Profile`, `UserSummary`, `MediaItem` (`pk`, `id`, `code`,
`kind`, `caption`, `like_count`, `comment_count`, `taken_at`, `url`, `hashtags`, ...),
`CommentItem`, `DirectThreadItem`, `DirectMessageItem`. All have `to_dict()`.

## Instagram client — `instax.client`

`InstagramClient(profile, session_file, credentials, client, executor, max_workers,
min_delay, request_timeout, max_retries, rate_limit_cooldown, action_block_cooldown,
auto_relogin, dry_run, ...)`: typed async methods mirroring instagrapi
(`account_info`, `user_medias`, `photo_upload`, `media_comment`, `direct_send`, ...), plus
`call(method, *args)` for whitelisted instagrapi methods, `login()`, `close()`, `stats`,
`cooldown_remaining`. `build_client(config, profile)`, `Credentials`, `load_credentials(prefix)`,
`store_in_keyring(username, password, totp_seed=None)`, `forget_keyring(username)`,
`keyring_available()`, `SessionStore`.

## Media — `instax.media`

`validate_media`, `validate_photo`, `validate_video`, `validate_reel`, `validate_carousel` → `ValidationReport`,
`MediaLimits` / `DEFAULT_LIMITS` (caption 2200 chars, 30 hashtags, 20 mentions, carousel
2–10 items, sizes, aspect ratios, durations), `CaptionTemplate(text).render(**values)`
(built-in placeholders `{date}`, `{weekday}`, `{time}`, plus your own), `HashtagCollection(name, tags).pick(n)`,
`build_caption(text, hashtags)`, `validate_caption`, `DraftStore`, `Publisher`.

## Scheduler — `instax.scheduler`

`Scheduler(store, resolver, timezone="UTC", poll_interval=1.0, max_workers=4,
misfire_grace=3600, lock_timeout=3600, emit=None)`: `daily`, `weekly`, `monthly`, `cron`,
`once`, `every`/`recurring`, `jalali_monthly`, `jalali_once` (each takes `task` as a name or
a callable), `add_job`, `get`, `jobs`, `pause`, `resume`, `remove`, `run_now`, `history`,
`start`, `stop`, `tick`, `task_name(task)`, `register_callable`, `unregister_callables`.
Triggers: `DailyTrigger`, `WeeklyTrigger`, `MonthlyTrigger`, `CronTrigger`, `OnceTrigger`,
`IntervalTrigger`, `JalaliMonthlyTrigger`. Stores: `SQLiteJobStore`, `PostgresJobStore`,
`JobStore` protocol, `create_store(backend, ...)`. `Job`, `JobRun`.
`instax.utils.retry.RetryPolicy(max_attempts, base_delay, multiplier, max_delay, jitter)`.
See [SCHEDULER.md](SCHEDULER.md).

## Plugins — `instax.plugins`

`Plugin` (class attributes `name`, `version`, `description`, `author`, `permissions`,
`dependencies`, `Config`; hooks `on_load`, `on_ready`, `on_unload`, `on_config_change`,
`on_error`; capabilities `bot`, `instagram`, `scheduler`, `storage`, `records`, `data_dir`,
`check_path`, `review`, `dependency`, `run_task`, `notify`, `add_notifier`, `emit`, `http`,
`log`/`logger`, `config`), decorators `command`, `listen`, `task`, `background`,
`Permission`, `PluginManifest`, `read_manifest`.

`PluginManager` (`bot.plugins`): `install(source, approve=False)`, `register(cls,
approve=False, enable=False)`, `approve(name)`, `revoke(name)`, `enable(name)`,
`disable(name, force=False)`, `reload(name)`, `update(name)`, `configure(name, values)`,
`remove(name)`, `list_plugins()`, `info(name)`, `manifest(name)`, `config_schema(name)`,
`resolve(names)`, `loaded`, `scaffold(name, directory)`. See
[PLUGIN_DEVELOPMENT.md](PLUGIN_DEVELOPMENT.md).

## Algorithms — `instax.algorithms`

`Algorithm`, `AlgorithmContext`, `AlgorithmEngine` (`register`, `unregister`, `get`, `all`,
`run(name, data)`, `dispatch(event, data)`, `history`, `stats()`), `AlgorithmResult`,
`ContentClassifier`, `Classification`, `KeywordFilter`, `engagement`, `engagement_analysis`,
`hashtag_analysis`, `evaluate(condition, data)`. See [ALGORITHMS.md](ALGORITHMS.md).

## Workflows — `instax.workflows`

`WorkflowEngine(services)`: `add(definition)`, `load_file(path)`, `parse(text, fmt)`,
`dump(fmt)`, `save(path)`, `handle(event, data)`, `register_function(name, func)`.
`WorkflowDef`, `WorkflowServices`, `ACTION_TYPES`.

## Review queue — `instax.review.ReviewQueue`

`submit(kind, payload, target=None, source=None, reason=None, dedupe_key=None)`,
`get(id)`, `list(status="pending", ...)`, `count(status)`, `edit(id, **changes)`,
`approve(id, by="user", execute=True)`, `reject(id, by="user")`, `execute(id)`,
`register_executor(kind, func)`. Statuses: `pending`, `approved`, `rejected`, `executed`, `failed`.

## Notifications — `instax.notifications`

`TelegramNotifier(chat_id, token_env="INSTAX_TELEGRAM_TOKEN", min_level="info")`,
`WebhookNotifier(url_env="INSTAX_WEBHOOK_URL", headers_env=None)`,
`DesktopNotifier()`, `LogNotifier()`, `NotificationHub(notifiers).send(title, message, level=...)`,
`build_notifiers(config)`.

## Storage, logging, testing

* `instax.storage`: `SQLiteDatabase(path)`, `KeyValueStore(db, namespace)`, `RecordStore(db, prefix="")`.
* `instax.logging`: `setup_logging(level, fmt="text"|"json", file)`, `get_logger(name)`,
  `AuditLog(path).record(action, actor=..., target=..., **details)` (JSON lines, mode 0600).
* `instax.testing`: `FakeInstagrapi` (in-memory instagrapi stand-in recording every call),
  `use_fake_client(bot, fake=None)`.

## Exceptions — `instax.exceptions`

```
InstaXError
├── ConfigError, CredentialsError, StorageError, NotificationError, ReviewError,
│   AlgorithmError, WorkflowError
├── InstagramError
│   ├── AuthError: LoginRequiredError, BadCredentialsError, TwoFactorRequiredError,
│   │              ChallengeRequiredError, AccountSuspendedError
│   ├── RateLimitedError (retry_after) ── ActionBlockedError
│   ├── NotFoundError, UploadError, UnsupportedOperationError
│   └── NetworkError ── RequestTimeoutError
├── MediaValidationError ── CaptionError
├── BotError: CommandError (CommandNotFound, CheckFailure), TaskNotRegisteredError
├── SchedulerError: JobNotFoundError, InvalidTriggerError
└── PluginError: PluginNotFoundError, PluginManifestError, PluginDependencyError,
                 PluginApprovalRequired, PluginPermissionError
```

instagrapi exceptions are mapped to these, with a hint explaining what to do.

## CLI

```
instax init [DIR] [--name N] [-y] [--force]
instax start [-c CONFIG] [-b bot.py] [-d]      instax stop      instax status
instax run COMMAND [ARGS...] [--offline]        instax logs [-n 50] [-f] [--audit]
instax doctor                                   instax version
instax plugin list|install SRC [-y]|enable|disable|remove|approve|update|configure NAME k=v...|create NAME
instax schedule list|add TASK --daily/--weekly/--monthly/--cron/--every/--once/--jalali-monthly|pause|resume|remove|run-now|history
instax review list|approve ID [--text T]|reject ID
instax auth store USERNAME [--totp]|forget USERNAME
```
