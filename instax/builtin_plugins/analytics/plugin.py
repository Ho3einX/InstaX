"""analytics: snapshots of account stats and post metrics, growth, engagement and exports."""

from __future__ import annotations

import csv
import io
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from instax.algorithms.analysis import engagement_analysis, hashtag_analysis
from instax.commands import Context
from instax.models import MediaItem
from instax.plugins import Plugin, command, task


class AnalyticsConfig(BaseModel):
    snapshot_time: str | None = Field("09:00", description="Daily snapshot time (scheduler timezone); null = off")
    media_amount: int = Field(30, ge=1, le=200)
    export_dir: str | None = Field(None, description="Export folder; defaults to the plugin data directory")


class AnalyticsPlugin(Plugin):
    name = "analytics"
    version = "1.0.0"
    description = "Account statistics snapshots, follower growth, engagement and exports"
    Config = AnalyticsConfig

    async def on_load(self) -> None:
        if self.config.snapshot_time:
            self.schedule("daily", self.config.snapshot_time, "analytics.snapshot", name="analytics-daily-snapshot")

    # ------------------------------------------------------------------ data collection
    @task("analytics.snapshot")
    async def snapshot(self) -> dict[str, Any]:
        """Store current follower/following/media counts and recent post metrics."""
        stats = await self.instagram.stats()
        medias = await self.instagram.recent_media(self.config.media_amount)
        snap = {
            **stats.to_dict(),
            "posts_sampled": len(medias),
            "likes_sampled": sum(m.like_count for m in medias),
            "comments_sampled": sum(m.comment_count for m in medias),
        }
        await self.records.add("snapshots", snap, created_at=stats.captured_at)
        await self.records.add(
            "posts",
            {"captured_at": stats.captured_at, "posts": [m.to_dict() for m in medias]},
            created_at=stats.captured_at,
        )
        await self.storage.set("last_snapshot", snap)
        return snap

    async def snapshots(self, days: int | None = None, limit: int = 10_000) -> list[dict[str, Any]]:
        since = time.time() - days * 86400 if days else None
        return await self.records.list("snapshots", since=since, limit=limit, newest_first=False)

    async def latest_posts(self) -> list[MediaItem]:
        rows = await self.records.list("posts", limit=1)
        if not rows:
            return await self.instagram.recent_media(self.config.media_amount)
        out = []
        for p in rows[0]["posts"]:
            taken = p.get("taken_at")
            out.append(
                MediaItem(
                    pk=p["pk"],
                    id=p["id"],
                    code=p["code"],
                    media_type=p["media_type"],
                    product_type=p["product_type"],
                    caption=p["caption"],
                    like_count=p["like_count"],
                    comment_count=p["comment_count"],
                    taken_at=datetime.fromisoformat(taken) if taken else None,
                    play_count=p.get("play_count"),
                    view_count=p.get("view_count"),
                )
            )
        return out

    # ------------------------------------------------------------------ analysis
    async def follower_growth(self, days: int = 30) -> dict[str, Any]:
        snaps = await self.snapshots(days)
        if not snaps:
            return {"days": days, "points": 0, "series": []}
        series = [
            {
                "date": datetime.fromtimestamp(s["captured_at"], timezone.utc).date().isoformat(),
                "followers": s["followers"],
                "following": s["following"],
            }
            for s in snaps
        ]
        first, last = snaps[0]["followers"], snaps[-1]["followers"]
        span_days = max((snaps[-1]["captured_at"] - snaps[0]["captured_at"]) / 86400, 1e-9)
        return {
            "days": days,
            "points": len(snaps),
            "start": first,
            "end": last,
            "change": last - first,
            "change_percent": round((last - first) / first * 100, 2) if first else None,
            "per_day": round((last - first) / span_days, 2) if len(snaps) > 1 else 0.0,
            "series": series,
        }

    async def engagement(self) -> dict[str, Any]:
        posts = await self.latest_posts()
        last = await self.storage.get("last_snapshot") or {}
        return engagement_analysis(posts, last.get("followers"))

    async def post_performance(self, limit: int = 10) -> list[dict[str, Any]]:
        posts = await self.latest_posts()
        last = await self.storage.get("last_snapshot") or {}
        followers = last.get("followers")
        ranked = sorted(posts, key=lambda m: m.like_count + m.comment_count, reverse=True)[:limit]
        return [
            {
                "url": m.url,
                "kind": m.kind,
                "likes": m.like_count,
                "comments": m.comment_count,
                "engagement_rate": round((m.like_count + m.comment_count) / followers * 100, 3) if followers else None,
                "taken_at": m.taken_at.isoformat() if m.taken_at else None,
            }
            for m in ranked
        ]

    async def hashtags(self) -> list[dict[str, Any]]:
        last = await self.storage.get("last_snapshot") or {}
        return hashtag_analysis(await self.latest_posts(), last.get("followers"))

    async def export_data(self) -> dict[str, Any]:
        return {
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "snapshots": await self.snapshots(),
            "growth_30d": await self.follower_growth(30),
            "engagement": await self.engagement(),
            "top_posts": await self.post_performance(20),
            "hashtags": await self.hashtags(),
        }

    async def export(self, fmt: str = "json", directory: str | Path | None = None) -> list[Path]:
        """Write JSON (one file) or CSV (snapshots.csv + posts.csv). Returns the written paths."""
        target = self.check_path(directory or self.config.export_dir or self.data_dir / "exports")
        target.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        data = await self.export_data()
        if fmt == "json":
            path = target / f"analytics-{stamp}.json"
            path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
            return [path]
        if fmt != "csv":
            raise ValueError("format must be json or csv")
        paths = []
        for name, rows in (
            ("snapshots", data["snapshots"]),
            ("posts", data["top_posts"]),
            ("hashtags", data["hashtags"]),
        ):
            buf = io.StringIO()
            if rows:
                writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()), extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
            path = target / f"analytics-{name}-{stamp}.csv"
            path.write_text(buf.getvalue(), encoding="utf-8")
            paths.append(path)
        return paths

    # ------------------------------------------------------------------ commands
    @command("stats", description="Current account stats and recent engagement")
    async def stats_cmd(self, ctx: Context) -> None:
        snap = await self.snapshot()
        eng = await self.engagement()
        await ctx.reply(
            f"@{snap['username']}: {snap['followers']} followers, {snap['following']} following, "
            f"{snap['media_count']} posts. Avg interactions (last {eng.get('posts', 0)} posts): "
            f"{eng.get('avg_interactions', 0)}; engagement rate: {eng.get('avg_engagement_rate', 'n/a')}%"
        )

    @command("growth", description="Follower growth over N days")
    async def growth_cmd(self, ctx: Context, days: int = 30) -> None:
        g = await self.follower_growth(days)
        if g["points"] < 2:
            await ctx.reply(f"Not enough snapshots yet ({g['points']}). Run 'stats' or wait for the daily snapshot.")
            return
        await ctx.reply(
            f"{days}d: {g['start']} -> {g['end']} ({g['change']:+d}, {g['change_percent']}%), {g['per_day']}/day"
        )

    @command("export", description="Export analytics as json or csv")
    async def export_cmd(self, ctx: Context, fmt: str = "json") -> None:
        paths = await self.export(fmt)
        await ctx.reply("Exported: " + ", ".join(p.name for p in paths))
