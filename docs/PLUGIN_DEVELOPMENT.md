# Plugin development

A plugin is a `Plugin` subclass plus metadata: name, version, the permissions it needs,
the plugins it depends on, and an optional pydantic config schema.

```python
from instax.plugins import Plugin


class MyPlugin(Plugin):
    name = "my_plugin"
    version = "1.0.0"
    permissions = ("account.read", "scheduler")

    async def on_load(self):
        self.bot.scheduler.daily(time="21:00", task=self.report)

    async def on_ready(self):
        self.log.info("ready")

    async def report(self):
        stats = await self.bot.instagram.stats()
        self.log.info("followers: %s", stats.followers)
```

## Security model: nothing runs before you approve it

* Installing a plugin copies it into `plugins.directory` and reads its `plugin.json`
  **without importing any of its code**.
* The plugin's code is imported only after you approve the permissions it declares
  (`instax plugin install <src>` asks; `--yes` approves; in code `approve=True` or
  `await bot.plugins.approve(name)`).
* An approval is bound to the plugin's version, permission list and a hash of its files
  (or, for plugins defined in code, of its class source). Any change requires a new
  approval. Built-in plugins ship with InstaX and are pre-approved
  (`plugins.trust_builtin: true`).
* At runtime the plugin receives capabilities, not the bot: a permission-checked
  Instagram facade, a scoped scheduler, its own key-value store and record store, its own
  data directory. Using something it did not declare raises `PluginPermissionError`.
* Plugins can only **submit** to the review queue; approving is reserved to you.
* Every hook is isolated: an exception is logged, counted, passed to `on_error`, emitted as
  `plugin.error` and does not affect the bot or other plugins.

This is capability scoping, not an OS sandbox: approved Python code runs with your user's
privileges. Only approve plugins you trust.

## Permissions

| Permission | Grants |
| --- | --- |
| `account.read` | `account_info`, `user_info`, `stats`, `followers`, `following`, `activity_summary`, `insights` |
| `account.write` | `edit_profile`, `set_biography`, `change_profile_picture` |
| `media.read` | `recent_media`, `get_recent_media`, `publish_history` |
| `media.publish` | `publish_photo/video/reel/carousel/draft`, `edit_caption`, `drafts` |
| `comments.read` | `media_comments`, `new_comments` |
| `comments.reply` | `request_comment_reply` (queued for approval) |
| `direct.read` | `direct_threads` |
| `direct.reply` | `send_message` in existing threads, `request_dm_reply` (queued) |
| `review.read` | read the review queue |
| `storage` | `self.storage` (key-value) and `self.records` |
| `events` | `@listen` and `self.emit()` |
| `commands` | `@command` |
| `tasks` | `@task`, `@background`, `self.run_task()` |
| `scheduler` | `self.bot.scheduler` / `self.scheduler` / `self.schedule()` |
| `notifications` | `self.notify()`, `self.add_notifier()` |
| `network` | `self.http()` (an `httpx.AsyncClient`) |
| `filesystem` | `self.data_dir`, `self.check_path()` (own dir and configured `*_dir(s)`) |

## Two ways to ship a plugin

### 1. A directory with `plugin.json` (installable)

```
plugins/hello_world/
  plugin.json
  __init__.py
  plugin.py
```

```json
{
  "name": "hello_world",
  "version": "1.0.0",
  "description": "Example plugin",
  "author": "You",
  "entry": "plugin:HelloWorld",
  "instax": ">=0.1,<2",
  "dependencies": {"analytics": ">=1.0"},
  "python_requires": [],
  "permissions": ["account.read", "commands", "events", "storage", "tasks"]
}
```

`instax plugin create hello_world` scaffolds this layout. `python_requires` are installed
with pip only when you approve the plugin. The class's `name` and `version` must match the
manifest.

Sources:

```bash
instax plugin install analytics                         # built-in
instax plugin install ./plugins/hello_world             # local directory
instax plugin install git+https://github.com/you/repo   # Git (shallow clone, needs git)
instax plugin install pypi:instax-hello==1.0            # PyPI (wheel downloaded, not pip-installed)
instax plugin enable hello_world
```

