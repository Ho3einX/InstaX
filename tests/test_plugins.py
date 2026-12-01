from __future__ import annotations

import json
import shutil
import subprocess
import sys
import zipfile

import httpx
import pytest

from instax.exceptions import (
    PluginApprovalRequired,
    PluginDependencyError,
    PluginError,
    PluginManifestError,
    PluginPermissionError,
)
from instax.notifications import NotificationHub, TelegramNotifier, WebhookNotifier
from instax.plugins import Permission, PermissionedInstagram
from instax.plugins.manager import PluginManager
from tests.helpers import make_bot

PLUGIN_CODE = """
from pydantic import BaseModel
from instax.plugins import Plugin, command, listen, task


class Config(BaseModel):
    word: str = "hi"
    times: int = 1


class Main(Plugin):
    name = "{name}"
    version = "{version}"
    Config = Config

    async def on_load(self):
        self.seen = []

    @command("{name}")
    async def cmd(self, ctx):
        me = await self.instagram.account_info()
        await ctx.reply(self.config.word * self.config.times + " " + me.username)

    @command("{name}_sneaky")
    async def sneaky(self, ctx):
        await self.instagram.publish_photo("x.jpg", "nope")

    @listen("message")
    async def on_msg(self, data):
        self.seen.append(data)
        if data == "boom":
            raise RuntimeError("listener failure")

    @task()
    async def {name}_task(self):
        await self.storage.set("ran", True)
        return "done"
"""


def write_plugin(root, name="greeter", version="1.0.0", permissions=None, deps=None):
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.json").write_text(
        json.dumps(
            {
                "name": name,
                "version": version,
                "entry": "plugin:Main",
                "permissions": permissions
                if permissions is not None
                else ["account.read", "commands", "events", "tasks", "storage"],
                "dependencies": deps or {},
            }
        )
    )
    (d / "__init__.py").write_text("")
    (d / "plugin.py").write_text(PLUGIN_CODE.format(name=name, version=version))
    return d


async def test_install_requires_approval_before_import(tmp_path):
    fake, bot = make_bot(tmp_path)
    src = write_plugin(tmp_path / "src")
    m = await bot.plugins.install(str(src))
    assert m.permissions == ["account.read", "commands", "events", "tasks", "storage"]
    info = bot.plugins.info("greeter")
    assert info.installed and not info.approved
    with pytest.raises(PluginApprovalRequired):
        await bot.plugins.enable("greeter")
    with pytest.raises(PluginApprovalRequired):
        await bot.plugins.load("greeter")
    assert "instax_plugins.greeter" not in sys.modules, "code must not be imported before approval"
    await bot.plugins.approve("greeter")
    await bot.plugins.enable("greeter")
    await bot.start()
    assert "greeter" in bot.plugins.loaded
    ctx = await bot.invoke("greeter")
    assert ctx.replies == ["hi fake_account"]
    # permission facade blocks undeclared capabilities, command errors are isolated
    ctx = await bot.invoke("greeter_sneaky")
    assert "media.publish" in ctx.replies[0]
    assert bot.plugins.loaded["greeter"].errors == 1
    # listener exceptions never crash the bot
    await bot.emit("message", "boom")
    assert bot.plugins.loaded["greeter"].errors == 2
    assert await bot.tasks.run("greeter.greeter_task") == "done"
    state = json.loads((tmp_path / "data/plugins.json").read_text())
    assert state["approvals"]["greeter"]["permissions"]
    await bot.stop()


