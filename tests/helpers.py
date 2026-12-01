"""Shared test helpers: media file builders and a ready-to-use facade on the fake client."""

from __future__ import annotations

import struct
from pathlib import Path

from instax.client import Credentials, InstagramClient
from instax.instagram import Instagram
from instax.storage import SQLiteDatabase
from instax.testing import FakeInstagrapi


def make_jpeg(path: Path, size=(1080, 1350)) -> Path:
    from PIL import Image

    Image.new("RGB", size, (200, 100, 50)).save(path, "JPEG")
    return path


def _box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), btype) + payload


def make_mp4(path: Path, duration: float = 10.0, width: int = 1080, height: int = 1920) -> Path:
    timescale = 1000
    mvhd = _box(
        b"mvhd", b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, timescale, int(duration * timescale)) + b"\x00" * 80
    )
    tkhd_body = (
        b"\x00\x00\x00\x07"
        + struct.pack(">IIIII", 0, 0, 1, 0, int(duration * timescale))
        + b"\x00" * 8
        + b"\x00" * 8
        + b"\x00" * 36
        + struct.pack(">II", width << 16, height << 16)
    )
    tkhd = _box(b"tkhd", tkhd_body)
    hdlr = _box(b"hdlr", b"\x00" * 8 + b"vide" + b"\x00" * 12 + b"VideoHandler\x00")
    mdia = _box(b"mdia", hdlr)
    trak = _box(b"trak", tkhd + mdia)
    moov = _box(b"moov", mvhd + trak)
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41")
    mdat = _box(b"mdat", b"\x00" * 64)
    path.write_bytes(ftyp + mdat + moov)
    return path


async def make_instagram(tmp_path: Path, fake: FakeInstagrapi | None = None, **client_kw):
    fake = fake or FakeInstagrapi()
    client_kw.setdefault("min_delay", 0.0)
    client = InstagramClient(
        session_file=tmp_path / "s.json", credentials=Credentials("fake_account", "pw"), client=fake, **client_kw
    )
    db = SQLiteDatabase(tmp_path / "t.db")
    await db.open()
    ig = Instagram(client, db)
    await ig.login()
    return fake, ig, db


def bot_config(tmp_path: Path, **overrides) -> dict:
    cfg = {
        "bot": {"name": "testbot", "data_dir": str(tmp_path / "data"), "owners": ["owner"]},
        "instagram": {
            "session_file": str(tmp_path / "data/session.json"),
            "min_request_delay": 0,
            "dm_polling": {"enabled": False},
        },
        "scheduler": {"storage": {"path": str(tmp_path / "data/jobs.db")}, "poll_interval": 0.05},
        "plugins": {"directory": str(tmp_path / "plugins"), "state_file": str(tmp_path / "data/plugins.json")},
        "logging": {"file": None, "audit_file": str(tmp_path / "logs/audit.jsonl"), "level": "WARNING"},
    }
    for section, values in overrides.items():
        cfg.setdefault(section, {}).update(values)
    return cfg


def make_bot(tmp_path: Path, fake: FakeInstagrapi | None = None, **overrides):
    import os

    from instax import Bot

    os.environ.setdefault("INSTAX_USERNAME", "fake_account")
    os.environ.setdefault("INSTAX_PASSWORD", "pw")
    fake = fake or FakeInstagrapi()
    return fake, Bot(bot_config(tmp_path, **overrides), instagrapi_client=fake)
