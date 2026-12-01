from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from instax import Algorithm
from instax.algorithms import (
    AlgorithmEngine,
    ContentClassifier,
    KeywordFilter,
    engagement_analysis,
    evaluate,
    hashtag_analysis,
    validate_condition,
)
from instax.exceptions import WorkflowError
from instax.models import MediaItem
from instax.workflows import WorkflowEngine, WorkflowServices, render
from tests.helpers import make_bot


def media(pk, caption, likes, comments, days_ago=0, hour=12):
    return MediaItem(pk=str(pk), id=str(pk), code=f"c{pk}", media_type=1, caption=caption, like_count=likes,
                     comment_count=comments,
                     taken_at=datetime(2026, 11, 30, hour, tzinfo=timezone.utc) - timedelta(days=days_ago))


def test_conditions():
    data = {"text": "How much is the price?", "user": {"name": "ali"}, "n": 5, "tags": ["a"]}
    assert evaluate({"field": "text", "op": "icontains", "value": "PRICE"}, data)
    assert evaluate({"all": [{"field": "n", "op": "gt", "value": 3}, {"field": "user.name", "op": "eq",
                                                                       "value": "ali"}]}, data)
    assert evaluate({"any": [{"field": "n", "op": "lt", "value": 1}, {"field": "tags", "op": "contains",
                                                                       "value": "a"}]}, data)
    assert evaluate({"not": {"field": "missing", "op": "exists"}}, data)
    assert not evaluate({"field": "n", "op": "gt", "value": "abc"}, data)
    assert evaluate({"field": "text", "op": "regex", "value": r"\?$"}, data)
    for bad in ({"field": "x"}, {"field": "x", "op": "bogus", "value": 1}, {"all": "x"},
                {"field": "x", "op": "regex", "value": "("}):
        with pytest.raises(WorkflowError):
            validate_condition(bad)


def test_classifier_and_filters():
    c = ContentClassifier()
    r = c.classify("How much is this?")
    assert r.label == "price_inquiry" and r.is_question
    assert c.classify("قیمت چنده؟").label == "price_inquiry"
    assert c.classify("This is amazing, love it").label == "praise"
    assert c.classify("check my page for free followers http://x.y").is_spam
    assert c.classify("ok").label == "other"
    assert c.classify("where are you located").label == "question"
    f = KeywordFilter(include=["price", "cost"], exclude=["spam"])
    assert f.matches("what's the price") and not f.matches("price spam") and not f.matches("priceless")


def test_hashtag_and_engagement_analysis():
    ms = [media(1, "a #sun #sea", 100, 10, 3), media(2, "b #sun", 50, 5, 2, hour=18), media(3, "c #rain", 10, 1, 1)]
    tags = hashtag_analysis(ms, followers=1000)
    assert tags[0]["hashtag"] == "sea" and {t["hashtag"] for t in tags} == {"sun", "sea", "rain"}
    sun = next(t for t in tags if t["hashtag"] == "sun")
    assert sun["posts"] == 2 and sun["avg_likes"] == 75
    eng = engagement_analysis(ms, followers=1000)
    assert eng["posts"] == 3 and eng["top_posts"][0]["interactions"] == 110
    assert eng["trend_percent"] < 0 and eng["avg_engagement_rate"] > 0


class Classify(Algorithm):
    triggers = ("comment.*",)
    priority = 10

    async def execute(self, context):
        return context.classify(context.data["text"]).label


class StopOnSpam(Algorithm):
    triggers = ("comment.new",)
    priority = 5

    async def execute(self, context):
        if context.results.get("Classify") == "spam":
            context.stop()
        return "checked"


class Suggest(Algorithm):
    triggers = ("comment.new",)
    priority = 1
    conditions = [{"field": "text", "op": "regex", "value": r"\?"}]

    async def execute(self, context):
        return "suggested"


class Slow(Algorithm):
    triggers = ("slow",)
    timeout = 0.01

    async def execute(self, context):
        await asyncio.sleep(1)


class Broken(Algorithm):
    triggers = ("comment.new",)
    priority = 7

    async def execute(self, context):
        raise ValueError("bug")


