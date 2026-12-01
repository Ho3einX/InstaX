from __future__ import annotations

import asyncio
import time

import pytest
from instagrapi import exceptions as igx

from instax import exceptions as ex
from instax.client import Credentials, InstagramClient, load_credentials, map_exception
from instax.testing import FakeInstagrapi
from instax.utils.fs import file_mode


def make_client(tmp_path, fake=None, **kw):
    fake = fake or FakeInstagrapi()
    kw.setdefault("min_delay", 0.0)
    return fake, InstagramClient(
        session_file=tmp_path / "session.json",
        credentials=Credentials("fake_account", "pw"),
        client=fake,
        **kw,
    )


@pytest.mark.parametrize(
    "raw,expected",
    [
        (igx.LoginRequired("x"), ex.LoginRequiredError),
        (igx.ChallengeRequired("x"), ex.ChallengeRequiredError),
        (igx.TwoFactorRequired("x"), ex.TwoFactorRequiredError),
        (igx.PleaseWaitFewMinutes("x"), ex.RateLimitedError),
        (igx.FeedbackRequired("x"), ex.ActionBlockedError),
        (igx.BadPassword("x"), ex.BadCredentialsError),
        (igx.MediaNotFound("x"), ex.NotFoundError),
        (igx.ClientConnectionError("x"), ex.NetworkError),
        (igx.PhotoNotUpload("x"), ex.UploadError),
        (igx.ClientError("x"), ex.InstagramError),
    ],
)
def test_exception_mapping(raw, expected):
    mapped = map_exception(raw)
    assert type(mapped) is expected
    assert mapped.original is raw


def test_feedback_required_gets_long_cooldown():
    err = map_exception(igx.FeedbackRequired("blocked"), action_block_cooldown=7200)
    assert isinstance(err, ex.RateLimitedError) and err.retry_after == 7200


async def test_login_saves_secure_session_and_reuses_it(tmp_path):
    fake, client = make_client(tmp_path)
    await client.login()
    assert client.logged_in and client.user_id == "1000"
    assert file_mode(tmp_path / "session.json") == 0o600
    # a new adapter restores the session without credentials
    fake2 = FakeInstagrapi()
    c2 = InstagramClient(session_file=tmp_path / "session.json", client=fake2, min_delay=0)
    await c2.login()
    assert fake2.called("login") == 0 and fake2.called("account_info") == 1
    await client.close()
    await c2.close()


async def test_login_without_session_or_credentials(tmp_path):
    c = InstagramClient(session_file=tmp_path / "none.json", client=FakeInstagrapi(), min_delay=0)
    with pytest.raises(ex.CredentialsError):
        await c.login()


async def test_totp_seed_used(tmp_path):
    fake = FakeInstagrapi()
    c = InstagramClient(session_file=tmp_path / "s.json", client=fake, min_delay=0,
                        credentials=Credentials("u", "p", totp_seed="SEED"))
    await c.login()
    assert fake.calls[-1][2]["verification_code"] is True


async def test_typed_methods(tmp_path):
    fake, client = make_client(tmp_path)
    await client.login()
    fake.add_follower("alice")
    fake.add_media("hello #sun", like_count=5)
    prof = await client.account_info()
    assert prof.username == "fake_account"
    me = await client.user_info(client.user_id)
    assert me.follower_count == 1 and me.media_count == 1
    followers = await client.user_followers(client.user_id, amount=10)
    assert followers[0].username == "alice"
    medias = await client.user_medias(client.user_id, 5)
    assert medias[0].hashtags == ["sun"] and medias[0].kind == "photo"
    item = await client.photo_upload(tmp_path / "x.jpg", "cap")
    assert item.caption == "cap"
    fake.add_incoming_dm("bob", "hi")
    threads = await client.direct_threads()
    assert threads[0].messages[0].text == "hi"
    sent = await client.direct_answer(threads[0].id, "yo")
    assert sent.is_sent_by_viewer


