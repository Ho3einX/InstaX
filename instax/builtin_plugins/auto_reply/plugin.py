"""auto_reply: rule-based replies to incoming DMs.

Default mode is ``approval``: every reply is queued for review. ``auto`` mode
answers immediately, but only inside a conversation the other person started,
with a per-thread cooldown and a daily cap. It never starts conversations.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

from instax.algorithms.analysis import ContentClassifier, KeywordFilter
from instax.commands import Context, owner_only
from instax.messaging import IncomingMessage
from instax.plugins import Plugin, command, listen


class Rule(BaseModel):
    name: str
    keywords: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    match: Literal["any", "all"] = "any"
    category: str | None = Field(None, description="Classifier label that must match (e.g. price_inquiry)")
    reply: str
    approval: bool | None = Field(None, description="Override the plugin mode for this rule")
    priority: int = 0


class AutoReplyConfig(BaseModel):
    mode: Literal["approval", "auto"] = "approval"
    rules: list[Rule] = Field(default_factory=list)
    fallback_reply: str | None = None
    include_groups: bool = False
    thread_cooldown_seconds: float = Field(3600.0, ge=60.0)
    daily_cap: int = Field(50, ge=1, le=500)
    ignore_commands: bool = True


class AutoReplyPlugin(Plugin):
    name = "auto_reply"
    version = "1.0.0"
    description = "Rule and keyword based DM replies with classification, templates and approval mode"
    Config = AutoReplyConfig

    async def on_load(self) -> None:
        self.classifier = ContentClassifier()
        self.rules = sorted(self.config.rules, key=lambda r: -r.priority)
        self.filters = {r.name: KeywordFilter(r.keywords, r.exclude, require_all=r.match == "all") for r in self.rules}

    async def on_config_change(self, old: Any, new: Any) -> None:
        await self.on_load()

    def match(self, text: str) -> tuple[Rule | None, str]:
        cls = self.classifier.classify(text)
        for rule in self.rules:
            if rule.category and rule.category != cls.label:
                continue
            if (rule.keywords or rule.exclude) and not self.filters[rule.name].matches(text):
                continue
            if not rule.keywords and not rule.category:
                continue
            return rule, cls.label
        return None, cls.label

    async def _allowed(self, thread_id: str) -> bool:
        now = time.time()
        last = await self.storage.get(f"thread:{thread_id}", 0.0)
        if now - last < self.config.thread_cooldown_seconds:
            return False
        day = datetime.now(timezone.utc).date().isoformat()
        count = await self.storage.get(f"day:{day}", 0)
        if count >= self.config.daily_cap:
            self.log.warning("auto_reply daily cap (%d) reached", self.config.daily_cap)
            return False
        await self.storage.set(f"day:{day}", count + 1)
        await self.storage.set(f"thread:{thread_id}", now)
        return True

    @listen("message")
    async def on_message(self, msg: IncomingMessage) -> dict[str, Any] | None:
        text = msg.text.strip()
        prefix = self.context.app_config.get("bot", {}).get("prefix", "!")
        if not text or (self.config.ignore_commands and text.startswith(prefix)):
            return None
        if msg.thread.is_group and not self.config.include_groups:
            return None
        rule, label = self.match(text)
        reply_tpl = rule.reply if rule else self.config.fallback_reply
        if not reply_tpl:
            return None
        if not await self._allowed(msg.thread_id):
            return None
        reply = reply_tpl.format_map({"username": msg.username or "", "text": text, "label": label})
        needs_approval = rule.approval if rule and rule.approval is not None else self.config.mode == "approval"
        record = {
            "thread_id": msg.thread_id,
            "username": msg.username,
            "rule": rule.name if rule else "fallback",
            "label": label,
            "text": text,
            "reply": reply,
            "approval": needs_approval,
        }
        if needs_approval:
            item = await self.instagram.request_dm_reply(
                msg.thread_id,
                reply,
                source=f"plugin:{self.name}",
                reason=f"rule {record['rule']}",
                dedupe_key=f"dm:{msg.message.id}",
                context={"username": msg.username, "incoming": text},
            )
            record["review_id"] = item.id
        else:
            await self.instagram.send_message(msg.thread_id, reply)
        await self.records.add("replies", record)
        return record

    @command("autoreply", description="Show auto-reply mode, rules and today's count", filters=[owner_only])
    async def status_cmd(self, ctx: Context, test: str = "") -> None:
        if test:
            rule, label = self.match(test)
            await ctx.reply(f"label={label}, rule={rule.name if rule else '-'}")
            return
        day = datetime.now(timezone.utc).date().isoformat()
        count = await self.storage.get(f"day:{day}", 0)
        await ctx.reply(
            f"mode={self.config.mode}, rules={[r.name for r in self.rules]}, today={count}/{self.config.daily_cap}"
        )