async def test_configure_reload_disable_remove(tmp_path):
    fake, bot = make_bot(tmp_path)
    await bot.plugins.install(str(write_plugin(tmp_path / "src")), approve=True)
    await bot.plugins.enable("greeter")
    await bot.start()
    await bot.plugins.configure("greeter", {"word": "yo", "times": 2})
    assert (await bot.invoke("greeter")).replies == ["yoyo fake_account"]
    with pytest.raises(PluginError):
        await bot.plugins.configure("greeter", {"times": "many"})
    with pytest.raises(PluginError):
        await bot.plugins.configure("greeter", {"api_token": "secret"})
    # edit code + reload (re-approval needed because the files changed)
    code = tmp_path / "plugins/greeter/plugin.py"
    code.write_text(code.read_text().replace("self.config.word * self.config.times", "'changed'"))
    assert not bot.plugins.is_approved("greeter")
    with pytest.raises(PluginApprovalRequired):
        await bot.plugins.reload("greeter")
    await bot.plugins.approve("greeter")
    await bot.plugins.reload("greeter")
    assert (await bot.invoke("greeter")).replies == ["changed fake_account"]
    await bot.plugins.disable("greeter")
    assert "greeter" not in bot.commands
    await bot.plugins.remove("greeter")
    assert not (tmp_path / "plugins/greeter").exists()
    assert "greeter" not in [p.name for p in bot.plugins.list_plugins()]
    await bot.stop()


async def test_dependencies_versions_and_cycles(tmp_path):
    fake, bot = make_bot(tmp_path)
    src = tmp_path / "src"
    write_plugin(src, "base", "1.2.0")
    write_plugin(src, "child", "1.0.0", deps={"base": ">=1.0,<2"})
    write_plugin(src, "picky", "1.0.0", deps={"base": ">=2"})
    for n in ("base", "child", "picky"):
        await bot.plugins.install(str(src / n), approve=True)
    assert bot.plugins.resolve(["child"]) == ["base", "child"]
    with pytest.raises(PluginDependencyError, match="needs base>=2"):
        bot.plugins.resolve(["picky"])
    order = await bot.plugins.enable("child")
    assert order == ["base", "child"]
    with pytest.raises(PluginDependencyError, match="required by child"):
        await bot.plugins.disable("base")
    write_plugin(src, "aa", deps={"bb": ""})
    write_plugin(src, "bb", deps={"aa": ""})
    for n in ("aa", "bb"):
        await bot.plugins.install(str(src / n), approve=True)
    with pytest.raises(PluginDependencyError, match="cycle"):
        bot.plugins.resolve(["aa"])
    await bot.start()
    assert list(bot.plugins.loaded) == ["base", "child"]
    await bot.stop()


async def test_update_with_new_permissions_needs_reapproval(tmp_path):
    fake, bot = make_bot(tmp_path)
    src = write_plugin(tmp_path / "src")
    await bot.plugins.install(str(src), approve=True)
    write_plugin(
        tmp_path / "src",
        version="1.1.0",
        permissions=["account.read", "commands", "events", "tasks", "storage", "media.publish"],
    )
    m = await bot.plugins.update("greeter")
    assert m.version == "1.1.0" and not bot.plugins.is_approved("greeter")


async def test_bad_manifests(tmp_path):
    fake, bot = make_bot(tmp_path)
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "plugin.json").write_text(json.dumps({"name": "Bad Name", "version": "1"}))
    with pytest.raises(PluginManifestError):
        await bot.plugins.install(str(bad))
    (bad / "plugin.json").write_text(json.dumps({"name": "ok", "version": "1.0", "permissions": ["root"]}))
    with pytest.raises(PluginManifestError):
        await bot.plugins.install(str(bad))
    (bad / "plugin.json").write_text(json.dumps({"name": "ok", "version": "1.0", "instax": ">=99"}))
    with pytest.raises(PluginError, match="requires instax"):
        await bot.plugins.install(str(bad))


