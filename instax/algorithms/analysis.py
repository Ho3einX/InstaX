"""Content classification, keyword filters, hashtag and engagement analysis.

Everything here works on data the user already has (their own posts, comments
on their posts, messages they received). Nothing calls Instagram.
"""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from instax.models import MediaItem
from instax.utils import extract_hashtags

QUESTION_WORDS = (
    "what",
    "why",
    "how",
    "when",
    "where",
    "who",
    "which",
    "is",
    "are",
    "can",
    "could",
    "do",
    "does",
    "did",
    "will",
    "would",
    "should",
    "may",
    "price",
    # Persian
    "چرا",
    "چطور",
    "چگونه",
    "کی",
    "کجا",
    "چه",
    "چی",
    "آیا",
    "چند",
    "کدوم",
    "کدام",
    "قیمت",
)

DEFAULT_RULES: dict[str, list[str]] = {
    "price_inquiry": ["price", "how much", "cost", "قیمت", "چند", "هزینه", "fee"],
    "availability": ["available", "in stock", "موجود", "deliver", "shipping", "ارسال"],
    "complaint": ["bad", "worst", "refund", "broken", "disappointed", "scam", "late", "بد", "خراب", "مرجوع"],
    "praise": ["love", "great", "amazing", "beautiful", "awesome", "nice", "عالی", "قشنگ", "زیبا", "ممنون"],
    "greeting": ["hi", "hello", "hey", "سلام", "درود"],
    "spam": ["follow me", "check my page", "dm for promo", "promo", "crypto", "giveaway winner", "free followers"],
}


@dataclass
class Classification:
    label: str
    scores: dict[str, int]
    is_question: bool
    is_spam: bool
    keywords: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _word_re(term: str) -> re.Pattern[str]:
    if re.fullmatch(r"[\w ]+", term, re.UNICODE):
        return re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE | re.UNICODE)
    return re.compile(re.escape(term), re.IGNORECASE)


class ContentClassifier:
    """Keyword/rule-based text classifier (questions, price, complaints, praise, spam...)."""

    def __init__(self, rules: dict[str, list[str]] | None = None, *, default_label: str = "other") -> None:
        self.rules = {k: list(v) for k, v in (rules or DEFAULT_RULES).items()}
        self.default_label = default_label
        self._compiled = {k: [(t, _word_re(t)) for t in v] for k, v in self.rules.items()}

    def add_rule(self, label: str, keywords: Iterable[str]) -> None:
        self.rules.setdefault(label, []).extend(keywords)
        self._compiled[label] = [(t, _word_re(t)) for t in self.rules[label]]

    @staticmethod
    def is_question(text: str) -> bool:
        t = text.strip().lower()
        if not t:
            return False
        if t.endswith(("?", "؟")):
            return True
        first = re.split(r"\s+", t, maxsplit=1)[0]
        return first in QUESTION_WORDS

    def classify(self, text: str) -> Classification:
        scores: dict[str, int] = {}
        hits: list[str] = []
        for label, patterns in self._compiled.items():
            n = 0
            for term, rx in patterns:
                if rx.search(text or ""):
                    n += 1
                    hits.append(term)
            if n:
                scores[label] = n
        link_spam = len(re.findall(r"https?://", text or "")) > 0
        if link_spam:
            scores["spam"] = scores.get("spam", 0) + 1
        question = self.is_question(text or "")
        if scores:
            label = max(scores, key=lambda k: (scores[k], k != "greeting"))
        else:
            label = "question" if question else self.default_label
        return Classification(
            label=label, scores=scores, is_question=question, is_spam=scores.get("spam", 0) > 0, keywords=hits
        )


