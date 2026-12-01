from __future__ import annotations

import pytest
from instagrapi import exceptions as igx

from instax import exceptions as ex
from instax.media import (
    CaptionTemplate,
    HashtagCollection,
    build_caption,
    caption_problems,
    image_size,
    mp4_metadata,
    validate_carousel,
    validate_photo,
    validate_reel,
    validate_video,
)
from tests.helpers import make_instagram, make_jpeg, make_mp4


def test_photo_validation(tmp_path):
    good = make_jpeg(tmp_path / "a.jpg")
    assert validate_photo(good).ok
    assert image_size(good) == (1080, 1350)
    wide = make_jpeg(tmp_path / "w.jpg", (2000, 500))
    rep = validate_photo(wide)
    assert not rep.ok and any("aspect" in p for p in rep.problems)
    assert any("downscaled" in w for w in rep.warnings)
    assert not validate_photo(tmp_path / "missing.jpg").ok
    (tmp_path / "x.gif").write_bytes(b"GIF89a")
    assert any("unsupported" in p for p in validate_photo(tmp_path / "x.gif").problems)


def test_header_reader_without_pillow(tmp_path, monkeypatch):
    from instax.media import validation

    p = make_jpeg(tmp_path / "a.jpg", (640, 800))
    monkeypatch.setattr(validation, "_image_size_pillow", lambda p: None)
    assert validation.image_size(p) == (640, 800)


def test_mp4_parser_and_video_rules(tmp_path):
    reel = make_mp4(tmp_path / "r.mp4", duration=12.5)
    meta = mp4_metadata(reel)
    assert meta == {"duration": 12.5, "width": 1080, "height": 1920}
    assert validate_reel(reel).ok
    # 9:16 is not a valid feed video aspect ratio
    assert not validate_video(reel).ok
    long = make_mp4(tmp_path / "l.mp4", duration=2000)
    assert any("duration" in p for p in validate_reel(long).problems)
    short = make_mp4(tmp_path / "s.mp4", duration=1, width=1080, height=1080)
    assert any("duration" in p for p in validate_video(short).problems)


def test_carousel_count(tmp_path):
    a = make_jpeg(tmp_path / "a.jpg")
    reports = validate_carousel([a])
    assert any("carousel needs" in p for r in reports for p in r.problems)


def test_captions_and_hashtags():
    col = HashtagCollection("travel", ["#Travel", "beach", "travel", "sea side"])
    assert col.tags == ["travel", "beach", "seaside"]
    assert len(col.pick(2, shuffle=True, seed=1)) == 2
    cap = build_caption("Sunset #travel", col.tags)
    assert cap.count("#travel") == 1 and "#beach" in cap
    tpl = CaptionTemplate("Hello {city} on {weekday} {unknown}")
    out = tpl.render(city="Tehran")
    assert "Tehran" in out and "{unknown}" in out
    many = " ".join(f"#t{i}" for i in range(31))
    assert caption_problems(many)
    with pytest.raises(ex.CaptionError):
        build_caption("x" * 2300)


async def test_publish_and_history(tmp_path):
    fake, ig, db = await make_instagram(tmp_path)
    events = []
    ig.publisher.emit = lambda name, data: events.append(data["stage"])
    photo = make_jpeg(tmp_path / "p.jpg")
    res = await ig.publish_photo(photo, "Hello", hashtags=["sun"], location="Tehran")
    assert res.media.caption == "Hello\n\n#sun"
    assert fake.called("location_search_name") == 1
    assert events == ["validating", "uploading", "published"]
    # same file + caption again is a duplicate and is not uploaded twice
    again = await ig.publish_photo(photo, "Hello", hashtags=["sun"])
    assert again.duplicate and fake.called("photo_upload") == 1
    hist = await ig.publish_history()
    assert hist[0]["status"] == "published"
    reel = make_mp4(tmp_path / "r.mp4")
    r = await ig.publish_reel(reel, "reel", thumbnail=photo)
    assert r.media.kind == "reel"
    c = await ig.publish_carousel([photo, make_jpeg(tmp_path / "q.jpg")], "album")
    assert c.media.kind == "carousel"
    await db.close()


async def test_publish_validation_failure_not_uploaded(tmp_path):
    fake, ig, db = await make_instagram(tmp_path)
    bad = make_jpeg(tmp_path / "bad.jpg", (2000, 400))
    with pytest.raises(ex.MediaValidationError):
        await ig.publish_photo(bad, "x")
    assert fake.called("photo_upload") == 0
    await db.close()


async def test_publish_recovers_when_post_exists(tmp_path):
    fake, ig, db = await make_instagram(tmp_path)
    photo = make_jpeg(tmp_path / "p.jpg")
    orig = fake.photo_upload

    def flaky(*a, **k):
        orig(*a, **k)  # the post is created...
        raise igx.ClientConnectionError("connection reset")  # ...but the response is lost

    fake.photo_upload = flaky
    res = await ig.publish_photo(photo, "recover me")
    assert res.recovered and res.attempts == 1
    assert len([m for m in fake.medias if m.caption_text == "recover me"]) == 1
    await db.close()


async def test_publish_retries_then_fails(tmp_path):
    fake, ig, db = await make_instagram(tmp_path)
    sleeps = []

    async def no_sleep(s):
        sleeps.append(s)

    ig.publisher._sleep = no_sleep
    fake.fail_next("photo_upload", igx.PhotoNotUpload("nope"), times=5)
    with pytest.raises(ex.UploadError):
        await ig.publish_photo(make_jpeg(tmp_path / "p.jpg"), "x")
    assert fake.called("photo_upload") == 3 and len(sleeps) == 2
    hist = await ig.publish_history()
    assert hist[0]["status"] == "failed" and hist[0]["attempts"] == 3
    await db.close()


async def test_publish_rate_limit_not_retried_inline(tmp_path):
    fake, ig, db = await make_instagram(tmp_path)
    fake.fail_next("photo_upload", igx.PleaseWaitFewMinutes("wait"))
    with pytest.raises(ex.RateLimitedError):
        await ig.publish_photo(make_jpeg(tmp_path / "p.jpg"), "x")
    assert fake.called("photo_upload") == 1
    await db.close()


async def test_drafts(tmp_path):
    fake, ig, db = await make_instagram(tmp_path)
    photo = make_jpeg(tmp_path / "p.jpg")
    d = await ig.drafts.create("photo", str(photo), "draft caption", hashtags=["a"], category="food")
    assert (await ig.drafts.categories()) == {"food": 1}
    res = await ig.publish_draft(d.id)
    assert (await ig.drafts.get(d.id)).status == "published"
    assert res.media_pk
    with pytest.raises(ex.InstaXError):
        await ig.publish_draft(d.id)
    await db.close()
