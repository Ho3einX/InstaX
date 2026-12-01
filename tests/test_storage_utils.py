from __future__ import annotations

import asyncio

import pytest

from instax.logging import AuditLog
from instax.storage import KeyValueStore, RecordStore, SQLiteDatabase
from instax.utils import extract_hashtags, extract_mentions
from instax.utils.fs import file_mode, secure_write_json
from instax.utils.retry import RetryPolicy, retry_async


async def test_kv_and_records(tmp_path):
    async with SQLiteDatabase(tmp_path / "t.db") as db:
        kv = KeyValueStore(db, "ns")
        await kv.set("a", {"x": 1})
        assert await kv.get("a") == {"x": 1}
        assert await kv.get("missing", 5) == 5
        assert await kv.keys() == ["a"]
        other = KeyValueStore(db, "other")
        assert await other.get("a") is None
        assert await kv.delete("a")
        rs = RecordStore(db)
        await rs.add("hist", {"n": 1}, created_at=1)
        await rs.add("hist", {"n": 2}, created_at=2)
        items = await rs.list("hist")
        assert [i["n"] for i in items] == [2, 1]
        assert await rs.count("hist") == 2
    assert file_mode(tmp_path / "t.db") == 0o600


async def test_transaction_rollback():
    async with SQLiteDatabase() as db:
        await db.execute("CREATE TABLE t (x INTEGER)")

        def boom(c):
            c.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("fail")

        with pytest.raises(RuntimeError):
            await db.transaction(boom)
        assert await db.fetchall("SELECT * FROM t") == []


def test_secure_write(tmp_path):
    p = secure_write_json(tmp_path / "s" / "x.json", {"a": 1})
    assert file_mode(p) == 0o600


def test_audit_log(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    log.record("publish", actor="bot", target="photo", path="a.jpg")
    assert log.tail()[0]["action"] == "publish"
    assert file_mode(tmp_path / "audit.jsonl") == 0o600


def test_text_helpers():
    assert extract_hashtags("Hi #Sun #sea_side!") == ["sun", "sea_side"]
    assert extract_mentions("thanks @john.doe and @x") == ["john.doe", "x"]


async def test_retry_respects_retry_after():
    calls = []
    sleeps = []

    class Slow(Exception):
        retry_after = 50.0

    async def func():
        calls.append(1)
        if len(calls) < 3:
            raise Slow()
        return "ok"

    async def fake_sleep(s):
        sleeps.append(s)

    result = await retry_async(func, RetryPolicy(max_attempts=3, base_delay=1, jitter=0), sleep=fake_sleep)
    assert result == "ok"
    assert sleeps == [50.0, 50.0]


async def test_retry_gives_up():
    async def func():
        raise ValueError("x")

    with pytest.raises(ValueError):
        await retry_async(func, RetryPolicy(max_attempts=2, base_delay=0), sleep=lambda s: asyncio.sleep(0))
