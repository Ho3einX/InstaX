from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from instax import exceptions as ex
from instax.messaging import DMPoller
from instax.storage import KeyValueStore
from tests.helpers import make_instagram, make_jpeg


async def test_account_module(tmp_path):
    fake, ig, db = await make_instagram(tmp_path)
    for n in ("a", "b"):
        fake.add_follower(n)
    fake.add_media("one #x", like_count=10, comment_count=2)
    fake.add_media("old", like_count=99, taken_at=datetime.now(timezone.utc) - timedelta(days=30))
    await ig.account.snapshot()
    fake.add_follower("c")
    stats = await ig.stats()
    assert stats.followers == 3 and stats.media_count == 2
    summary = await ig.activity_summary(7)
    assert summary.posts == 1 and summary.likes == 10 and summary.follower_change == 1
    assert summary.top_hashtags == [("x", 1)]
    prof = await ig.edit_profile(full_name="New Name", biography="bio")
    assert prof.full_name == "New Name"
    with pytest.raises(ex.InstaXError):
        await ig.edit_profile(password="x")
    with pytest.raises(ex.InstaXError):
        await ig.set_biography("x" * 151)
    await ig.change_profile_picture(make_jpeg(tmp_path / "pic.jpg", (500, 500)))
    assert fake.called("account_change_picture") == 1
    assert [u.username for u in await ig.followers()] == ["a", "b", "c"]
    await db.close()


async def test_comment_replies_need_approval(tmp_path):
    fake, ig, db = await make_instagram(tmp_path)
    media = fake.add_media("post")
    fake.add_comment(media.id, "alice", "How much is it?")
    new = await ig.new_comments()
    assert len(new) == 1 and await ig.new_comments() == []
    item = await ig.request_comment_reply(new[0], "DM us please")
    assert fake.called("media_comment") == 0, "nothing is posted before approval"
    again = await ig.request_comment_reply(new[0], "dup")
    assert again.id == item.id
    await ig.review.edit(item.id, text="Thanks! Price is in bio")
    done = await ig.review.approve(item.id)
    assert done.status == "executed"
    assert fake.calls[-1][0] == "media_comment" and fake.calls[-1][1][1] == "Thanks! Price is in bio"
    with pytest.raises(ex.ReviewError):
        await ig.review.approve(item.id)
    await db.close()


async def test_comment_reply_rejected_and_foreign_media_refused(tmp_path):
    fake, ig, db = await make_instagram(tmp_path)
    item = await ig.review.submit("comment_reply", {"media_id": "5_999", "comment_pk": "1", "text": "x"})
    rejected = await ig.review.reject((await ig.review.submit("comment_reply", {"media_id": "1"})).id)
    assert rejected.status == "rejected"
    result = await ig.review.approve(item.id)
    assert result.status == "failed" and "does not belong" in result.error
    assert fake.called("media_comment") == 0
    await db.close()


async def test_dm_poller(tmp_path):
    fake, ig, db = await make_instagram(tmp_path)
    fake.add_incoming_dm("bob", "old message")
    got = []

    async def handler(msg):
        got.append((msg.username, msg.text))

    poller = DMPoller(ig.client, KeyValueStore(db, "dm"), handler)
    assert await poller.poll_once() == []  # backlog skipped on first run
    fake.add_incoming_dm("bob", "!profile")
    fake.add_incoming_dm("carol", "hello")
    await poller.poll_once()
    assert sorted(got) == [("bob", "!profile"), ("carol", "hello")]
    await ig.send_message(next(iter(fake.threads)), "reply")
    got.clear()
    await poller.poll_once()
    assert got == []  # own messages and already seen ones are ignored
    # a new poller with the same storage does not replay
    p2 = DMPoller(ig.client, KeyValueStore(db, "dm"), handler)
    await p2.poll_once()
    assert got == []
    await db.close()
