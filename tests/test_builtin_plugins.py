from __future__ import annotations

import csv
import json

import httpx
import pytest

from instax.messaging import IncomingMessage
from instax.models import DirectMessageItem, DirectThreadItem, UserSummary
from tests.helpers import make_bot, make_jpeg, make_mp4


async def started_bot(tmp_path, plugins, config=None, fake=None):
    fake, bot = make_bot(tmp_path, fake, plugins={"enabled": plugins, "config": config or {}})
    await bot.start()
    return fake, bot


def dm(text, username="alice", thread="900", msg_id="1"):
    user = UserSummary(pk="55", username=username)
    thread_item = DirectThreadItem(id=thread, pk=thread, users=[user])
    return IncomingMessage(
        DirectMessageItem(id=msg_id, thread_id=thread, user_id="55", text=text, timestamp=None), thread_item, user
    )


def test_all_builtins_discovered(tmp_path):
    _, bot = make_bot(tmp_path)
    names = bot.plugins.builtin_names()
    assert names == [
        "analytics",
        "auto_reply",
        "backup",
        "content_manager",
        "daily_publisher",
        "notifications",
        "smart_comments",
        "workflow",
    ]
    for n in names:
        info = bot.plugins.info(n)
        assert info.builtin and info.approved and info.version == "1.0.0"


async def test_analytics(tmp_path):
    fake, bot = await started_bot(tmp_path, ["analytics"], {"analytics": {"export_dir": str(tmp_path / "exp")}})
    fake.add_follower("a")
    fake.add_media("p1 #sun", like_count=10, comment_count=1)
    fake.add_media("p2 #sun #sea", like_count=30, comment_count=3)
    plugin = bot.plugins.loaded["analytics"]
    await plugin.snapshot()
    rows = await plugin.records.list("snapshots")
    rows[0]["captured_at"] -= 86400
    await plugin.records.clear("snapshots")
    await plugin.records.add("snapshots", rows[0], created_at=rows[0]["captured_at"])
    fake.add_follower("b")
    await plugin.snapshot()
    growth = await plugin.follower_growth(7)
    assert growth["change"] == 1 and growth["points"] == 2 and growth["per_day"] == pytest.approx(1, rel=0.01)
    perf = await plugin.post_performance()
    assert perf[0]["likes"] == 30 and perf[0]["engagement_rate"] == 1650.0
    assert (await plugin.hashtags())[0]["hashtag"] in ("sun", "sea")
    paths = await plugin.export("csv")
    with open(paths[0]) as fh:
        assert len(list(csv.DictReader(fh))) == 2
    jpath = (await plugin.export("json"))[0]
    assert json.loads(jpath.read_text())["growth_30d"]["change"] == 1
    ctx = await bot.invoke("stats")
    assert "2 followers" in ctx.replies[0]
    assert "+1" in (await bot.invoke("growth 7")).replies[0]
    job = await bot.scheduler.get("analytics-daily-snapshot")
    assert job.task == "analytics.snapshot"
    await bot.stop()


