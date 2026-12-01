"""workflow: run YAML/JSON workflows on bot events.

Workflow files live in ``workflow_dir`` (default ``workflows/``). Custom Python
functions are registered from your bot code::

    bot.plugins.loaded["workflow"].engine.register_function("tag_vip", tag_vip)
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from instax.commands import Context, owner_only
from instax.events import Event
from instax.plugins import Plugin, command, listen
from instax.workflows import WorkflowEngine, WorkflowServices

# Events that must never trigger workflows (prevents feedback loops and noise).
IGNORED_PREFIXES = ("workflow.", "plugin.workflow.", "client.request", "publish.progress")


class WorkflowConfig(BaseModel):
    workflow_dir: str = "workflows"
    inline: list[dict[str, Any]] = Field(default_factory=list, description="Workflows defined directly in config")


class WorkflowPlugin(Plugin):
    name = "workflow"
    version = "1.0.0"
    description = "Event to action workflows from YAML/JSON"
    Config = WorkflowConfig

    async def on_load(self) -> None:
        self.engine = WorkflowEngine(
            WorkflowServices(
                notify=self.notify,
                emit=self.emit,
                run_task=self.run_task,
                request_dm_reply=self.instagram.request_dm_reply,
                request_comment_reply=self.instagram.request_comment_reply,
                storage_set=self.storage.set,
                record=lambda run: self.records.add("runs", run),
            )
        )
        self.load_definitions()

    def load_definitions(self) -> int:
        self.engine.workflows.clear()
        directory = self.check_path(self.config.workflow_dir)
        count = 0
        if directory.exists():
            for path in sorted(directory.iterdir()):
                if path.suffix.lower() in (".yaml", ".yml", ".json"):
                    count += len(self.engine.load_file(path))
        for item in self.config.inline:
            self.engine.add(item)
            count += 1
        self.log.info("%d workflow(s) loaded", count)
        return count

    async def on_config_change(self, old: Any, new: Any) -> None:
        self.load_definitions()

    @listen("*")
    async def on_event(self, data: Any, event: Event) -> None:
        if event.name.startswith(IGNORED_PREFIXES):
            return
        if not any(wf.trigger.event == event.name for wf in self.engine.workflows.values()):
            return
        await self.engine.handle(event.name, data)

    @command("workflows", description="List workflows, or 'workflows reload'", filters=[owner_only])
    async def workflows_cmd(self, ctx: Context, action: str = "list") -> None:
        if action == "reload":
            await ctx.reply(f"Loaded {self.load_definitions()} workflow(s)")
            return
        lines = [
            f"{wf.name} [{'on' if wf.enabled else 'off'}] on {wf.trigger.event}: "
            f"{', '.join(a.type for a in wf.actions)}"
            for wf in self.engine.workflows.values()
        ]
        await ctx.reply("\n".join(lines) or "No workflows")
