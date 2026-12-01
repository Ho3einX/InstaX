"""Notification channels: Telegram Bot API, generic webhooks and desktop notifications.

Secrets (bot tokens, webhook URLs that embed keys) are read from environment
variables whose *names* are configured, never from the config file itself.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Protocol, runtime_checkable

import httpx

from instax.exceptions import NotificationError
from instax.logging import get_logger

LEVELS = ("debug", "info", "warning", "error", "critical")
_LEVEL_TAGS = {"debug": "DEBUG", "info": "INFO", "warning": "WARNING", "error": "ERROR", "critical": "CRITICAL"}


@runtime_checkable
class Notifier(Protocol):
    name: str

    async def send(self, title: str, message: str, *, level: str = "info", **extra: Any) -> None: ...


def _env(name: str | None, what: str) -> str:
    if not name:
        raise NotificationError(f"{what}: no environment variable configured")
    value = os.environ.get(name, "").strip()
    if not value:
        raise NotificationError(f"{what}: environment variable {name} is not set")
    return value


class TelegramNotifier:
    """Sends messages through the Telegram Bot API ``sendMessage`` method."""

    name = "telegram"
    API = "https://api.telegram.org"

    def __init__(
        self,
        chat_id: str | int,
        *,
        token_env: str = "INSTAX_TELEGRAM_TOKEN",  # noqa: S107
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
        min_level: str = "info",
    ) -> None:
        self.chat_id = str(chat_id)
        self.token_env = token_env
        self.transport = transport
        self.timeout = timeout
        self.min_level = min_level

    async def send(self, title: str, message: str, *, level: str = "info", **extra: Any) -> None:
        if LEVELS.index(level) < LEVELS.index(self.min_level):
            return
        token = _env(self.token_env, "Telegram")
        text = f"[{_LEVEL_TAGS.get(level, level.upper())}] {title}\n{message}"[:4096]
        async with httpx.AsyncClient(transport=self.transport, timeout=self.timeout) as client:
            resp = await client.post(
                f"{self.API}/bot{token}/sendMessage",
                json={"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True},
            )
        if resp.status_code != 200 or not resp.json().get("ok", False):
            # never include the token in errors
            raise NotificationError(f"Telegram API error {resp.status_code}: {resp.text[:200]}")


class WebhookNotifier:
    """POSTs a JSON payload to a URL read from an environment variable (or a literal URL)."""

    name = "webhook"

    def __init__(
        self,
        *,
        url_env: str | None = "INSTAX_WEBHOOK_URL",
        url: str | None = None,
        headers_env: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
        min_level: str = "info",
    ) -> None:
        self.url_env = url_env
        self.url = url
        self.headers_env = headers_env
        self.transport = transport
        self.timeout = timeout
        self.min_level = min_level

    async def send(self, title: str, message: str, *, level: str = "info", **extra: Any) -> None:
        if LEVELS.index(level) < LEVELS.index(self.min_level):
            return
        url = self.url or _env(self.url_env, "Webhook")
        headers: dict[str, str] = {}
        if self.headers_env and os.environ.get(self.headers_env):
            name, _, value = os.environ[self.headers_env].partition(":")
            headers[name.strip()] = value.strip()
        payload = {"title": title, "message": message, "level": level, **extra}
        async with httpx.AsyncClient(transport=self.transport, timeout=self.timeout) as client:
            resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code >= 300:
            raise NotificationError(f"webhook returned HTTP {resp.status_code}")


class DesktopNotifier:
    """Local desktop notification via plyer (``pip install 'instax[desktop]'``)."""

    name = "desktop"

    def __init__(self, app_name: str = "InstaX", min_level: str = "warning") -> None:
        self.app_name = app_name
        self.min_level = min_level

    async def send(self, title: str, message: str, *, level: str = "info", **extra: Any) -> None:
        if LEVELS.index(level) < LEVELS.index(self.min_level):
            return
        try:
            from plyer import notification  # type: ignore[import-not-found,unused-ignore]
        except ImportError as exc:
            raise NotificationError("desktop notifications need: pip install 'instax[desktop]'") from exc
        await asyncio.to_thread(notification.notify, title=title, message=message[:256], app_name=self.app_name)


class LogNotifier:
    """Writes notifications to the InstaX log. Always available."""

    name = "log"

    def __init__(self) -> None:
        self.log = get_logger("notifications")
        self.sent: list[dict[str, Any]] = []

    async def send(self, title: str, message: str, *, level: str = "info", **extra: Any) -> None:
        self.sent.append({"title": title, "message": message, "level": level, **extra})
        self.log.log(getattr(__import__("logging"), level.upper(), 20), "%s: %s", title, message)


class NotificationHub:
    """Fans a notification out to every channel; one failing channel never blocks the others."""

    def __init__(self, notifiers: list[Notifier] | None = None) -> None:
        self.notifiers: list[Notifier] = list(notifiers or [])
        self.log = get_logger("notifications")

    def add(self, notifier: Notifier) -> Notifier:
        self.notifiers.append(notifier)
        return notifier

    def remove(self, name: str) -> None:
        self.notifiers = [n for n in self.notifiers if n.name != name]

    async def send(self, title: str, message: str, *, level: str = "info", **extra: Any) -> dict[str, Any]:
        if level not in LEVELS:
            raise NotificationError(f"unknown level {level!r}")
        results: dict[str, Any] = {}

        async def one(n: Notifier) -> None:
            try:
                await n.send(title, message, level=level, **extra)
                results[n.name] = "ok"
            except Exception as exc:
                results[n.name] = f"error: {exc}"
                self.log.warning("notification channel %s failed: %s", n.name, exc)

        await asyncio.gather(*(one(n) for n in self.notifiers))
        return results


def build_notifiers(config: dict[str, Any]) -> list[Notifier]:
    """Create notifiers from a plugin config mapping (see docs/CONFIGURATION.md)."""
    out: list[Notifier] = []
    tg = config.get("telegram") or {}
    if tg.get("enabled"):
        out.append(
            TelegramNotifier(
                tg["chat_id"],
                token_env=tg.get("token_env", "INSTAX_TELEGRAM_TOKEN"),
                min_level=tg.get("min_level", "info"),
            )
        )
    wh = config.get("webhook") or {}
    if wh.get("enabled"):
        out.append(
            WebhookNotifier(
                url_env=wh.get("url_env", "INSTAX_WEBHOOK_URL"),
                headers_env=wh.get("headers_env"),
                min_level=wh.get("min_level", "info"),
            )
        )
    dk = config.get("desktop") or {}
    if dk.get("enabled"):
        out.append(DesktopNotifier(min_level=dk.get("min_level", "warning")))
    return out


__all__ = [
    "DesktopNotifier",
    "LogNotifier",
    "NotificationHub",
    "Notifier",
    "TelegramNotifier",
    "WebhookNotifier",
    "build_notifiers",
]
