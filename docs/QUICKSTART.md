# Quick start

## 1. Create a project

```bash
instax init mybot
cd mybot
```

`init` asks for a bot name, the DM command prefix, the usernames allowed to run DM
commands (owners), a timezone and the built-in plugins to enable. It creates:

```
mybot/
  instax.yaml      configuration (no secrets)
  bot.py           your bot
  .env.example     the environment variables you need
  data/            sessions, databases, plugin state (mode 0700)
  logs/  media/  plugins/  workflows/
```

Use `instax init mybot -y` to accept the defaults.

The generated `instax.yaml` follows this shape (plus defaults for every other key):

```yaml
bot:
  name: "My Instagram Bot"
  timezone: "Asia/Tehran"
instagram:
  session_file: "data/sessions/default.json"
scheduler:
  enabled: true
  storage: "sqlite"
plugins:
  directory: "plugins"
  auto_load: true
logging:
  level: "INFO"
  file: "logs/instax.log"
```

## 2. Credentials

```bash
export INSTAX_USERNAME=your_username
export INSTAX_PASSWORD='your password'      # or: instax auth store your_username  (OS keyring)
instax doctor
```

## 3. Try it without Instagram first

Set `instagram.dry_run: true` in `instax.yaml` to log in and read data while never
publishing, commenting or sending messages (each skipped action is written to the audit
log). Or run the fully offline demo:

```bash
python examples/offline_demo.py
python examples/spec_quickstart.py --offline
```

## 4. Start the bot

```bash
instax start          # foreground; Ctrl+C for a graceful shutdown
instax start -d       # background; output in logs/instax.out
instax status
instax stop
```

## 5. Talk to it

From an Instagram account listed in `bot.owners`, send a DM to the bot account:

```
!help
!profile
!status
```

Run a command locally without DMs:

```bash
instax run profile
instax run help --offline
```

## 6. Publish on a schedule

`bot.py` already contains:

```python
@bot.task
async def publish_daily_post(): ...


bot.scheduler.daily(time="18:00", task="publish_daily_post")
```

Put a photo at `media/daily.jpg`. The job is stored in `data/scheduler.db` and survives
restarts. List jobs with `instax schedule list`. A callable works too:
`bot.scheduler.daily(time="18:00", task=publish_daily_post)`.

## 7. Enable a plugin

```bash
instax plugin list
instax plugin enable smart_comments
instax start
```

`smart_comments` watches comments on your posts and queues suggested replies. Review them:

```
!review
!approve r_1234abcd
!approve r_1234abcd Thanks, check your DMs
!reject r_1234abcd
```

or from the terminal with `instax review list` / `instax review approve <id>`.

## 8. Write your own plugin or algorithm

```bash
instax plugin create my_plugin          # scaffold in plugins/my_plugin
instax plugin install plugins/my_plugin # shows the permissions and asks for approval
instax plugin enable my_plugin
```

Next: [BOT_DEVELOPMENT.md](BOT_DEVELOPMENT.md), [PLUGIN_DEVELOPMENT.md](PLUGIN_DEVELOPMENT.md),
[SCHEDULER.md](SCHEDULER.md), [ALGORITHMS.md](ALGORITHMS.md).
