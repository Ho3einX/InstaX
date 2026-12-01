"""content_manager: a media library with categories, drafts, caption collections and hashtag groups."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from instax.commands import Context, owner_only
from instax.exceptions import InstaXError
from instax.media.captions import HashtagCollection, build_caption
from instax.media.validation import validate_media
from instax.plugins import Plugin, command

MEDIA_EXT = (".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov")


def _scan_library(roots: list[Path], library: dict[str, dict[str, Any]]) -> dict[str, int]:
    """Blocking directory walk (run in a thread). Mutates ``library`` in place."""
    added = 0
    for root in roots:
        if not root.exists():
            continue
        for p in sorted(root.rglob("*")):
            if p.suffix.lower() not in MEDIA_EXT or "published" in p.parts:
                continue
            key = str(p)
            if key not in library:
                rel = p.relative_to(root)
                library[key] = {
                    "path": key,
                    "category": rel.parts[0] if len(rel.parts) > 1 else "uncategorized",
                    "tags": [],
                    "added_at": datetime.now(timezone.utc).isoformat(),
                    "kind": "video" if p.suffix.lower() in (".mp4", ".mov") else "photo",
                }
                added += 1
    removed = [k for k in library if not Path(k).exists()]
    for k in removed:
        del library[k]
    return {"added": added, "removed": len(removed), "total": len(library)}


class ContentManagerConfig(BaseModel):
    library_dirs: list[str] = Field(default_factory=list, description="Folders scanned into the media library")
    hashtag_groups: dict[str, list[str]] = Field(default_factory=dict, description="Initial hashtag groups")


class ContentManagerPlugin(Plugin):
    name = "content_manager"
    version = "1.0.0"
    description = "Organize media, drafts, caption collections and hashtag groups"
    Config = ContentManagerConfig

    async def on_load(self) -> None:
        groups = await self.storage.get("hashtag_groups", {})
        for name, tags in self.config.hashtag_groups.items():
            groups.setdefault(name, HashtagCollection(name, tags).tags)
        await self.storage.set("hashtag_groups", groups)

    # ------------------------------------------------------------------ library
    async def scan(self) -> dict[str, int]:
        """Index media files. The category defaults to the sub-folder name."""
        library: dict[str, dict[str, Any]] = await self.storage.get("library", {})
        roots = [self.check_path(d) for d in self.config.library_dirs]
        result = await asyncio.to_thread(_scan_library, roots, library)
        await self.storage.set("library", library)
        return result

    async def library(self, category: str | None = None, tag: str | None = None) -> list[dict[str, Any]]:
        items = list((await self.storage.get("library", {})).values())
        if category:
            items = [i for i in items if i["category"] == category]
        if tag:
            items = [i for i in items if tag in i["tags"]]
        return sorted(items, key=lambda i: i["path"])

    async def categorize(self, path: str, category: str, tags: list[str] | None = None) -> dict[str, Any]:
        library = await self.storage.get("library", {})
        key = str(self.check_path(path))
        if key not in library:
            raise InstaXError(f"{path} is not in the library; run scan first")
        library[key]["category"] = category
        if tags is not None:
            library[key]["tags"] = sorted(set(tags))
        await self.storage.set("library", library)
        return dict(library[key])

    async def categories(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in (await self.storage.get("library", {})).values():
            counts[item["category"]] = counts.get(item["category"], 0) + 1
        return dict(sorted(counts.items()))

    def validate(self, path: str, kind: str) -> dict[str, Any]:
        reports = validate_media(kind, str(self.check_path(path)))
        return reports[0].to_dict()

    # ------------------------------------------------------------------ captions & hashtags
    async def save_caption(self, collection: str, text: str) -> int:
        captions = await self.storage.get("captions", {})
        captions.setdefault(collection, []).append(text)
        await self.storage.set("captions", captions)
        return len(captions[collection])

    async def captions(self, collection: str | None = None) -> dict[str, list[str]]:
        captions = await self.storage.get("captions", {})
        return {collection: captions.get(collection, [])} if collection else captions

    async def hashtag_group(self, name: str) -> HashtagCollection:
        groups = await self.storage.get("hashtag_groups", {})
        return HashtagCollection(name, groups.get(name, []))

    async def save_hashtag_group(self, group: HashtagCollection) -> None:
        groups = await self.storage.get("hashtag_groups", {})
        groups[group.name] = group.tags
        await self.storage.set("hashtag_groups", groups)

    async def hashtag_groups(self) -> dict[str, list[str]]:
        return dict(await self.storage.get("hashtag_groups", {}))

    # ------------------------------------------------------------------ drafts
    async def create_draft(
        self,
        path: str | list[str],
        caption: str = "",
        *,
        kind: str | None = None,
        hashtag_group: str | None = None,
        category: str | None = None,
    ) -> Any:
        paths = [path] if isinstance(path, str) else list(path)
        resolved = [str(self.check_path(p)) for p in paths]
        if kind is None:
            kind = (
                "carousel"
                if len(resolved) > 1
                else ("reel" if Path(resolved[0]).suffix.lower() in (".mp4", ".mov") else "photo")
            )
        tags = (await self.hashtag_group(hashtag_group)).tags if hashtag_group else []
        build_caption(caption, tags)  # validates limits early
        return await self.instagram.drafts.create(
            kind, resolved, caption, hashtags=tags, category=category, status="ready"
        )

    # ------------------------------------------------------------------ commands
    @command("drafts", description="List drafts (optionally by category)")
    async def drafts_cmd(self, ctx: Context, category: str = "") -> None:
        drafts = await self.instagram.drafts.list(category=category or None)
        await ctx.reply(
            "\n".join(f"{d.id} [{d.status}] {d.kind} {d.category or '-'} {d.caption[:40]!r}" for d in drafts)
            or "No drafts"
        )

    @command(
        "hashtags",
        description="Show or edit a hashtag group: hashtags <group> [add|remove tags...]",
        filters=[owner_only],
    )
    async def hashtags_cmd(self, ctx: Context, group: str = "", action: str = "", *tags: str) -> None:
        if not group:
            groups = await self.hashtag_groups()
            await ctx.reply("\n".join(f"{k}: {len(v)} tags" for k, v in groups.items()) or "No hashtag groups")
            return
        col = await self.hashtag_group(group)
        if action == "add":
            col.add(*tags)
        elif action == "remove":
            col.remove(*tags)
        if action in ("add", "remove"):
            await self.save_hashtag_group(col)
        await ctx.reply(" ".join(f"#{t}" for t in col.tags) or f"Group {group} is empty")

    @command("library", description="Scan and summarize the media library", filters=[owner_only])
    async def library_cmd(self, ctx: Context) -> None:
        result = await self.scan()
        cats = await self.categories()
        await ctx.reply(
            f"{result['total']} files ({result['added']} new). " + ", ".join(f"{k}: {v}" for k, v in cats.items())
        )
