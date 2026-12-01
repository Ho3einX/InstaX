"""daily_publisher: a publishing queue fed by hand or from a media folder.

Selection order for each run: the next queued item, otherwise the next unpublished
file in ``media_dir`` (sorted by name). A sub-folder with 2-10 images is a
carousel, ``.mp4``/``.mov`` files are reels (or feed videos with ``video_as_reel:
false``). A ``<file>.txt`` (or ``caption.txt`` inside a carousel folder) next to
the media overrides the caption template.
"""

from __future__ import annotations

import asyncio
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from instax.commands import Context, owner_only
from instax.exceptions import InstaXError
from instax.media.captions import CaptionTemplate, HashtagCollection
from instax.plugins import Plugin, command, task
from instax.scheduler.triggers import DailyTrigger, WeeklyTrigger
from instax.utils import new_id

PHOTO_EXT = (".jpg", ".jpeg", ".png", ".webp")
VIDEO_EXT = (".mp4", ".mov")


def _read_caption_file(path: str) -> str | None:
    p = Path(path)
    return p.read_text(encoding="utf-8").strip() if p.exists() else None


class DailyPublisherConfig(BaseModel):
    media_dir: str | None = Field(None, description="Folder with media to publish in name order")
    publish_time: str | None = Field("18:00", description="Local time (scheduler timezone); null = no schedule")
    days: list[str] = Field(default_factory=list, description="Weekdays (mon..sun); empty = every day")
    timezone: str | None = None
    caption_templates: list[str] = Field(default_factory=lambda: ["{weekday} post"])
    hashtag_presets: dict[str, list[str]] = Field(default_factory=dict)
    default_preset: str | None = None
    hashtags_per_post: int = Field(15, ge=0, le=30)
    location: str | None = None
    video_as_reel: bool = True
    move_published: bool = True
    notify_on_failure: bool = True
    notify_on_success: bool = False


