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