async def test_unknown_method_rejected(tmp_path):
    _, client = make_client(tmp_path)
    with pytest.raises(ex.UnsupportedOperationError):
        await client.call("definitely_not_a_method")


async def test_calls_are_serialized_and_spaced(tmp_path):
    fake = FakeInstagrapi()
    fake.delay = 0.02
    _, client = make_client(tmp_path, fake, min_delay=0.05)
    await client.login()
    fake.calls.clear()
    stamps = []
    orig = fake.account_info

    def stamped():
        stamps.append(time.monotonic())
        return orig()

    fake.account_info = stamped
    await asyncio.gather(*(client.account_info() for _ in range(4)))
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert all(g >= 0.05 for g in gaps), gaps


async def test_rate_limit_cooldown_blocks_requests(tmp_path):
    fake, client = make_client(tmp_path, rate_limit_cooldown=120)
    await client.login()
    fake.fail_next("account_info", igx.PleaseWaitFewMinutes("Please wait a few minutes"))
    with pytest.raises(ex.RateLimitedError) as info:
        await client.account_info()
    assert info.value.retry_after >= 120
    before = fake.called("account_info")
    with pytest.raises(ex.RateLimitedError):
        await client.account_info()
    assert fake.called("account_info") == before, "no request may be sent during cooldown"


async def test_network_errors_retry_only_reads(tmp_path):
    sleeps = []

    async def no_sleep(s):
        sleeps.append(s)

    fake, client = make_client(tmp_path, sleep=no_sleep, max_retries=2)
    await client.login()
    fake.fail_next("account_info", igx.ClientConnectionError("boom"), times=2)
    assert (await client.account_info()).username == "fake_account"
    assert len(sleeps) >= 2
    fake.fail_next("direct_answer", igx.ClientConnectionError("boom"))
    with pytest.raises(ex.NetworkError):
        await client.direct_answer("1", "x")
    assert fake.called("direct_answer") == 1


async def test_relogin_on_login_required(tmp_path):
    fake, client = make_client(tmp_path)
    await client.login()
    fake.fail_next("user_medias", igx.LoginRequired("expired"))
    await client.user_medias(client.user_id)
    assert fake.called("login") == 2


async def test_timeout_keeps_account_serialized(tmp_path):
    fake = FakeInstagrapi()
    _, client = make_client(tmp_path, fake, request_timeout=0.05)
    await client.login()
    fake.delay = 0.12
    with pytest.raises(ex.RequestTimeoutError):
        await client.account_info()
    fake.delay = 0
    # next call waits for the stuck thread and then succeeds
    assert (await client.account_info()).username == "fake_account"


async def test_dry_run_sends_nothing(tmp_path):
    fake, client = make_client(tmp_path, dry_run=True)
    await client.login()
    item = await client.photo_upload("a.jpg", "cap")
    assert item.pk.startswith("dry")
    await client.direct_send("hi", thread_ids=["1"])
    assert fake.called("photo_upload") == 0 and fake.called("direct_send") == 0
    assert client.audit.tail()[-1]["action"] == "dry_run"


def test_credentials_from_env(monkeypatch):
    monkeypatch.setenv("BRAND_USERNAME", "brand")
    monkeypatch.setenv("BRAND_PASSWORD", "secret")
    creds = load_credentials("BRAND_", use_keyring=False)
    assert creds.username == "brand"
    assert "secret" not in repr(creds)
    monkeypatch.delenv("BRAND_PASSWORD")
    with pytest.raises(ex.CredentialsError):
        load_credentials("BRAND_", use_keyring=False)
    assert load_credentials("BRAND_", use_keyring=False, required=False) is None


@pytest.mark.live
async def test_live_login(tmp_path):
    """Real Instagram login. Only runs with INSTAX_LIVE_TESTS=1 and INSTAX_USERNAME/PASSWORD set."""
    client = InstagramClient(session_file=tmp_path / "live.json", credentials=load_credentials())
    await client.login()
    assert (await client.account_info()).username
    await client.close()
