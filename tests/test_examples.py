from __future__ import annotations

import py_compile
import runpy
from pathlib import Path

import pytest

from instax.workflows import WorkflowEngine
from tests.helpers import make_bot

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@pytest.mark.parametrize("path", sorted(EXAMPLES.rglob("*.py")), ids=lambda p: p.name)
def test_examples_compile(path):
    py_compile.compile(str(path), doraise=True)


def test_offline_demo_runs(capsys):
    import asyncio

    ns = runpy.run_path(str(EXAMPLES / "offline_demo.py"), run_name="demo")
    asyncio.run(ns["main"]())
    out = capsys.readouterr().out
    assert "@demo_account" in out and "executed" in out


def test_example_workflows_are_valid():
    engine = WorkflowEngine()
    loaded = engine.load_file(EXAMPLES / "workflows" / "dm_keywords.yaml")
    assert [w.name for w in loaded] == ["price-question", "publish-alert"]


async def test_example_plugin(tmp_path):
    fake, bot = make_bot(tmp_path)
    await bot.plugins.install(str(EXAMPLES / "plugins" / "hello_world"), approve=True)
    await bot.plugins.enable("hello_world")
    await bot.start()
    await bot.emit("message", object())
    ctx = await bot.invoke("hello Sara")
    assert ctx.replies == ["Hello Sara! DMs seen: 1"]
    assert await bot.tasks.run("hello_world.report") == 1
    await bot.stop()


def test_explore_viewer_offline(tmp_path, monkeypatch, capsys):
    import asyncio

    monkeypatch.chdir(tmp_path)
    ns = runpy.run_path(str(EXAMPLES / "explore_viewer.py"), run_name="explore")
    assert asyncio.run(ns["main"](["--offline", "--comments", "5"])) == 0
    out = capsys.readouterr().out
    assert "@nasa" in out and "Is this from Webb?" in out and "@natgeo" in out
    log = next((tmp_path / "logs").glob("explore-*.jsonl")).read_text(encoding="utf-8").splitlines()
    assert len(log) == 3
    import json

    first = json.loads(log[0])
    assert first["media"]["owner_username"] == "nasa" and len(first["comments"]) == 3


def test_explore_viewer_rejects_short_watch():
    import asyncio

    ns = runpy.run_path(str(EXAMPLES / "explore_viewer.py"), run_name="explore")
    with pytest.raises(SystemExit):
        asyncio.run(ns["main"](["--offline", "--watch", "1"]))
