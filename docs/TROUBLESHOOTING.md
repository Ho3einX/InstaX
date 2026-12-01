# Troubleshooting

Start with:

```bash
instax doctor            # environment, dependencies, config, credentials, session, databases, plugins
instax logs -n 100       # the bot log
instax logs --audit      # who did what: logins, publishes, approvals, plugin changes
```

Set `logging.level: DEBUG` (and `logging.format: json` for machine-readable logs) for more detail.

## Login and security checks

InstaX never tries to get around Instagram's security checks. When Instagram asks for
something, InstaX stops and tells you.

| Error | What it means | What to do |
| --- | --- | --- |
| `CredentialsError: Missing credentials` | no `INSTAX_USERNAME` / `INSTAX_PASSWORD` (or the profile's prefix) | export them, or `instax auth store <username>` and export only the username |
| `BadCredentialsError` | Instagram rejected the username or password | check them; log in once in the official app |
| `TwoFactorRequiredError` | the account uses 2FA | set `INSTAX_TOTP_SEED` (authenticator seed) or `INSTAX_TOTP_CODE` (one-off code) |
| `ChallengeRequiredError` | Instagram wants to confirm it is you (checkpoint, captcha, contact point) | open the official Instagram app, confirm the login, wait, then start the bot again |
| `LoginRequiredError` | the saved session expired | the bot logs in again automatically when `auto_relogin: true` and credentials are available |
| `AccountSuspendedError` | the account is disabled | resolve it with Instagram; InstaX cannot help |

The session file (`instagram.session_file`) is reused between runs so you do not log in
every time. It grants full access to the account: it is written with mode 0600, and
`doctor` warns if its permissions are wider. Delete it to force a fresh login.

## Rate limits and blocks

| Symptom | Meaning |
| --- | --- |
| `RateLimitedError` with `retry_after`, log "Pausing before the next request" | Instagram answered "please wait a few minutes" or HTTP 429. The account cools down for `rate_limit_cooldown` seconds (doubling on repeats); no request is sent meanwhile |
| `ActionBlockedError` (`feedback_required`) | Instagram blocked an action. The account cools down for `action_block_cooldown` seconds |

Do not lower the delays to "go faster". Increase `instagram.min_request_delay`, poll DMs
less often (`dm_polling.interval`), and reduce scheduled work. Scheduled jobs that hit a
rate limit are retried no earlier than `retry_after`.

## Publishing

* **`MediaValidationError`**: the file breaks a platform limit (format, size, aspect ratio,
  duration, caption length > 2200, more than 30 hashtags, more than 20 mentions, carousel
  outside 2–10 items). The message lists every problem. Limits are in
  `instax.media.MediaLimits` and can be overridden if Instagram changes them.
* **Video/reel upload asks for a thumbnail or MoviePy**: pass `thumbnail="cover.jpg"` or
  install instagrapi's video extras (see [INSTALLATION.md](INSTALLATION.md)).
* **"duplicate" result**: the same file and caption were already published; pass
  `allow_duplicate=True` to publish again on purpose.
* **Upload raised but the post exists**: InstaX looks for the post it just made and records
  the publish as `recovered` instead of publishing twice.
* `await bot.instagram.publish_history()` lists past attempts with their status and error.

## Scheduler

* **Job never runs**: `instax schedule list` shows status, next run (in the scheduler
  timezone) and owner. Paused or completed jobs do not run. Check `scheduler.enabled`.
* **`TaskNotRegisteredError` in `instax schedule history`**: the job's task name is not
  registered in the running bot (typo, removed `@bot.task`, a callable whose declaration no
  longer runs, or a plugin that is disabled). Register it again or `instax schedule remove`.
* **Wrong time**: set `bot.timezone` (or `scheduler.timezone`) to an IANA name like
  `Asia/Tehran`; a job can also have its own `tz=`.
* **Ran after downtime / did not run after downtime**: that is the job's `misfire` policy
  (`run_once` by default, `skip`, `run_all`) and `misfire_grace_seconds`.
* **Jalali triggers fail**: `pip install "instax[jalali]"`.
* **PostgreSQL**: `pip install "instax[postgres]"` and export the DSN in the variable named by
  `scheduler.storage.dsn_env` (default `INSTAX_POSTGRES_DSN`).

## Plugins

* **`PluginApprovalRequired`**: the plugin's permissions were not approved, or its version,
  permissions or files changed since the approval. Run `instax plugin approve <name>` (or
  `install ... --yes`) after reviewing them.
* **`PluginPermissionError`**: the plugin used something it did not declare. Add the
  permission to its manifest (or class `permissions`) and approve again.
* **Plugin enabled but not loaded**: the log says why (missing dependency, failing
  `on_load`, import error); in code, `bot.plugins.info(name).load_error`. Other plugins
  keep working. With `plugins.auto_load: false` plugins load only when enabled at runtime.
* **Git install fails**: `git` must be on PATH; private repositories need your own Git
  credentials.

## DMs and commands

* Commands from DMs need the prefix (`!help`) and, with `command_access: owners`, the
  sender must be in `bot.owners`.
* DMs are polled (`dm_polling.interval`, minimum 15 s); replies are not instant.
* Run a command locally without DMs: `instax run profile`, or `instax run help --offline`.

## Config

* **"Refusing config with inline secrets"**: remove the password/token from YAML and use an
  environment variable or a `*_env` key that names one.
* **"Extra inputs are not permitted"**: a misspelt key; the message gives its path.
* **Several bots in one process share data**: give each its own profile
  (`Bot(config, profile="brand")`); non-default profiles get their own job store and plugin
  state files automatically.

## Reporting a problem

Include `instax version`, `instax doctor` output and the relevant log lines (they never
contain passwords). Do not share your session file.
