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
    mvhd = _box(b"mvhd", b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, timescale, int(duration * timescale))
                + b"\x00" * 80)
    tkhd_body = (b"\x00\x00\x00\x07" + struct.pack(">IIIII", 0, 0, 1, 0, int(duration * timescale))
                 + b"\x00" * 8 + b"\x00" * 8 + b"\x00" * 36 + struct.pack(">II", width << 16, height << 16))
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
    client = InstagramClient(session_file=tmp_path / "s.json", credentials=Credentials("fake_account", "pw"),
                             client=fake, **client_kw)
    db = SQLiteDatabase(tmp_path / "t.db")
    await db.open()
    ig = Instagram(client, db)
    await ig.login()
    return fake, ig, db
