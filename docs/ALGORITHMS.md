# Algorithms and workflows

The algorithm engine runs your own decision logic on data about **your** account: your
posts, comments on your posts, DMs sent to you, your stats. It is for classifying,
filtering, analysing and deciding what to suggest. It is deliberately not a growth-hacking
tool:

* algorithms only see what InstaX hands them (events about your account, or data they
  read through the supported facade methods);
* anything that would reach another person (a comment reply, a DM) goes through the review
  queue and is sent only after you approve it. The facade given to algorithms refuses
  `send_message` / `send_to_user`; use `context.suggest_dm_reply(...)`;
* there is no like, follow, unfollow, mass-comment or mass-DM API anywhere in InstaX.

## Writing an algorithm

```python
from instax import Algorithm


class EngagementAlgorithm(Algorithm):
    async def execute(self, context):
        media = await context.instagram.get_recent_media()
        for post in media:
            if post.like_count > 100:
                context.logger.info("High engagement post: %s", post.id)


bot.algorithms.register(EngagementAlgorithm)
result = await bot.algorithms.run("EngagementAlgorithm")
```

Class attributes:

| Attribute | Default | Meaning |
| --- | --- | --- |
| `name` | class name | unique name |
| `triggers` | `()` | event names that run it automatically (`"comment.new"`, `"message"`, `"job.*"`, `"*"`) |
| `priority` | `0` | higher runs first in a chain |
| `conditions` | `[]` | declarative conditions on the event data (all must match) |
| `timeout` | `30.0` | seconds; a slow algorithm is stopped and recorded as `timeout` |
| `enabled` | `True` | instance attribute; disabled algorithms are skipped |

Override `async def condition(self, context) -> bool` for conditions in Python.

`context` provides:

| Name | |
| --- | --- |
| `context.event`, `context.data` | the triggering event and its data |
| `context.field("user.username", default)` | dotted lookup into the data |
| `context.instagram` | the facade (reads, your own publishing; no direct messaging) |
| `context.logger` | logger `instax.algorithms.<name>` |
| `context.results` | results of earlier algorithms in the same chain, by name |
| `context.state` | scratch dict for this dispatch |
| `context.stop()` | do not run lower-priority algorithms for this event |
| `context.classify(text)` | `Classification(label, scores, is_question, is_spam, keywords)` |
| `context.suggest_comment_reply(comment, text, reason=...)` | queue a reply for approval |
| `context.suggest_dm_reply(thread_id, text, reason=...)` | queue a DM reply for approval |

## Event triggers, conditions and chaining

```python
@bot.algorithms  # class decorator, same as register()
class Classify(Algorithm):
    triggers = ("comment.new",)
    priority = 100

    async def execute(self, context):
        result = context.classify(context.data.text)
        if result.is_spam:
            context.stop()
        return result.label


@bot.algorithms
class SuggestAnswer(Algorithm):
    triggers = ("comment.new",)
    priority = 10
    conditions = [{"field": "text", "op": "regex", "value": r"[?\u061f]\s*$"}]

    async def execute(self, context):
        label = context.results.get("Classify")
        item = await context.suggest_comment_reply(context.data, "Thanks! Details by DM.", reason=label)
        return item.id


@bot.task(every=900)
async def watch_comments():
    for comment in await bot.instagram.new_comments(media_amount=5):
        await bot.emit("comment.new", comment)
```

When the bot emits `comment.new`, every enabled algorithm whose `triggers` match runs in
priority order with one shared `context.results`.

### Condition language

A condition is `{"field": path, "op": op, "value": v}`, or `{"all": [...]}`,
`{"any": [...]}`, `{"not": {...}}`. Operators: `eq`, `ne`, `gt`, `gte`, `lt`, `lte`,
`contains`, `not_contains`, `icontains`, `contains_any`, `contains_all`, `startswith`,
`endswith`, `regex` (case-insensitive), `in`, `not_in`, `has_hashtag`, `len_gt`, `len_lt`,
`is_true`, `is_false`, and the unary `exists`, `missing`, `empty`, `not_empty`. A type
error counts as "no match". The same language is used by workflows.

## Analysis helpers

```python
from instax.algorithms import ContentClassifier, KeywordFilter, engagement_analysis, hashtag_analysis

classifier = ContentClassifier()  # labels: price_inquiry, availability, complaint,
classifier.add_rule("booking", ["reserve", "رزرو"])  # praise, greeting, spam (English and Persian)
classifier.classify("How much is it?")  # label=price_inquiry, is_question=True

kw = KeywordFilter(include=["price", "قیمت"], exclude=["giveaway"])
kw.matches("what's the price?")  # True

medias = await bot.instagram.get_recent_media(30)
followers = (await bot.instagram.stats()).followers
engagement_analysis(
    medias, followers
)  # avg/median interactions, best weekday and hour (UTC), by kind, trend, top posts
hashtag_analysis(medias, followers)  # per hashtag: posts, average likes/comments, best post
```

## History and performance monitoring

```python
bot.algorithms.history  # recent AlgorithmResult objects (status ok/skipped/error/timeout, duration_ms, output)
bot.algorithms.stats()  # per algorithm: runs, skipped, errors, avg_ms, max_ms, last_ms
```

Results (except skips) are also persisted in the bot database (`algorithm_runs` records).
A failing or slow algorithm is recorded and does not stop the chain or the bot.

## Workflows (no-code rules)

The `workflow` plugin runs event → condition → actions rules stored as YAML or JSON files in
`workflows/` (or inline in the config):

```yaml
workflows:
  - name: price-question
    trigger:
      event: message
      condition:
        any:
          - {field: text, op: contains_any, value: [price, "how much", "قیمت"]}
    cooldown_seconds: 3600
    cooldown_key: thread_id
    actions:
      - type: review_dm_reply
        text: "Hi {username}, our price list is in the highlights."
      - type: notify
        title: Price question
        message: "{username}: {text}"
```

Action types: `log`, `notify`, `emit` (as `workflow.<event>`), `run_task`, `call` (a
registered Python function), `set` (plugin storage), `review_dm_reply`,
`review_comment_reply`, `stop_if`. Text fields are templates with `{field}` placeholders
from the event data. `max_runs_per_hour` and `cooldown_seconds` limit how often a
workflow fires.

Custom Python functions:

```python
@bot.event
async def on_ready():
    engine = bot.plugins.loaded["workflow"].engine

    async def tag_vip(data, **args):
        return data.username in args.get("vips", [])

    engine.register_function("tag_vip", tag_vip)
```

```yaml
actions:
  - {type: call, function: tag_vip, args: {vips: [alice, bob]}}
```

`!workflows` lists loaded workflows and `!workflows reload` re-reads the files.