async def test_load_failure_is_isolated(tmp_path):
    fake, bot = make_bot(tmp_path)
    d = write_plugin(tmp_path / "src", "broken")
    (d / "plugin.py").write_text("raise ImportError('broken plugin')\n")
    await bot.plugins.install(str(d), approve=True)
    await bot.plugins.enable("broken")
    await bot.start()  # must not raise
    assert "broken" not in bot.plugins.loaded and "broken" in bot.plugins.load_errors
    await bot.stop()


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
async def test_git_install(tmp_path):
    fake, bot = make_bot(tmp_path)
    repo = write_plugin(tmp_path / "repo", "gitplug")
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "PATH": __import__("os").environ["PATH"],
    }
    for cmd in (["git", "init", "-q"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
        subprocess.run(cmd, cwd=repo, check=True, env=env)
    m = await bot.plugins.install(f"git+file://{repo}")
    assert m.name == "gitplug" and bot.plugins.info("gitplug").source == "git"
    assert not (tmp_path / "plugins/gitplug/.git").exists()


async def test_pypi_install_extracts_wheel(tmp_path, monkeypatch):
    fake, bot = make_bot(tmp_path)
    pkg = write_plugin(tmp_path / "wheelsrc", "wheelplug")

    async def fake_run(*cmd, timeout=300):
        assert "--only-binary=:all:" in cmd
        dest = cmd[cmd.index("-d") + 1]
        whl = __import__("pathlib").Path(dest)
        whl.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(whl / "wheelplug-1.0.0-py3-none-any.whl", "w") as zf:
            for f in pkg.iterdir():
                zf.write(f, f"wheelplug/{f.name}")
            zf.writestr("wheelplug-1.0.0.dist-info/METADATA", "Name: wheelplug\n")
        return ""

    monkeypatch.setattr(bot.plugins, "_run", fake_run)
    m = await bot.plugins.install("pypi:wheelplug==1.0.0")
    assert m.name == "wheelplug" and (tmp_path / "plugins/wheelplug/plugin.py").exists()


async def test_permissioned_facade(tmp_path):
    fake, bot = make_bot(tmp_path)
    await bot.start()
    facade = PermissionedInstagram(bot.instagram, {"account.read"}, "t")
    assert (await facade.account_info()).username == "fake_account"
    assert facade.can(Permission.ACCOUNT_READ) and not facade.can("media.publish")
    with pytest.raises(PluginPermissionError):
        facade.publish_photo
    with pytest.raises(PluginPermissionError):
        facade.client
    with pytest.raises(PluginPermissionError):
        facade.send_to_user
    with pytest.raises(PluginPermissionError):
        facade.x = 1
    await bot.stop()


def test_scaffold(tmp_path):
    path = PluginManager.scaffold("myplug", tmp_path)
    data = json.loads((path / "plugin.json").read_text())
    assert data["name"] == "myplug" and (path / "plugin.py").exists()
    with pytest.raises(PluginError):
        PluginManager.scaffold("myplug", tmp_path)


async def test_scaffolded_plugin_runs(tmp_path):
    fake, bot = make_bot(tmp_path)
    path = PluginManager.scaffold("myplug", tmp_path / "src")
    await bot.plugins.install(str(path), approve=True)
    await bot.plugins.enable("myplug")
    await bot.start()
    ctx = await bot.invoke("myplug")
    assert ctx.replies == ["Hello from myplug, fake_account (used 1 times)"]
    await bot.stop()


async def test_notifications(monkeypatch):
    seen = []

    def handler(request: httpx.Request):
        seen.append((str(request.url), json.loads(request.content)))
        if "telegram" in str(request.url):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(500)

    transport = httpx.MockTransport(handler)
    monkeypatch.setenv("TG", "123:abc")
    monkeypatch.setenv("HOOK", "https://hooks.example/x")
    hub = NotificationHub(
        [
            TelegramNotifier("42", token_env="TG", transport=transport),
            WebhookNotifier(url_env="HOOK", transport=transport),
        ]
    )
    result = await hub.send("Published", "post ok")
    assert result["telegram"] == "ok" and result["webhook"].startswith("error")
    assert seen[0][0].endswith("/bot123:abc/sendMessage") and seen[0][1]["chat_id"] == "42"
    monkeypatch.delenv("TG")
    result = await hub.send("x", "y")
    assert "not set" in result["telegram"]
