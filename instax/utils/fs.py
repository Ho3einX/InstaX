"""Filesystem helpers with safe permissions."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

SECURE_FILE_MODE = 0o600
SECURE_DIR_MODE = 0o700


def ensure_dir(path: str | os.PathLike[str], mode: int = 0o755) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True, mode=mode)
    return p


def secure_write_text(path: str | os.PathLike[str], text: str) -> Path:
    """Atomically write ``text`` to ``path`` with mode 0600."""
    p = Path(path)
    ensure_dir(p.parent, SECURE_DIR_MODE)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", dir=str(p.parent))
    try:
        os.chmod(tmp, SECURE_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    os.chmod(p, SECURE_FILE_MODE)
    return p


def secure_write_json(path: str | os.PathLike[str], data: Any) -> Path:
    return secure_write_text(path, json.dumps(data, indent=2, ensure_ascii=False, default=str))


def read_json(path: str | os.PathLike[str], default: Any = None) -> Any:
    p = Path(path)
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


@contextlib.contextmanager
def secure_append_open(path: str | os.PathLike[str]) -> Iterator[IO[str]]:
    """Open ``path`` for appending, creating it with mode 0600."""
    p = Path(path)
    ensure_dir(p.parent)
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, SECURE_FILE_MODE)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        yield fh


def file_mode(path: str | os.PathLike[str]) -> int:
    return os.stat(path).st_mode & 0o777


def harden_file(path: str | os.PathLike[str]) -> None:
    """Restrict an existing file to the owner (no-op on platforms without chmod semantics)."""
    with contextlib.suppress(OSError):
        os.chmod(path, SECURE_FILE_MODE)
