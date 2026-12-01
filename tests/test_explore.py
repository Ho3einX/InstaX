from __future__ import annotations

import pytest

from instax.client.adapter import medias_from_explore_response
from tests.helpers import make_bot


def test_extracts_media_from_nested_sections():
    from instax.testing import FakeInstagrapi

    fake = FakeInstagrapi()
    for i in range(5):
        fake.add_explore_media(f"user{i}", f"post {i}", like_count=i)
    raw = fake.explore_page()
    raw["sectional_items"].append(
        {"layout_content": {"one_by_two_item": {"clips": {"items": [{"media": {"bad": 1}}]}}}}
    )
    items = medias_from_explore_response(raw)
    assert [m.owner_username for m in items] == [f"user{i}" for i in range(5)]
    assert medias_from_explore_response(raw, amount=2)[1].caption == "post 1"


def test_duplicates_and_empty():
    assert medias_from_explore_response({}) == []
    from instax.testing import FakeInstagrapi

    fake = FakeInstagrapi()
    fake.add_explore_media("a")
    raw = fake.explore_page()
    raw["sectional_items"] *= 2
    assert len(medias_from_explore_response(raw)) == 1


async def test_facade_explore_and_comments(tmp_path):
    fake, bot = make_bot(tmp_path)
    m = fake.add_explore_media("nasa", "moon", comment_count=1)
    fake.add_explore_media("natgeo", "reel", media_type=2)
    fake.add_comment(m.id, "amy", "wow")
    await bot.start()
    feed = await bot.instagram.explore(10)
    assert [x.owner_username for x in feed] == ["nasa", "natgeo"]
    reels = await bot.instagram.explore(10, source="reels")
    assert [x.kind for x in reels] == ["reel"]
    comments = await bot.instagram.media_comments(feed[0].id, 5)
    assert [c.text for c in comments] == ["wow"]
    with pytest.raises(ValueError):
        await bot.instagram.explore(source="nope")
    assert fake.called("media_like") == 0 and fake.called("media_comment") == 0
    await bot.stop()