async def test_engine_chain_priorities_history_metrics():
    eng = AlgorithmEngine()
    for cls in (Suggest, StopOnSpam, Classify, Slow, Broken):
        eng.register(cls)
    res = await eng.dispatch("comment.new", {"text": "price?"})
    assert [r.algorithm for r in res] == ["Classify", "Broken", "StopOnSpam", "Suggest"]
    assert res[1].status == "error" and res[3].output == "suggested"
    res = await eng.dispatch("comment.new", {"text": "follow me http://spam"})
    assert [r.algorithm for r in res] == ["Classify", "Broken", "StopOnSpam"], "chain stopped"
    res = await eng.dispatch("comment.new", {"text": "nice"})
    assert res[-1].status == "skipped"
    assert (await eng.run("Slow")).status == "timeout"
    stats = eng.stats()
    assert stats["Classify"]["runs"] == 3 and stats["Broken"]["errors"] == 3 and stats["Suggest"]["skipped"] == 1
    assert len(eng.history) >= 10


async def test_bot_algorithms_and_review_suggestion(tmp_path):
    fake, bot = make_bot(tmp_path)

    @bot.algorithms
    class AutoSuggest(Algorithm):
        triggers = ("comment.new",)

        async def execute(self, context):
            if context.classify(context.data.text).is_question:
                item = await context.suggest_comment_reply(context.data, "Thanks! Check your DMs.")
                return item.id
            return None

    await bot.start()
    m = fake.add_media("post")
    fake.add_comment(m.id, "alice", "is it available?")
    comments = await bot.instagram.new_comments()
    await bot.emit("comment.new", comments[0])
    pending = await bot.review.list()
    assert len(pending) == 1 and pending[0].source == "algorithm"
    assert fake.called("media_comment") == 0
    stored = await __import__("instax.storage", fromlist=["RecordStore"]).RecordStore(bot.db).list("algorithm_runs")
    assert stored[0]["algorithm"] == "AutoSuggest"
    await bot.stop()


async def test_workflows():
    notes, emitted, dm, stored = [], [], [], {}

    async def notify(title, message, level="info"):
        notes.append((title, message))

    async def emit(name, data):
        emitted.append(name)

    async def request_dm_reply(thread_id, text, **kw):
        dm.append((thread_id, text))
        return type("Item", (), {"id": "r1"})()

    async def storage_set(k, v):
        stored[k] = v

    eng = WorkflowEngine(WorkflowServices(notify=notify, emit=emit, request_dm_reply=request_dm_reply,
                                          storage_set=storage_set))

    async def shout(data, suffix="!"):
        return data["text"].upper() + suffix

    eng.register_function("shout", shout)
    yaml_text = """
workflows:
  - name: price
    trigger:
      event: message
      condition: {field: text, op: contains_any, value: [price, "how much"]}
    cooldown_seconds: 60
    cooldown_key: username
    actions:
      - type: call
        function: shout
        args: {suffix: "?!"}
      - type: review_dm_reply
        text: "Hi {username}, about '{text}': see highlights. ({vars.step0})"
      - type: stop_if
        condition: {field: username, op: eq, value: bob}
      - type: notify
        title: Price question
        message: "{username} asked"
      - type: set
        key: "last:{username}"
        value: "{text}"
"""
    for item in eng.parse(yaml_text):
        eng.add(item)
    msg = {"text": "price please", "username": "ali", "thread_id": "77"}
    runs = await eng.handle("message", msg)
    assert runs[0].error is None and runs[0].actions_done == ["call", "review_dm_reply", "stop_if", "notify", "set"]
    assert dm == [("77", "Hi ali, about 'price please': see highlights. (PRICE PLEASE?!)")]
    assert notes == [("Price question", "ali asked")] and stored == {"last:ali": "price please"}
    assert await eng.handle("message", msg) == [], "cooldown per user"
    runs = await eng.handle("message", {"text": "how much", "username": "bob", "thread_id": "8"})
    assert runs[0].stopped and len(notes) == 1
    assert await eng.handle("message", {"text": "hello", "username": "x"}) == []
    dumped = eng.dump()
    eng2 = WorkflowEngine()
    for item in eng2.parse(dumped):
        eng2.add(item)
    assert "price" in eng2.workflows
    with pytest.raises(WorkflowError):
        eng.add({"name": "bad", "trigger": {"event": "x"}, "actions": [{"type": "exec", "code": "rm -rf"}]})
    bad = WorkflowEngine()
    bad.add({"name": "e", "trigger": {"event": "message"}, "actions": [{"type": "notify", "message": "x"}]})
    run = (await bad.handle("message", {}))[0]
    assert "does not provide" in run.error


def test_render():
    assert render("hi {user.name} {missing}", {"user": {"name": "a"}}) == "hi a {missing}"
