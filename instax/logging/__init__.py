"""Structured logging and the audit log."""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from instax.utils.fs import ensure_dir, secure_append_open

_RESERVED = set(vars(logging.LogRecord("", 0, "", 0, "", (), None)).keys()) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    """One JSON object per line, including any ``extra=`` fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        extras = {k: v for k, v in record.__dict__.items() if k not in _RESERVED and not k.startswith("_")}
        if extras:
            base += " " + " ".join(f"{k}={v}" for k, v in extras.items())
        return base


def setup_logging(
    level: str = "INFO",
    fmt: str = "text",
    file: str | os.PathLike[str] | None = None,
    *,
    stream: Any = None,
) -> logging.Logger:
    """Configure the ``instax`` logger tree. Safe to call more than once."""
    root = logging.getLogger("instax")
    root.setLevel(level)
    for handler in list(root.handlers):
        if getattr(handler, "_instax", False):
            root.removeHandler(handler)
            handler.close()
    formatter: logging.Formatter = JsonFormatter() if fmt == "json" else TextFormatter()
    console = logging.StreamHandler(stream or sys.stderr)
    console.setFormatter(formatter)
    console._instax = True  # type: ignore[attr-defined]
    root.addHandler(console)
    if file:
        path = Path(file)
        ensure_dir(path.parent)
        fh = logging.handlers.RotatingFileHandler(path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())
        fh._instax = True  # type: ignore[attr-defined]
        root.addHandler(fh)
    root.propagate = False
    return root


def get_logger(name: str) -> logging.Logger:
    """Return a logger under the ``instax`` namespace."""
    if not name.startswith("instax"):
        name = f"instax.{name}"
    return logging.getLogger(name)


class AuditLog:
    """Append-only JSON-lines audit trail for security relevant actions.

    Every publish, outgoing message, approval, plugin permission grant and login
    is recorded. The file is created with 0600 permissions.
    """

    def __init__(self, path: str | os.PathLike[str] | None) -> None:
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._memory: list[dict[str, Any]] = []

    def record(self, action: str, *, actor: str = "system", target: str | None = None, **details: Any) -> None:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "actor": actor,
            "action": action,
            "target": target,
            "details": details,
        }
        line = json.dumps(entry, default=str, ensure_ascii=False)
        with self._lock:
            if self.path is None:
                self._memory.append(entry)
                return
            with secure_append_open(self.path) as fh:
                fh.write(line + "\n")

    def tail(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if self.path is None:
                return list(self._memory[-limit:])
            if not self.path.exists():
                return []
            lines = self.path.read_text(encoding="utf-8").splitlines()[-limit:]
        out: list[dict[str, Any]] = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out


__all__ = ["AuditLog", "JsonFormatter", "TextFormatter", "get_logger", "setup_logging"]
