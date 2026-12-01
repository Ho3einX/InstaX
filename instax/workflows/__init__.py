"""Event -> condition -> action workflows defined in YAML or JSON.

.. code-block:: yaml

    workflows:
      - name: price-questions
        trigger:
          event: message
          condition: {field: text, op: contains_any, value: [price, "how much"]}
        cooldown_seconds: 3600
        actions:
          - type: review_dm_reply
            text: "Hi {username}! Prices are in the highlights."
          - type: notify
            title: "Price question"
            message: "{username}: {text}"

Actions are a fixed vocabulary plus *named* Python functions registered in
code (``engine.register_function``). A YAML file can never import or run
arbitrary code.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from instax.algorithms.conditions import _MISSING, evaluate, get_field, validate_condition
from instax.exceptions import WorkflowError
from instax.logging import get_logger

ActionFunc = Callable[[dict[str, Any], "WorkflowRun"], Awaitable[Any]]
_TEMPLATE_RE = re.compile(r"\{([A-Za-z_][\w.]*)\}")


def render(template: Any, data: Any, extra: dict[str, Any] | None = None) -> Any:
    """Replace ``{field.path}`` placeholders with values from the event data."""
    if isinstance(template, dict):
        return {k: render(v, data, extra) for k, v in template.items()}
    if isinstance(template, list):
        return [render(v, data, extra) for v in template]
    if not isinstance(template, str):
        return template

    def sub(m: re.Match[str]) -> str:
        path = m.group(1)
        source = extra if extra and path.split(".")[0] in extra else data
        value = get_field(source, path)
        return m.group(0) if value is _MISSING else str(value)

    return _TEMPLATE_RE.sub(sub, template)


class TriggerDef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event: str
    condition: dict[str, Any] | None = None

    @field_validator("condition")
    @classmethod
    def _cond(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        try:
            validate_condition(v, "trigger.condition")
        except WorkflowError as exc:
            raise ValueError(str(exc)) from exc
        return v


ACTION_TYPES = (
    "log",
    "notify",
    "emit",
    "run_task",
    "call",
    "set",
    "review_dm_reply",
    "review_comment_reply",
    "stop_if",
)


class ActionDef(BaseModel):
    model_config = ConfigDict(extra="allow")
    type: str

    @field_validator("type")
    @classmethod
    def _type(cls, v: str) -> str:
        if v not in ACTION_TYPES:
            raise ValueError(f"unknown action type {v!r}; valid: {ACTION_TYPES}")
        return v

    def params(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class WorkflowDef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    description: str = ""
    enabled: bool = True
    trigger: TriggerDef
    actions: list[ActionDef] = Field(min_length=1)
    cooldown_seconds: float = Field(0.0, ge=0)
    cooldown_key: str | None = Field(None, description="field path to scope the cooldown (e.g. username)")
    max_runs_per_hour: int | None = Field(None, ge=1)


@dataclass
class WorkflowRun:
    workflow: str
    event: str
    data: Any
    vars: dict[str, Any] = field(default_factory=dict)
    actions_done: list[str] = field(default_factory=list)
    stopped: bool = False
    error: str | None = None
    started_at: float = field(default_factory=time.time)
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow": self.workflow,
            "event": self.event,
            "actions": self.actions_done,
            "stopped": self.stopped,
            "error": self.error,
            "started_at": self.started_at,
            "duration_ms": self.duration_ms,
            "vars": self.vars,
        }


@dataclass
class WorkflowServices:
    """What actions can touch. Every field is optional; missing ones make that action fail clearly."""

    notify: Callable[..., Awaitable[Any]] | None = None
    emit: Callable[[str, Any], Awaitable[Any]] | None = None
    run_task: Callable[..., Awaitable[Any]] | None = None
    request_dm_reply: Callable[..., Awaitable[Any]] | None = None
    request_comment_reply: Callable[..., Awaitable[Any]] | None = None
    storage_set: Callable[[str, Any], Awaitable[Any]] | None = None
    record: Callable[[dict[str, Any]], Awaitable[Any]] | None = None


class WorkflowEngine:
    def __init__(self, services: WorkflowServices | None = None) -> None:
        self.services = services or WorkflowServices()
        self.workflows: dict[str, WorkflowDef] = {}
        self.functions: dict[str, Callable[..., Awaitable[Any]]] = {}
        self.history: list[WorkflowRun] = []
        self._last_run: dict[str, float] = {}
        self._hour_runs: dict[str, list[float]] = {}
        self.log = get_logger("workflows")
        self._actions: dict[str, ActionFunc] = {
            "log": self._a_log,
            "notify": self._a_notify,
            "emit": self._a_emit,
            "run_task": self._a_run_task,
            "call": self._a_call,
            "set": self._a_set,
            "review_dm_reply": self._a_review_dm,
            "review_comment_reply": self._a_review_comment,
            "stop_if": self._a_stop_if,
        }

    # ------------------------------------------------------------------ definitions
    def register_function(self, name: str, func: Callable[..., Awaitable[Any]]) -> None:
        """Expose a Python coroutine to workflows as ``{type: call, function: name}``."""
        self.functions[name] = func

    def add(self, definition: WorkflowDef | dict[str, Any]) -> WorkflowDef:
        try:
            wf = definition if isinstance(definition, WorkflowDef) else WorkflowDef.model_validate(definition)
        except ValidationError as exc:
            raise WorkflowError(f"invalid workflow definition:\n{exc}") from exc
        for i, action in enumerate(wf.actions):
            if action.type == "call" and action.params().get("function") is None:
                raise WorkflowError(f"workflow {wf.name}: action {i} needs 'function'")
            if action.type == "stop_if":
                validate_condition(action.params().get("condition"), f"{wf.name}.actions[{i}].condition")
        self.workflows[wf.name] = wf
        return wf

    def remove(self, name: str) -> bool:
        return self.workflows.pop(name, None) is not None

    @staticmethod
    def parse(text: str, fmt: str = "yaml") -> list[dict[str, Any]]:
        data = json.loads(text) if fmt == "json" else yaml.safe_load(text)
        if isinstance(data, dict) and "workflows" in data:
            data = data["workflows"]
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise WorkflowError("workflow file must contain a list or a 'workflows' key")
        return data

    def load_file(self, path: str | Path) -> list[WorkflowDef]:
        p = Path(path)
        fmt = "json" if p.suffix.lower() == ".json" else "yaml"
        try:
            items = self.parse(p.read_text(encoding="utf-8"), fmt)
        except (OSError, yaml.YAMLError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"cannot read workflows from {p}: {exc}") from exc
        return [self.add(item) for item in items]

    def dump(self, fmt: str = "yaml") -> str:
        data = {"workflows": [wf.model_dump(mode="json", exclude_none=True) for wf in self.workflows.values()]}
        for wf in data["workflows"]:
            wf["actions"] = [{"type": a.pop("type"), **a} for a in wf["actions"]]
        return json.dumps(data, indent=2) if fmt == "json" else yaml.safe_dump(data, sort_keys=False)

    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.write_text(self.dump("json" if p.suffix == ".json" else "yaml"), encoding="utf-8")

    # ------------------------------------------------------------------ execution
    def _cooldown_ok(self, wf: WorkflowDef, data: Any) -> bool:
        now = time.time()
        key = wf.name
        if wf.cooldown_key:
            v = get_field(data, wf.cooldown_key)
            key = f"{wf.name}:{'' if v is _MISSING else v}"
        if wf.cooldown_seconds and now - self._last_run.get(key, -1e18) < wf.cooldown_seconds:
            return False
        if wf.max_runs_per_hour:
            runs = [t for t in self._hour_runs.get(wf.name, []) if now - t < 3600]
            self._hour_runs[wf.name] = runs
            if len(runs) >= wf.max_runs_per_hour:
                return False
            runs.append(now)
        self._last_run[key] = now
        return True

    async def handle(self, event: str, data: Any) -> list[WorkflowRun]:
        runs: list[WorkflowRun] = []
        for wf in list(self.workflows.values()):
            if not wf.enabled or wf.trigger.event != event:
                continue
            if not evaluate(wf.trigger.condition, data):
                continue
            if not self._cooldown_ok(wf, data):
                self.log.debug("workflow %s skipped by cooldown/rate limit", wf.name)
                continue
            runs.append(await self.run(wf, event, data))
        return runs

    async def run(self, wf: WorkflowDef, event: str, data: Any) -> WorkflowRun:
        run = WorkflowRun(wf.name, event, data)
        start = time.perf_counter()
        for i, action in enumerate(wf.actions):
            try:
                params = render(action.params(), data, {"vars": run.vars})
                result = await self._actions[action.type](params, run)
                run.vars[f"step{i}"] = result
                run.actions_done.append(action.type)
            except Exception as exc:
                run.error = f"action {i} ({action.type}): {type(exc).__name__}: {exc}"
                self.log.error("workflow %s failed: %s", wf.name, run.error)
                break
            if run.stopped:
                break
        run.duration_ms = round((time.perf_counter() - start) * 1000, 3)
        self.history.append(run)
        del self.history[:-500]
        if self.services.record is not None:
            try:
                await self.services.record(run.to_dict())
            except Exception:
                self.log.exception("could not persist workflow run")
        return run

    # ------------------------------------------------------------------ actions
    def _svc(self, name: str) -> Any:
        fn = getattr(self.services, name)
        if fn is None:
            raise WorkflowError(f"this bot does not provide the {name!r} service to workflows")
        return fn

    async def _a_log(self, p: dict[str, Any], run: WorkflowRun) -> Any:
        self.log.info("[%s] %s", run.workflow, p.get("message", ""))
        return p.get("message")

    async def _a_notify(self, p: dict[str, Any], run: WorkflowRun) -> Any:
        return await self._svc("notify")(
            p.get("title", run.workflow), p.get("message", ""), level=p.get("level", "info")
        )

    async def _a_emit(self, p: dict[str, Any], run: WorkflowRun) -> Any:
        event = p.get("event")
        if not event:
            raise WorkflowError("emit needs 'event'")
        if event == run.event:
            raise WorkflowError("a workflow may not emit its own trigger event (loop)")
        return await self._svc("emit")(f"workflow.{event}", p.get("data"))

    async def _a_run_task(self, p: dict[str, Any], run: WorkflowRun) -> Any:
        return await self._svc("run_task")(p["task"], **(p.get("kwargs") or {}))

    async def _a_call(self, p: dict[str, Any], run: WorkflowRun) -> Any:
        name = p["function"]
        func = self.functions.get(name)
        if func is None:
            raise WorkflowError(f"function {name!r} is not registered")
        return await func(run.data, **(p.get("args") or {}))

    async def _a_set(self, p: dict[str, Any], run: WorkflowRun) -> Any:
        await self._svc("storage_set")(str(p["key"]), p.get("value"))
        return p.get("value")

    async def _a_review_dm(self, p: dict[str, Any], run: WorkflowRun) -> Any:
        thread_id = p.get("thread_id") or get_field(run.data, "thread_id")
        if thread_id is _MISSING or not thread_id:
            raise WorkflowError("review_dm_reply needs a thread_id in the event or the action")
        item = await self._svc("request_dm_reply")(
            str(thread_id), p["text"], source=f"workflow:{run.workflow}", reason=p.get("reason")
        )
        return getattr(item, "id", item)

    async def _a_review_comment(self, p: dict[str, Any], run: WorkflowRun) -> Any:
        comment = get_field(run.data, p.get("comment_field", "comment"))
        if comment is _MISSING:
            comment = run.data
        item = await self._svc("request_comment_reply")(
            comment, p["text"], source=f"workflow:{run.workflow}", reason=p.get("reason")
        )
        return getattr(item, "id", item)

    async def _a_stop_if(self, p: dict[str, Any], run: WorkflowRun) -> Any:
        if evaluate(p.get("condition"), run.data):
            run.stopped = True
        return run.stopped


__all__ = ["ACTION_TYPES", "WorkflowDef", "WorkflowEngine", "WorkflowRun", "WorkflowServices", "render"]
