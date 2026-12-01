"""The client never blocks the event loop and never sends parallel requests for one account."""

from __future__ import annotations

import asyncio
import threading

from instax.testing import FakeInstagrapi
from tests.test_client import make_client


async def test_slow_calls_do_not_block_the_loop_and_never_overlap(tmp_path):
    fake = FakeInstagrapi()
    _, client = make_client(tmp_path, fake, min_delay=0.0)
    await client.login()

    active = 0
    max_active = 0
    lock = threading.Lock()
    orig = fake.account_info

    def slow_account_info():
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        threading.Event().wait(0.05)  # a blocking call, like a real HTTP request
        with lock:
            active -= 1
        return orig()

    fake.account_info = slow_account_info
    ticks = 0
    stop = asyncio.Event()

    async def heartbeat():
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.005)

    hb = asyncio.create_task(heartbeat())
    results = await asyncio.gather(*(client.account_info() for _ in range(5)))
    stop.set()
    await hb
    assert len(results) == 5
    assert max_active == 1  # serialized per account
    assert ticks >= 20  # the loop kept running during ~250ms of blocking work
    await client.close()


async def test_two_accounts_have_independent_clients(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    fa, a = make_client(tmp_path / "a", FakeInstagrapi(username="a"))
    fb, b = make_client(tmp_path / "b", FakeInstagrapi(username="b"))
    await asyncio.gather(a.login(), b.login())
    ia, ib = await asyncio.gather(a.account_info(), b.account_info())
    assert (ia.username, ib.username) == ("a", "b")
    assert a.raw is fa and b.raw is fb and a.raw is not b.raw
    await asyncio.gather(a.close(), b.close())
