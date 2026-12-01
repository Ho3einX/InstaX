"""notifications: Telegram / webhook / desktop alerts for publishing, errors and reviews.

Tokens and webhook URLs are read from environment variables named in the config
(``token_env``, ``url_env``); the config itself never contains them.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from instax.notifications import DesktopNotifier, Notifier, TelegramNotifier, WebhookNotifier
from instax.plugins import Plugin, listen


class TelegramCfg(BaseModel):
    enabled: bool = False
    chat_id: str = ""
    token_env: str = "INSTAX_TELEGRAM_TOKEN"  # noqa: S105 - env var name, not a secret
    min_level: str = "info"


class WebhookCfg(BaseModel):
    enabled: bool = False
    url_env: str = "INSTAX_WEBHOOK_URL"
    headers_env: str | None = None
    min_level: str = "info"


class DesktopCfg(BaseModel):
    enabled: bool = False
    min_level: str = "warning"


class NotificationsConfig(BaseModel):
    telegram: TelegramCfg = Field(default_factory=TelegramCfg)
    webhook: WebhookCfg = Field(default_factory=WebhookCfg)
    desktop: DesktopCfg = Field(default_factory=DesktopCfg)
    on_publish: bool = True
    on_publish_failure: bool = True
    on_errors: bool = True
    on_review: bool = True
    on_job_failure: bool = True
    on_rate_limit: bool = True


class NotificationsPlugin(Plugin):
    name = "notifications"
    version = "1.0.0"
    description = "Telegram, webhook and desktop alerts"
    Config = NotificationsConfig

    async def on_load(self) -> None:
        self.channels: list[Notifier] = []
        cfg = self.config
        if cfg.telegram.enabled:
            if not cfg.telegram.chat_id:
                raise ValueError("notifications.telegram.chat_id is required")
            self.channels.append(
                TelegramNotifier(
                    cfg.telegram.chat_id, token_env=cfg.telegram.token_env, min_level=cfg.telegram.min_level
                )
            )
        if cfg.webhook.enabled:
            self.channels.append(
                WebhookNotifier(
                    url_env=cfg.webhook.url_env, headers_env=cfg.webhook.headers_env, min_level=cfg.webhook.min_level
                )
            )
        if cfg.desktop.enabled:
            self.channels.append(DesktopNotifier(min_level=cfg.desktop.min_level))
        for ch in self.channels:
            self.add_notifier(ch)

    async def on_unload(self) -> None:
        for ch in self.channels:
            self.remove_notifier(ch.name)

    async def on_config_change(self, old: Any, new: Any) -> None:
        await self.on_unload()
        await self.on_load()

    @listen("publish.progress")
    async def on_publish(self, data: dict[str, Any]) -> None:
        stage = data.get("stage")
        if stage == "published" and self.config.on_publish:
            await self.notify("Published", f"{data.get('kind')} published (media {data.get('media_pk')})")
        elif stage == "failed" and self.config.on_publish_failure:
            await self.notify("Publishing failed", f"{data.get('kind')}: {data.get('error')}", level="error")

    @listen("job.failed")
    async def on_job_failed(self, data: dict[str, Any]) -> None:
        if self.config.on_job_failure:
            await self.notify(
                "Scheduled job failed",
                f"{data.get('name')} (attempt {data.get('attempt')}): {data.get('error')}",
                level="error",
            )

    @listen("plugin.error")
    async def on_plugin_error(self, data: dict[str, Any]) -> None:
        if self.config.on_errors and data.get("plugin") != self.name:
            await self.notify(
                "Plugin error", f"{data.get('plugin')} in {data.get('where')}: {data.get('error')}", level="error"
            )

    @listen("command_error")
    async def on_command_error(self, data: dict[str, Any]) -> None:
        if self.config.on_errors:
            await self.notify("Command error", f"{data.get('name')}: {data.get('error')}", level="warning")

    @listen("client.rate_limited")
    async def on_rate_limited(self, data: dict[str, Any]) -> None:
        if self.config.on_rate_limit:
            await self.notify(
                "Instagram rate limit",
                f"Account {data.get('profile')} paused for {int(data.get('retry_after', 0))}s",
                level="warning",
            )

    @listen("review.submitted")
    async def on_review(self, data: dict[str, Any]) -> None:
        if self.config.on_review:
            item = data.get("item", {})
            text = item.get("payload", {}).get("text", "")
            await self.notify(
                "Approval needed",
                f"{item.get('kind')} {item.get('id')}: {text[:200]}\n"
                f"Reply 'approve {item.get('id')}' or 'reject {item.get('id')}'.",
            )