class DailyPublisherPlugin(Plugin):
    name = "daily_publisher"
    version = "1.0.0"
    description = "Publishing queue, caption templates, hashtag presets, calendar and folder selection"
    Config = DailyPublisherConfig

    async def on_load(self) -> None:
        cfg = self.config
        if cfg.publish_time:
            tz = cfg.timezone or self.context.app_config.get("scheduler", {}).get("timezone", "UTC")
            if cfg.days:
                self.schedule(
                    "weekly", cfg.days, cfg.publish_time, "daily_publisher.publish_next", name="daily-publisher", tz=tz
                )
            else:
                self.schedule("daily", cfg.publish_time, "daily_publisher.publish_next", name="daily-publisher", tz=tz)

    # ------------------------------------------------------------------ queue
    async def queue(self) -> list[dict[str, Any]]:
        return list(await self.storage.get("queue", []))

    async def enqueue(
        self, paths: list[str] | str, caption: str | None = None, *, kind: str | None = None, preset: str | None = None
    ) -> dict[str, Any]:
        items = [paths] if isinstance(paths, str) else list(paths)
        resolved = [str(self.check_path(p)) for p in items]
        missing = await asyncio.to_thread(lambda: [p for p in resolved if not Path(p).exists()])
        if missing:
            raise InstaXError(f"{missing[0]} does not exist")
        entry = {
            "id": new_id("q_"),
            "paths": resolved,
            "caption": caption,
            "kind": kind or self._kind_for(resolved),
            "preset": preset,
            "added_at": datetime.now(timezone.utc).isoformat(),
        }
        queue = await self.queue()
        queue.append(entry)
        await self.storage.set("queue", queue)
        return entry

    async def dequeue(self, item_id: str) -> bool:
        queue = await self.queue()
        kept = [q for q in queue if q["id"] != item_id]
        await self.storage.set("queue", kept)
        return len(kept) < len(queue)

    def _kind_for(self, paths: list[str]) -> str:
        if len(paths) > 1:
            return "carousel"
        suffix = Path(paths[0]).suffix.lower()
        if suffix in VIDEO_EXT:
            return "reel" if self.config.video_as_reel else "video"
        return "photo"

    # ------------------------------------------------------------------ folder selection
    async def _published(self) -> set[str]:
        return set(await self.storage.get("published_files", []))

    async def folder_candidates(self) -> list[dict[str, Any]]:
        if not self.config.media_dir:
            return []
        root = self.check_path(self.config.media_dir)
        return await asyncio.to_thread(self._scan_folder, root, await self._published())

    def _scan_folder(self, root: Path, done: set[str]) -> list[dict[str, Any]]:
        """Blocking directory listing (run in a thread)."""
        if not root.exists():
            return []
        out = []
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith(".") or entry.name == "published" or str(entry) in done:
                continue
            if entry.is_dir():
                imgs = sorted(str(p) for p in entry.iterdir() if p.suffix.lower() in PHOTO_EXT + VIDEO_EXT)
                if 2 <= len(imgs) <= 10:
                    out.append(
                        {
                            "source": str(entry),
                            "paths": imgs,
                            "kind": "carousel",
                            "caption_file": str(entry / "caption.txt"),
                        }
                    )
            elif entry.suffix.lower() in PHOTO_EXT + VIDEO_EXT:
                out.append(
                    {
                        "source": str(entry),
                        "paths": [str(entry)],
                        "kind": self._kind_for([str(entry)]),
                        "caption_file": str(entry.with_suffix(entry.suffix + ".txt")),
                    }
                )
        return out

    # ------------------------------------------------------------------ captions
    async def build_caption(self, item: dict[str, Any], when: datetime | None = None) -> tuple[str, list[str]]:
        when = when or datetime.now()
        caption = item.get("caption")
        cap_file = item.get("caption_file")
        if not caption and cap_file:
            caption = await asyncio.to_thread(_read_caption_file, cap_file)
        if not caption:
            templates = self.config.caption_templates or ["{weekday} post"]
            counter = int(await self.storage.get("template_counter", 0))
            await self.storage.set("template_counter", counter + 1)
            name = Path(item["paths"][0]).stem.replace("_", " ").replace("-", " ")
            caption = CaptionTemplate(templates[counter % len(templates)]).render(when, name=name)
        preset = item.get("preset") or self.config.default_preset
        tags: list[str] = []
        if preset:
            if preset not in self.config.hashtag_presets:
                raise InstaXError(f"unknown hashtag preset {preset!r}")
            tags = HashtagCollection(preset, self.config.hashtag_presets[preset]).pick(
                self.config.hashtags_per_post, shuffle=True, seed=when.toordinal()
            )
        return caption, tags

    # ------------------------------------------------------------------ publishing
    async def next_item(self) -> dict[str, Any] | None:
        queue = await self.queue()
        if queue:
            return {**queue[0], "from_queue": True}
        candidates = await self.folder_candidates()
        return candidates[0] if candidates else None

    @task("daily_publisher.publish_next")
    async def publish_next(self) -> dict[str, Any] | None:
        item = await self.next_item()
        if item is None:
            self.log.warning("nothing to publish: queue and media folder are empty")
            if self.config.notify_on_failure:
                await self.notify(
                    "Daily publisher", "Nothing to publish: the queue and media folder are empty", level="warning"
                )
            return None
        caption, tags = await self.build_caption(item)
        method = {
            "photo": self.instagram.publish_photo,
            "video": self.instagram.publish_video,
            "reel": self.instagram.publish_reel,
        }.get(item["kind"])
        try:
            if item["kind"] == "carousel":
                result = await self.instagram.publish_carousel(
                    item["paths"], caption, hashtags=tags, location=self.config.location, source=self.name
                )
            elif method is not None:
                result = await method(
                    item["paths"][0], caption, hashtags=tags, location=self.config.location, source=self.name
                )
            else:
                raise InstaXError(f"unknown kind {item['kind']!r}")
        except Exception as exc:
            await self.emit("failed", {"item": item, "error": str(exc)})
            if self.config.notify_on_failure:
                await self.notify("Publishing failed", f"{Path(item['paths'][0]).name}: {exc}", level="error")
            raise
        done = await self.storage.get("published_files", [])
        if item.get("from_queue"):
            await self.dequeue(item["id"])
            done.extend(item["paths"])  # a queued file inside media_dir must not be picked again
            await self.storage.set("published_files", done[-5000:])
        else:
            done.append(item["source"])
            await self.storage.set("published_files", done[-5000:])
            if self.config.move_published and self.config.media_dir:
                dest = self.check_path(Path(self.config.media_dir) / "published")
                dest.mkdir(exist_ok=True)
                shutil.move(item["source"], dest / Path(item["source"]).name)
        info = {
            "kind": item["kind"],
            "media_pk": result.media_pk,
            "duplicate": result.duplicate,
            "files": [Path(p).name for p in item["paths"]],
        }
        await self.emit("published", info)
        if self.config.notify_on_success:
            await self.notify("Published", f"{item['kind']} {info['files'][0]} -> {result.media_pk}")
        return info

    # ------------------------------------------------------------------ calendar
    async def calendar(self, days: int = 14) -> list[dict[str, Any]]:
        """Upcoming publishing slots and what each would publish (queue first, then folder)."""
        if not self.config.publish_time:
            return []
        tz = self.config.timezone or self.context.app_config.get("scheduler", {}).get("timezone", "UTC")
        trig = (
            WeeklyTrigger(self.config.days, self.config.publish_time, tz)
            if self.config.days
            else DailyTrigger(self.config.publish_time, tz)
        )
        now = datetime.now(timezone.utc)
        slots = [s for s in trig.upcoming(days * 7, now) if s <= now + timedelta(days=days)]
        upcoming = [*(await self.queue()), *await self.folder_candidates()]
        out = []
        for i, slot in enumerate(slots):
            item = upcoming[i] if i < len(upcoming) else None
            out.append(
                {
                    "at": slot.isoformat(),
                    "kind": item["kind"] if item else None,
                    "files": [Path(p).name for p in item["paths"]] if item else [],
                    "source": "queue" if item and "id" in item else ("folder" if item else None),
                }
            )
        return out

    # ------------------------------------------------------------------ commands
    @command("queue", description="queue list | queue add <path> [caption] | queue remove <id>", filters=[owner_only])
    async def queue_cmd(self, ctx: Context, action: str = "list", arg: str = "", *caption: str) -> None:
        if action == "add":
            entry = await self.enqueue(arg, " ".join(caption) or None)
            await ctx.reply(f"Queued {entry['id']} ({entry['kind']})")
        elif action == "remove":
            await ctx.reply("Removed" if await self.dequeue(arg) else f"No queue item {arg}")
        else:
            q = await self.queue()
            await ctx.reply("\n".join(f"{x['id']} {x['kind']} {Path(x['paths'][0]).name}" for x in q) or "Queue empty")

    @command("calendar", description="Upcoming publishing slots")
    async def calendar_cmd(self, ctx: Context, days: int = 7) -> None:
        rows = await self.calendar(days)
        await ctx.reply(
            "\n".join(f"{r['at'][:16]} {r['kind'] or '-'} {', '.join(r['files'])}" for r in rows)
            or "No schedule configured"
        )

    @command("publish_now", description="Publish the next item immediately", filters=[owner_only])
    async def publish_now_cmd(self, ctx: Context) -> None:
        info = await self.publish_next()
        await ctx.reply(f"Published {info['kind']}: {info['media_pk']}" if info else "Nothing to publish")
