"""smart_comments: watch comments on YOUR posts, categorize them and suggest replies for approval.

Replies are never posted automatically: each suggestion becomes a review item
that you approve with ``approve <id>`` (DM/CLI) or ``instax review approve``.
The suggestion logic is pluggable: implement :class:`ReplySuggester` and call
``plugin.set_suggester(...)``.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from instax.algorithms.analysis import Classification, ContentClassifier
from instax.commands import Context
from instax.models import CommentItem
from instax.plugins import Plugin, background, command, task


@runtime_checkable
class ReplySuggester(Protocol):
    async def suggest(self, comment: CommentItem, classification: Classification) -> str | None: ...


class TemplateSuggester:
    """Picks a reply template by category; ``{username}`` and ``{text}`` are filled in."""

    def __init__(self, templates: dict[str, str]) -> None:
        self.templates = templates

    async def suggest(self, comment: CommentItem, classification: Classification) -> str | None:
        key = (
            classification.label
            if classification.label in self.templates
            else ("question" if classification.is_question and "question" in self.templates else None)
        )
        if key is None:
            return None
        return self.templates[key].format_map(
            {"username": comment.user.username or "", "text": comment.text, "label": classification.label}
        )


class SmartCommentsConfig(BaseModel):
    poll_interval: float = Field(600.0, ge=120.0, description="Seconds between comment checks (min 120)")
    media_amount: int = Field(5, ge=1, le=20)
    comments_per_media: int = Field(30, ge=1, le=100)
    suggest_for: list[str] = Field(default_factory=lambda: ["question", "price_inquiry", "availability", "praise"])
    templates: dict[str, str] = Field(
        default_factory=lambda: {
            "question": "Thanks for asking, @{username}! We have sent you the details in a DM.",
            "price_inquiry": "@{username} thanks for your interest! Prices are in our highlights.",
            "availability": "@{username} yes, it is available. Check the link in our bio.",
            "praise": "Thank you so much, @{username}!",
        }
    )
    ignore_spam: bool = True
    keywords: dict[str, list[str]] = Field(default_factory=dict, description="Extra classifier rules")


class SmartCommentsPlugin(Plugin):
    name = "smart_comments"
    version = "1.0.0"
    description = "Comment monitoring, categorization, question detection and review-gated reply suggestions"
    Config = SmartCommentsConfig

    async def on_load(self) -> None:
        self.classifier = ContentClassifier()
        for label, words in self.config.keywords.items():
            self.classifier.add_rule(label, words)
        self.suggester: ReplySuggester = TemplateSuggester(self.config.templates)

    async def on_config_change(self, old: Any, new: Any) -> None:
        await self.on_load()

    def set_suggester(self, suggester: ReplySuggester) -> None:
        if not isinstance(suggester, ReplySuggester):
            raise TypeError("suggester must implement async suggest(comment, classification)")
        self.suggester = suggester

    @background(interval=120.0, run_immediately=False)
    async def poll_loop(self) -> None:
        last = await self.storage.get("last_check", 0.0)
        import time

        if time.time() - last < self.config.poll_interval:
            return
        await self.check()

    @task("smart_comments.check")
    async def check(self) -> dict[str, Any]:
        """Fetch new comments on recent posts, categorize them and queue suggestions."""
        import time

        comments = await self.instagram.new_comments(self.config.media_amount)
        await self.storage.set("last_check", time.time())
        stats: dict[str, Any] = {"new": len(comments), "suggested": 0, "by_label": {}}
        for comment in comments:
            cls = self.classifier.classify(comment.text)
            stats["by_label"][cls.label] = stats["by_label"].get(cls.label, 0) + 1
            await self.records.add("comments", {**comment.to_dict(), "classification": cls.to_dict()})
            await self.emit("comment", {"comment": comment.to_dict(), "classification": cls.to_dict()})
            if cls.is_spam and self.config.ignore_spam:
                continue
            if cls.label not in self.config.suggest_for and not (
                cls.is_question and "question" in self.config.suggest_for
            ):
                continue
            text = await self.suggester.suggest(comment, cls)
            if text:
                await self.instagram.request_comment_reply(
                    comment, text, source=f"plugin:{self.name}", reason=f"{cls.label} comment"
                )
                stats["suggested"] += 1
        await self.storage.set("last_stats", stats)
        return stats

    @command("comments", description="Check for new comments now and show what was queued for review")
    async def comments_cmd(self, ctx: Context) -> None:
        stats = await self.check()
        pending = await self.review.count()
        labels = ", ".join(f"{k}: {v}" for k, v in stats["by_label"].items()) or "none"
        await ctx.reply(
            f"{stats['new']} new comments ({labels}); {stats['suggested']} replies suggested; "
            f"{pending} items waiting for review. Use 'review' and 'approve <id>'."
        )