async def test_daily_publisher_folder_queue_calendar(tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    make_jpeg(media / "01_sunset.jpg")
    (media / "01_sunset.jpg.txt").write_text("Custom caption")
    album = media / "02_album"
    album.mkdir()
    make_jpeg(album / "a.jpg")
    make_jpeg(album / "b.jpg")
    make_mp4(media / "03_clip.mp4")
    cfg = {
        "daily_publisher": {
            "media_dir": str(media),
            "publish_time": "18:00",
            "caption_templates": ["Hello {name} on {weekday}"],
            "hashtag_presets": {"travel": ["travel", "sea", "sun"]},
            "default_preset": "travel",
            "hashtags_per_post": 2,
        }
    }
    fake, bot = await started_bot(tmp_path, ["daily_publisher"], cfg)
    plugin = bot.plugins.loaded["daily_publisher"]
    cal = await plugin.calendar(3)
    assert len(cal) == 3 and cal[0]["files"] == ["01_sunset.jpg"] and cal[1]["kind"] == "carousel"
    info = await plugin.publish_next()
    assert info["kind"] == "photo"
    assert fake.medias[0].caption_text.startswith("Custom caption\n\n#")
    assert (media / "published" / "01_sunset.jpg").exists()
    info = await plugin.publish_next()
    assert info["kind"] == "carousel" and fake.called("album_upload") == 1
    extra = make_jpeg(media / "zz_queued.jpg")
    await plugin.enqueue(str(extra), "From queue")
    info = await plugin.publish_next()
    assert info["files"] == ["zz_queued.jpg"] and await plugin.queue() == []
    info = await plugin.publish_next()
    assert info["kind"] == "reel" and fake.medias[0].caption_text.startswith("Hello 03 clip on")
    assert await plugin.publish_next() is None
    assert (await bot.scheduler.get("daily-publisher")).task == "daily_publisher.publish_next"
    with pytest.raises(Exception, match="may not access"):
        await plugin.enqueue("/etc/passwd")
    await bot.stop()


async def test_daily_publisher_failure_notifies(tmp_path):
    from instagrapi.exceptions import PhotoNotUpload

    media = tmp_path / "media"
    media.mkdir()
    make_jpeg(media / "a.jpg")
    fake, bot = await started_bot(tmp_path, ["daily_publisher"], {"daily_publisher": {"media_dir": str(media)}})
    bot.instagram.publisher._sleep = lambda s: __import__("asyncio").sleep(0)
    fake.fail_next("photo_upload", PhotoNotUpload("x"), times=3)
    log = bot.notifications.notifiers[0]
    with pytest.raises(Exception):
        await bot.plugins.loaded["daily_publisher"].publish_next()
    assert any(n["title"] == "Publishing failed" for n in log.sent)
    await bot.stop()


async def test_content_manager(tmp_path):
    lib = tmp_path / "lib"
    (lib / "food").mkdir(parents=True)
    make_jpeg(lib / "food" / "pizza.jpg")
    make_jpeg(lib / "loose.jpg")
    fake, bot = await started_bot(
        tmp_path,
        ["content_manager"],
        {"content_manager": {"library_dirs": [str(lib)], "hashtag_groups": {"food": ["#Food", "yum"]}}},
    )
    cm = bot.plugins.loaded["content_manager"]
    assert (await cm.scan())["added"] == 2
    assert await cm.categories() == {"food": 1, "uncategorized": 1}
    await cm.categorize(str(lib / "loose.jpg"), "travel", ["beach"])
    assert (await cm.library(tag="beach"))[0]["category"] == "travel"
    await cm.save_caption("summer", "Hot days")
    assert (await cm.captions("summer")) == {"summer": ["Hot days"]}
    draft = await cm.create_draft(str(lib / "food" / "pizza.jpg"), "Pizza night", hashtag_group="food", category="food")
    assert draft.hashtags == ["food", "yum"] and draft.status == "ready"
    assert "Pizza night" in (await bot.invoke("drafts")).replies[0]
    assert (await bot.invoke("hashtags food add dinner")).replies[0] == "#food #yum #dinner"
    assert cm.validate(str(lib / "food" / "pizza.jpg"), "photo")["ok"]
    await bot.stop()


async def test_smart_comments_review_flow(tmp_path):
    fake, bot = await started_bot(tmp_path, ["smart_comments"])
    m = fake.add_media("my post")
    fake.add_comment(m.id, "alice", "How much is this?")
    fake.add_comment(m.id, "bob", "love it")
    fake.add_comment(m.id, "spammer", "follow me for free followers http://x")
    sc = bot.plugins.loaded["smart_comments"]
    stats = await sc.check()
    assert stats["new"] == 3 and stats["suggested"] == 2
    pending = await bot.review.list()
    assert {p.payload["username"] for p in pending} == {"alice", "bob"}
    assert fake.called("media_comment") == 0, "never posts without approval"
    ctx = await bot.invoke(f"approve {pending[0].id} Thanks, sent you a DM")
    assert "executed" in ctx.replies[0]
    assert fake.called("media_comment") == 1 and fake.calls[-1][1][1] == "Thanks, sent you a DM"
    # plugins cannot approve
    assert not hasattr(sc.review, "approve")

    class Custom:
        async def suggest(self, comment, classification):
            return f"custom {classification.label}"

    sc.set_suggester(Custom())
    fake.add_comment(m.id, "carol", "Is it available?")
    await sc.check()
    newest = (await bot.review.list())[-1]
    assert newest.payload["text"] == "custom availability"
    await bot.stop()


async def test_auto_reply_approval_and_auto(tmp_path):
    cfg = {
        "auto_reply": {
            "rules": [
                {"name": "price", "keywords": ["price", "how much"], "reply": "Hi {username}, prices are in our bio"},
                {"name": "hours", "keywords": ["open"], "reply": "We are open 9-18", "approval": False},
            ],
            "thread_cooldown_seconds": 60,
        }
    }
    fake, bot = await started_bot(tmp_path, ["auto_reply"], cfg)
    fake.add_incoming_dm("alice", "seed", thread_id="900")
    await bot.handle_message(dm("what's the price?"))
    items = await bot.review.list()
    assert len(items) == 1 and items[0].payload["text"] == "Hi alice, prices are in our bio"
    assert fake.called("direct_answer") == 0
    await bot.handle_message(dm("what's the price?", msg_id="2"))
    assert len(await bot.review.list()) == 1, "thread cooldown"
    await bot.handle_message(dm("are you open?", thread="901", msg_id="3", username="bob"))
    assert fake.called("direct_answer") == 1 and fake.calls[-1][1][1] == "We are open 9-18"
    await bot.handle_message(dm("!help", thread="902", msg_id="4", username="carol"))
    assert len(await bot.review.list()) == 1, "commands are ignored by auto_reply"
    assert "rule=price" in (await bot.invoke("autoreply 'how much'")).replies[0]
    await bot.review.approve(items[0].id)
    assert fake.called("direct_answer") == 2
    await bot.stop()


async def test_notifications_plugin(tmp_path, monkeypatch):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setenv("TG_TOKEN", "1:x")
    orig = httpx.AsyncClient.__init__

    def patched(self, *a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        orig(self, *a, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched)
    cfg = {"notifications": {"telegram": {"enabled": True, "chat_id": "7", "token_env": "TG_TOKEN"}}}
    fake, bot = await started_bot(tmp_path, ["notifications"], cfg)
    assert [n.name for n in bot.notifications.notifiers] == ["log", "telegram"]
    await bot.instagram.publish_photo(make_jpeg(tmp_path / "x.jpg"), "hello")
    await bot.events.drain()
    assert any("Published" in s["text"] for s in sent)
    await bot.review.submit("dm_reply", {"thread_id": "1", "text": "hey"})
    assert any("Approval needed" in s["text"] for s in sent)
    await bot.plugins.disable("notifications")
    assert [n.name for n in bot.notifications.notifiers] == ["log"]
    await bot.stop()


async def test_backup_depends_on_analytics(tmp_path):
    fake, bot = await started_bot(tmp_path, ["backup"], {"backup": {"include_followers": True}})
    assert list(bot.plugins.loaded) == ["analytics", "backup"]
    fake.add_follower("z")
    await bot.instagram.publish_photo(make_jpeg(tmp_path / "x.jpg"), "hi")
    b = bot.plugins.loaded["backup"]
    path = await b.create()
    data = b.read_backup(path)
    assert data["account"]["profile"]["username"] == "fake_account"
    assert data["publishing_history"][0]["status"] == "published"
    assert "analytics" in data and data["followers"][0]["username"] == "z"
    assert oct(__import__("os").stat(path).st_mode & 0o777) == "0o600"
    archives = b._dir()
    for i in range(12):
        (archives / f"instax-backup-2000010{i:02d}-000000.zip").write_bytes(b"x")
    await b.create()
    assert len(b.list_backups()) == 10
    with pytest.raises(Exception, match="required by backup"):
        await bot.plugins.disable("analytics")
    await bot.stop()


async def test_workflow_plugin(tmp_path):
    wf_dir = tmp_path / "workflows"
    wf_dir.mkdir()
    (wf_dir / "dm.yaml").write_text("""
workflows:
  - name: greet
    trigger:
      event: message
      condition: {field: text, op: icontains, value: hello}
    actions:
      - type: review_dm_reply
        text: "Hello {username}!"
      - type: notify
        title: Greeting
        message: "{username} said hello"
""")
    fake, bot = await started_bot(tmp_path, ["workflow"], {"workflow": {"workflow_dir": str(wf_dir)}})
    plugin = bot.plugins.loaded["workflow"]
    assert list(plugin.engine.workflows) == ["greet"]
    await bot.handle_message(dm("Hello there"))
    items = await bot.review.list()
    assert items[0].payload["text"] == "Hello alice!" and items[0].source == "workflow:greet"
    assert any(n["title"] == "Greeting" for n in bot.notifications.notifiers[0].sent)
    assert "greet" in (await bot.invoke("workflows")).replies[0]
    await bot.stop()
