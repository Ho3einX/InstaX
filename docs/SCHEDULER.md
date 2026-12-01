# Scheduler

A persistent async job scheduler. Jobs are stored (SQLite by default, PostgreSQL optional),
survive restarts, and refer to their task **by name**, so after a restart the code that
registers the task makes the job runnable again.

```python
@bot.task
async def publish_daily_post(): ...


bot.scheduler.daily(time="18:00", task="publish_daily_post")  # a registered task name
bot.scheduler.daily(time="18:00", task=publish_daily_post)  # or a callable
```

## Triggers

| Method | Example | Notes |
| --- | --- | --- |
| `daily(time, task)` | `daily(time="18:00", task="post")` | wall-clock time in the job's timezone |
| `weekly(days, time, task)` | `weekly(days=["mon", "fri"], time="09:00", task="post")` | |
| `monthly(day, time, task)` | `monthly(day=-1, time="23:00", task="report")` | `-1` is the last day; days past the month end are clamped |
| `cron(expr, task)` | `cron("*/15 9-17 * * mon-fri", task="check")` | 5-field cron, names, ranges, steps, `@daily`/`@hourly`/... |
| `once(at, task)` | `once("2026-12-24T20:00", task="greeting")` | naive datetimes use the scheduler timezone |
| `every(seconds, task)` / `recurring(...)` | `every(900, task="poll")` | fixed interval |
| `jalali_monthly(day, time, task)` | `jalali_monthly(day=1, time="09:00", task="report")` | Persian calendar, needs `instax[jalali]`, default tz Asia/Tehran |
| `jalali_once(date, task)` | `jalali_once("1405-01-01 10:00", task="nowruz")` | |

All of them accept:

| Keyword | Default | Meaning |
| --- | --- | --- |
| `name` | `"<task>@<trigger>"` | unique job name; declaring the same name again updates the job and keeps its history |
| `tz` | scheduler timezone | IANA timezone for this job |
| `kwargs` | `{}` | JSON-serialisable keyword arguments for the task |
| `priority` | `0` | higher runs first when several jobs are due |
| `retry` | `RetryPolicy(max_attempts=3, base_delay=60, max_delay=3600)` | retries with exponential backoff and jitter |
| `misfire` | `"run_once"` | what to do with runs missed while the bot was down: `run_once`, `skip`, `run_all` |
| `misfire_grace` | `scheduler.misfire_grace_seconds` | how late a run may start before it counts as missed |
| `max_runs` | `None` | complete the job after N successful runs |
| `timeout` | `None` | cancel a run after N seconds (counts as a failure) |
| `paused` | `False` | create the job paused |

Declarations are synchronous so they can sit at module level; they are written to the
store when the scheduler starts (or immediately, if it is already running). In async code
`await bot.scheduler.add_job(task, trigger, ...)` persists right away.

### Timezones

The scheduler timezone is `scheduler.timezone`, which defaults to `bot.timezone`, then
UTC. Triggers compute the next fire time in their own timezone and store it as a UTC
timestamp, so DST transitions are handled: a local time that does not exist on the day
the clocks go forward runs one hour later (02:30 becomes 03:30 in Europe/Berlin), and a
time that occurs twice when they go back runs once, at the first occurrence.

### Callables as tasks

A callable is stored under a stable name: `<plugin>.<method>` for plugin methods,
`<module>.<qualname>` for other functions. Sync functions run in a worker thread, never
on the event loop. Because only the name is persisted, the code must declare the job again
on the next start (which it does when the declaration is at module level or in a plugin's
`on_load`). If it does not, the run fails with `TaskNotRegisteredError` and is recorded in
the history; nothing crashes. Lambdas and closures work but produce a warning, because
their name is not meaningful across code changes.

## Managing jobs

```python
await bot.scheduler.jobs()  # all jobs (or jobs("active"/"paused"/"completed"/"failed"))
await bot.scheduler.get("post@daily(at=18:00, tz=UTC)")
await bot.scheduler.pause(name)
await bot.scheduler.resume(name)  # recomputes the next run from now
await bot.scheduler.run_now(name)
await bot.scheduler.remove(name)
await bot.scheduler.history(name, limit=20)  # JobRun: status, attempt, started/finished, duration, error, result
```

CLI:

```bash
instax schedule list
instax schedule add publish_daily_post --daily 18:00 --tz Asia/Tehran
instax schedule add report --weekly mon,fri@09:00 --priority 5
instax schedule add backup.create --cron "0 3 * * *"
instax schedule add nowruz --jalali-monthly 1@09:00
instax schedule pause|resume|remove|run-now <name>
instax schedule history [<name>]
```

Jobs added with the CLI are stored and picked up by the running bot (it polls the store
every `scheduler.poll_interval` seconds); the task must be registered in the bot.

## Reliability

* **Persistence:** jobs, next run times, counters and the execution history live in the
  store. A restart continues where it stopped.
* **Missed runs:** after downtime, a run later than its grace period follows the job's
  `misfire` policy and `skip`ped runs are recorded as `missed`.
* **Interrupted runs:** runs that were in progress when the process died are marked
  `interrupted` at the next start and their job lock is released.
* **Duplicate prevention:** a job is claimed with a lock (owner + expiry) before it runs,
  and every run has a unique run key (`job id + scheduled time + attempt`) enforced by the
  database. Two schedulers on the same store never run the same occurrence twice.
* **Retries:** failures are retried according to the job's `RetryPolicy`. A
  `RateLimitedError` waits at least its `retry_after`. Missing tasks and shutdown
  cancellations are not retried. After the last attempt the job moves to its next regular
  occurrence (or `failed` for one-time jobs) and `job.failed` is emitted.
* **Concurrency:** at most `scheduler.max_workers` jobs run at once.
* **Graceful shutdown:** `stop()` waits up to `bot.shutdown_timeout` for running jobs and
  cancels the rest (recorded as failed with "cancelled during shutdown").

## Storage backends

```yaml
scheduler:
  storage: sqlite                     # shorthand
  # or
  storage:
    backend: postgres
    dsn_env: INSTAX_POSTGRES_DSN      # the DSN itself is read from this environment variable
```

`pip install "instax[postgres]"` installs asyncpg. Both stores implement the same
`JobStore` protocol (`instax.scheduler.store.JobStore`), so another backend only needs
those methods.

Testing note: the PostgreSQL store is tested against a fake `asyncpg` that executes the
generated SQL on SQLite (`tests/test_postgres_store.py`). That checks the SQL, placeholder
numbering, conflict handling and scheduler semantics, but not the PostgreSQL server
itself. `tests/test_scheduler.py::test_postgres_store_roundtrip` runs against a real
server when `INSTAX_TEST_POSTGRES_DSN` is set.

## Using the scheduler on its own

```python
from instax.scheduler import Scheduler, SQLiteJobStore


async def hello():
    print("hello")


tasks = {"hello": hello}
scheduler = Scheduler(SQLiteJobStore("jobs.db"), tasks.__getitem__, timezone="Asia/Tehran")
scheduler.daily(time="08:00", task="hello")
await scheduler.start()
```