class KeywordFilter:
    """Include/exclude keyword matching with whole-word support."""

    def __init__(self, include: Iterable[str] = (), exclude: Iterable[str] = (), *, require_all: bool = False) -> None:
        self.include = [(t, _word_re(t)) for t in include]
        self.exclude = [(t, _word_re(t)) for t in exclude]
        self.require_all = require_all

    def matches(self, text: str) -> bool:
        text = text or ""
        if any(rx.search(text) for _, rx in self.exclude):
            return False
        if not self.include:
            return True
        found = [bool(rx.search(text)) for _, rx in self.include]
        return all(found) if self.require_all else any(found)

    def matched_terms(self, text: str) -> list[str]:
        return [t for t, rx in self.include if rx.search(text or "")]


def engagement(media: MediaItem, followers: int | None) -> float | None:
    if not followers:
        return None
    return round((media.like_count + media.comment_count) / followers * 100, 3)


def hashtag_analysis(medias: Iterable[MediaItem], followers: int | None = None) -> list[dict[str, Any]]:
    """Per-hashtag usage and average performance across the given (own) posts."""
    buckets: dict[str, list[MediaItem]] = defaultdict(list)
    for m in medias:
        for tag in set(extract_hashtags(m.caption)):
            buckets[tag].append(m)
    rows = []
    for tag, items in buckets.items():
        likes = [m.like_count for m in items]
        comments = [m.comment_count for m in items]
        row: dict[str, Any] = {
            "hashtag": tag,
            "posts": len(items),
            "avg_likes": round(statistics.mean(likes), 2),
            "avg_comments": round(statistics.mean(comments), 2),
            "best_post": max(items, key=lambda m: m.like_count + m.comment_count).url,
        }
        if followers:
            row["avg_engagement_rate"] = round(
                statistics.mean((m.like_count + m.comment_count) / followers * 100 for m in items), 3
            )
        rows.append(row)
    rows.sort(key=lambda r: (r["avg_likes"] + r["avg_comments"], r["posts"]), reverse=True)
    return rows


def engagement_analysis(medias: list[MediaItem], followers: int | None = None) -> dict[str, Any]:
    """Engagement statistics, best posting weekday/hour and trend for the given (own) posts."""
    if not medias:
        return {"posts": 0}
    ordered = sorted(medias, key=lambda m: m.taken_at.timestamp() if m.taken_at else 0)
    totals = [m.like_count + m.comment_count for m in ordered]
    by_weekday: dict[str, list[int]] = defaultdict(list)
    by_hour: dict[int, list[int]] = defaultdict(list)
    by_kind: dict[str, list[int]] = defaultdict(list)
    for m, t in zip(ordered, totals, strict=True):
        if m.taken_at:
            by_weekday[m.taken_at.strftime("%A")].append(t)
            by_hour[m.taken_at.hour].append(t)
        by_kind[m.kind].append(t)
    half = len(totals) // 2
    trend = None
    if half:
        first, second = statistics.mean(totals[:half]), statistics.mean(totals[half:])
        trend = round((second - first) / first * 100, 1) if first else None
    result: dict[str, Any] = {
        "posts": len(ordered),
        "avg_interactions": round(statistics.mean(totals), 2),
        "median_interactions": statistics.median(totals),
        "best_weekday": max(by_weekday, key=lambda k: statistics.mean(by_weekday[k])) if by_weekday else None,
        "best_hour_utc": max(by_hour, key=lambda k: statistics.mean(by_hour[k])) if by_hour else None,
        "by_kind": {k: round(statistics.mean(v), 2) for k, v in by_kind.items()},
        "trend_percent": trend,
        "top_posts": [
            {"url": m.url, "interactions": t}
            for m, t in sorted(zip(ordered, totals, strict=True), key=lambda x: x[1], reverse=True)[:5]
        ],
    }
    if followers:
        result["avg_engagement_rate"] = round(statistics.mean(totals) / followers * 100, 3)
    return result


__all__ = [
    "DEFAULT_RULES",
    "Classification",
    "ContentClassifier",
    "KeywordFilter",
    "engagement",
    "engagement_analysis",
    "hashtag_analysis",
]
