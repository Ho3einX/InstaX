# Configuration

InstaX reads one YAML file, validated with pydantic. Lookup order: the path passed to
`Bot(...)` or `--config`, then `$INSTAX_CONFIG`, then `./instax.yaml`; with none of those,
defaults are used. Relative paths are resolved against the directory of the config file.
Unknown keys are rejected.

## Secrets are rejected

A config that contains a value under a key that looks like a secret (`password`,
`passwd`, `secret`, `token`, `api_key`, `totp`, `sessionid`, `cookie`, `authorization`,
`private_key`) fails validation. Keys ending in `_env`, `_file`, `_path` or `_dir` are
allowed because they only name an environment variable or a location:

```yaml
plugins:
  config:
    notifications:
      telegram: {enabled: true, chat_id: "123456", token_env: INSTAX_TELEGRAM_TOKEN}  # ok
      # bot_token: "123:abc"   <- rejected
```

## Minimal example (the specification's layout)

```yaml
bot:
  name: "My Instagram Bot"
  timezone: "Asia/Tehran"
instagram:
  session_file: "sessions/account.json"
scheduler:
  enabled: true
  storage: "sqlite"          # shorthand for storage: {backend: sqlite}
plugins:
  directory: "plugins"
  auto_load: true
logging:
  level: "INFO"
  file: "logs/instax.log"
```

## Full reference

```yaml
bot:
  name: instax-bot
  timezone: null              # IANA name; default for scheduler.timezone (e.g. Asia/Tehran)
  prefix: "!"                 # DM command prefix
  data_dir: data
  workers: 4                  # max concurrently running commands
  command_access: owners      # owners | anyone
  owners: [your_username]     # who may run DM commands
  case_insensitive: true
  shutdown_timeout: 20

instagram:
  profile: default            # active account profile
  session_file: data/sessions/default.json
  env_prefix: INSTAX_         # reads INSTAX_USERNAME / INSTAX_PASSWORD / INSTAX_TOTP_SEED
  accounts:                   # additional named profiles
    brand: {session_file: data/sessions/brand.json, env_prefix: BRAND_, proxy_env: BRAND_PROXY}
  min_request_delay: 2.0      # seconds between two requests of one account
  request_timeout: 60
  max_retries: 2              # network retries, read calls only
  rate_limit_cooldown: 300    # pause after PleaseWaitFewMinutes / 429 (doubles on repeats)
  action_block_cooldown: 3600 # pause after feedback_required
  executor_workers: 2
  auto_relogin: true
  dry_run: false              # never publish/comment/send; log to the audit log instead
  locale: null                # e.g. en_US
  timezone_offset: null       # seconds, passed to instagrapi
  proxy_env: null             # env var holding a proxy URL
  dm_polling: {enabled: true, interval: 60, thread_amount: 20, message_amount: 10}

scheduler:
  enabled: true
  timezone: UTC               # wall-clock triggers; defaults to bot.timezone, then UTC
  poll_interval: 1.0
  max_workers: 4
  misfire_grace_seconds: 3600
  lock_timeout_seconds: 3600
  storage:                    # or just `storage: sqlite` / `storage: postgres`
    backend: sqlite           # sqlite | postgres
    path: data/instax.db      # sqlite file
    dsn_env: INSTAX_POSTGRES_DSN

plugins:
  directory: plugins          # third-party plugins are copied here
  state_file: data/plugins.json
  enabled: [analytics]
  auto_load: true             # load enabled+approved plugins at start; false: only on enable()
  trust_builtin: true         # built-in plugins are pre-approved
  config:
    analytics: {snapshot_time: "09:00"}

logging:
  level: INFO
  format: text                # text | json (structured)
  file: logs/instax.log
  audit_file: logs/audit.jsonl
```

## Several account profiles

`Bot(config, profile="brand")` uses `instagram.accounts.brand`. The default profile uses
the paths exactly as configured; any other profile gets its own scheduler SQLite file and
plugin state file, with the profile name inserted before the suffix
(`data/instax.db` → `data/instax.brand.db`, `data/plugins.json` → `data/plugins.brand.json`).
The bot database is always `data/<profile>.db`. With the PostgreSQL job store, point each
profile at its own database.

## Environment variables

| Variable | Meaning |
| --- | --- |
| `INSTAX_USERNAME`, `INSTAX_PASSWORD` | Credentials (prefix configurable per profile) |
| `INSTAX_TOTP_SEED` | Authenticator seed for 2FA (a 6-digit code is generated at login) |
| `INSTAX_TOTP_CODE` | One-off 2FA code instead of a seed |
| `INSTAX_CONFIG` | Config path |
| `INSTAX_POSTGRES_DSN` | PostgreSQL DSN when `scheduler.storage.backend: postgres` |
| `INSTAX_TELEGRAM_TOKEN`, `INSTAX_WEBHOOK_URL` | Default env names used by the notifications plugin |
| `INSTAX_LIVE_TESTS=1` | Enables the live test suite |

## Built-in plugin settings

| Plugin | Main keys |
| --- | --- |
| analytics | `snapshot_time` (null disables), `media_amount`, `export_dir` |
| daily_publisher | `media_dir`, `publish_time`, `days`, `timezone`, `caption_templates`, `hashtag_presets`, `default_preset`, `hashtags_per_post`, `location`, `video_as_reel`, `move_published`, `notify_on_failure`, `notify_on_success` |
| content_manager | `library_dirs`, `hashtag_groups` |
| smart_comments | `poll_interval` (min 120), `media_amount`, `comments_per_media`, `suggest_for`, `templates`, `ignore_spam`, `keywords` |
| auto_reply | `mode` (approval or auto), `rules`, `fallback_reply`, `include_groups`, `thread_cooldown_seconds`, `daily_cap`, `ignore_commands` |
| notifications | `telegram`, `webhook`, `desktop`, `on_publish`, `on_publish_failure`, `on_errors`, `on_review`, `on_job_failure`, `on_rate_limit` |
| backup | `backup_dir`, `keep`, `schedule` (cron), `include_followers`, `followers_amount` |
| workflow | `workflow_dir`, `inline` |

Plugins may read and write files only inside their own data directory and directories
configured under keys ending in `_dir` or `_dirs`.

Change plugin settings without editing YAML:

```bash
instax plugin configure daily_publisher media_dir='"media/queue"' hashtags_per_post=10
```