### 2. A class in your own code

```python
bot.plugins.register(MyPlugin, approve=True, enable=True)
```

Metadata comes from the class attributes (`name`, `version`, `description`, `permissions`,
`dependencies`). Without `approve=True` the plugin is registered but not loaded until
`await bot.plugins.approve("my_plugin")`.

## The SDK

```python
from pydantic import BaseModel, Field
from instax.plugins import Plugin, background, command, listen, task


class Config(BaseModel):  # config schema: validated, defaults applied
    greeting: str = "Hello"
    limit: int = Field(10, ge=1, le=100)


class HelloWorld(Plugin):
    name = "hello_world"
    version = "1.0.0"
    Config = Config

    async def on_load(self): ...  # after hooks are registered
    async def on_ready(self): ...  # once the bot is started and logged in
    async def on_unload(self): ...  # disable, reload, shutdown
    async def on_config_change(self, old, new): ...
    async def on_error(self, error, where): ...

    @command("hello", description="Say hello")
    async def hello(self, ctx, name: str = ""):
        await ctx.reply(f"{self.config.greeting} {name}")

    @listen("message")
    async def on_message(self, message):
        await self.storage.set("last", message.text)

    @task("hello_world.report")  # usable by the scheduler and workflows
    async def report(self):
        return await self.storage.get("last")

    @background(interval=300)
    async def every_five_minutes(self): ...
```

Inside a plugin:

| Attribute | What it is |
| --- | --- |
| `self.config` | validated config (`plugins.config.<name>` in YAML, or `instax plugin configure`) |
| `self.log` / `self.logger` | logger `instax.plugin.<name>` |
| `self.instagram` / `self.bot.instagram` | permission-checked facade |
| `self.bot` | view with `instagram`, `scheduler`, `log`, `emit`, `notify`, `name` |
| `self.scheduler` | scheduler scoped to this plugin (jobs owned by it) |
| `self.storage`, `self.records` | per-plugin key-value and append-only records |
| `self.data_dir`, `self.check_path()` | per-plugin directory and path checks |
| `self.review` | submit/list review items |
| `self.dependency("analytics")` | a declared dependency's loaded plugin instance |
| `self.notify(...)`, `self.emit(...)`, `self.http()`, `self.run_task(...)` | as in the table above |

### Scheduling from a plugin

```python
async def on_load(self):
    self.bot.scheduler.daily(time="18:00", task=self.publish)  # a method
    self.schedule("cron", "0 9 * * mon", "hello_world.report", name="weekly-report")
```

Jobs are owned by the plugin (`instax schedule list` shows the owner). Callables passed as
`task=` are forgotten when the plugin unloads, so an unloaded plugin's code never runs;
the persisted job reports `TaskNotRegisteredError` until the plugin is loaded again.

## Lifecycle and management

```python
await bot.plugins.install("analytics")
await bot.plugins.enable("analytics")  # resolves and enables dependencies first
await bot.plugins.disable("analytics")  # refuses while another enabled plugin depends on it
await bot.plugins.reload("analytics")  # re-imports the code (third-party plugins)
await bot.plugins.update("hello_world")  # re-fetch from its source; needs re-approval
await bot.plugins.configure("analytics", {"snapshot_time": "08:00"})
await bot.plugins.remove("hello_world")
bot.plugins.list_plugins()
```

With `plugins.auto_load: true` (default) enabled plugins load when the bot starts, in
dependency order; plugin code is imported only then (lazy loading).

Dependencies are version-checked (PEP 440 specifiers), cycles are reported, and the
manifest's `instax` specifier is checked against the running InstaX version.

## Testing a plugin

```python
from instax.testing import use_fake_client

bot = Bot({...})
fake = use_fake_client(bot)
bot.plugins.register(MyPlugin, approve=True, enable=True)
await bot.start()
await bot.scheduler.run_now("my_plugin.report@daily(at=21:00, tz=UTC)")
```

See `tests/test_plugins.py`, `tests/test_spec_api.py` and `examples/plugins/hello_world`.
