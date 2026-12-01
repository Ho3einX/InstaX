"""Caption templates, hashtag collections and caption validation."""

from __future__ import annotations

import random
import re
import string
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from instax.exceptions import CaptionError
from instax.media.validation import DEFAULT_LIMITS, MediaLimits
from instax.utils import extract_hashtags, extract_mentions

_TAG_CLEAN = re.compile(r"[^\w]", re.UNICODE)


def normalize_hashtag(tag: str) -> str:
    tag = tag.strip().lstrip("#")
    tag = _TAG_CLEAN.sub("", tag)
    return tag.lower()


class _SafeDict(dict[str, Any]):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


@dataclass
class CaptionTemplate:
    """A caption with ``{placeholders}``.

    Built-in placeholders: ``{date}``, ``{weekday}``, ``{time}``. Unknown
    placeholders are left untouched so a template never crashes a schedule.
    """

    text: str
    name: str = ""

    def placeholders(self) -> list[str]:
        return [f for _, f, _, _ in string.Formatter().parse(self.text) if f]

    def render(self, now: datetime | None = None, **values: Any) -> str:
        now = now or datetime.now()
        base = {"date": now.strftime("%Y-%m-%d"), "weekday": now.strftime("%A"), "time": now.strftime("%H:%M")}
        base.update(values)
        return self.text.format_map(_SafeDict(base))


@dataclass
class HashtagCollection:
    """A named group of hashtags (for example 'travel' or 'food')."""

    name: str
    tags: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        seen: list[str] = []
        for t in self.tags:
            n = normalize_hashtag(t)
            if n and n not in seen:
                seen.append(n)
        self.tags = seen

    def add(self, *tags: str) -> None:
        for t in tags:
            n = normalize_hashtag(t)
            if n and n not in self.tags:
                self.tags.append(n)

    def remove(self, *tags: str) -> None:
        drop = {normalize_hashtag(t) for t in tags}
        self.tags = [t for t in self.tags if t not in drop]

    def pick(self, count: int | None = None, *, shuffle: bool = False, seed: int | None = None) -> list[str]:
        tags = list(self.tags)
        if shuffle:
            random.Random(seed).shuffle(tags)
        return tags[: count or None]

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "tags": self.tags}


def build_caption(
    text: str,
    hashtags: Iterable[str] = (),
    *,
    separator: str = "\n\n",
    limits: MediaLimits = DEFAULT_LIMITS,
    validate: bool = True,
) -> str:
    """Append hashtags that are not already in ``text`` and validate the result."""
    existing = set(extract_hashtags(text))
    extra: list[str] = []
    for tag in hashtags:
        n = normalize_hashtag(tag)
        if n and n not in existing and n not in extra:
            extra.append(n)
    caption = text.rstrip()
    if extra:
        caption = (caption + separator if caption else "") + " ".join(f"#{t}" for t in extra)
    if validate:
        validate_caption(caption, limits)
    return caption


def caption_problems(caption: str, limits: MediaLimits = DEFAULT_LIMITS) -> list[str]:
    problems: list[str] = []
    if len(caption) > limits.caption_max_chars:
        problems.append(f"caption has {len(caption)} characters; limit {limits.caption_max_chars}")
    tags = extract_hashtags(caption)
    if len(tags) > limits.caption_max_hashtags:
        problems.append(f"caption has {len(tags)} hashtags; limit {limits.caption_max_hashtags}")
    mentions = extract_mentions(caption)
    if len(mentions) > limits.caption_max_mentions:
        problems.append(f"caption has {len(mentions)} mentions; limit {limits.caption_max_mentions}")
    return problems


def validate_caption(caption: str, limits: MediaLimits = DEFAULT_LIMITS) -> str:
    problems = caption_problems(caption, limits)
    if problems:
        raise CaptionError("; ".join(problems), problems=problems)
    return caption
