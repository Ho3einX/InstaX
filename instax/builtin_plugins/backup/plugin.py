"""backup: zip archives of account metadata, publishing history, configuration and analytics.

Sessions, credentials and the audit log are never included: a backup must be
safe to copy elsewhere.
"""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from instax.commands import Context, owner_only
from instax.plugins import Plugin, command, task


class BackupConfig(BaseModel):
    backup_dir: str | None = Field(None, description="Where archives go; defaults to the plugin data directory")
    keep: int = Field(10, ge=1, le=500, description="Number of archives to keep")
    schedule: str | None = Field("0 3 * * 0", description="Cron expression; null disables scheduled backups")
    include_followers: bool = Field(False, description="Include a follower list snapshot (one API call)")
    followers_amount: int = Field(200, ge=1, le=2000)


class BackupPlugin(Plugin):
    name = "backup"
    version = "1.0.0"
    description = "Backups of account metadata, publishing history, configuration and analytics"
    Config = BackupConfig

    async def on_load(self) -> None:
        if self.config.schedule:
            self.schedule("cron", self.config.schedule, "backup.create", name="backup-scheduled")

    def _dir(self) -> Path:
        target = self.check_path(self.config.backup_dir or self.data_dir / "archives")
        target.mkdir(parents=True, exist_ok=True)
        return target

    async def collect(self) -> dict[str, Any]:
        profile = await self.instagram.account_info()
        stats = await self.instagram.stats()
        data: dict[str, Any] = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "account": {"profile": profile.to_dict(), "stats": stats.to_dict()},
            "publishing_history": await self.instagram.publish_history(10_000),
            "config": self.context.app_config,
            "analytics": await self.dependency("analytics").export_data(),
        }
        if self.config.include_followers:
            data["followers"] = [u.to_dict() for u in await self.instagram.followers(self.config.followers_amount)]
        return data

    @task("backup.create")
    async def create(self) -> str:
        data = await self.collect()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        path = self._dir() / f"instax-backup-{stamp}.zip"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for key, value in data.items():
                zf.writestr(f"{key}.json", json.dumps(value, indent=2, default=str, ensure_ascii=False))
            manifest = {
                "format": 1,
                "files": sorted(data),
                "created_at": data["created_at"],
                "note": "No sessions or credentials are included.",
            }
            zf.writestr("MANIFEST.json", json.dumps(manifest, indent=2))
        path.chmod(0o600)
        self._prune()
        await self.storage.set("last_backup", {"path": str(path), "created_at": data["created_at"]})
        self.log.info("backup written to %s", path)
        return str(path)

    def _prune(self) -> list[Path]:
        archives = sorted(self._dir().glob("instax-backup-*.zip"))
        removed = archives[: max(0, len(archives) - self.config.keep)]
        for p in removed:
            p.unlink()
        return removed

    def list_backups(self) -> list[dict[str, Any]]:
        return [{"name": p.name, "size": p.stat().st_size} for p in sorted(self._dir().glob("instax-backup-*.zip"))]

    @staticmethod
    def read_backup(path: str | Path) -> dict[str, Any]:
        with zipfile.ZipFile(path) as zf:
            return {n[:-5]: json.loads(zf.read(n)) for n in zf.namelist() if n.endswith(".json")}

    @command("backup", description="Create a backup now (or 'backup list')", filters=[owner_only])
    async def backup_cmd(self, ctx: Context, action: str = "create") -> None:
        if action == "list":
            rows = self.list_backups()
            await ctx.reply("\n".join(f"{r['name']} ({r['size']} bytes)" for r in rows) or "No backups yet")
            return
        path = await self.create()
        await ctx.reply(f"Backup created: {Path(path).name}")
