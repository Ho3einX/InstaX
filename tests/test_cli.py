from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from instax.cli import main as cli_main
from instax.cli.main import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def wide_console():
    cli_main.console.width = 250
    cli_main.err.width = 250


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("INSTAX_CONFIG", raising=False)
    result = runner.invoke(app, ["init", "demo", "-y"])
    assert result.exit_code == 0, result.output
    monkeypatch.chdir(tmp_path / "demo")
    return tmp_path / "demo"


def test_help_and_version():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("init", "start", "stop", "status", "plugin", "schedule", "logs", "doctor", "review", "run"):
        assert cmd in result.output
    assert "instax 0.1.0" in runner.invoke(app, ["version"]).output


def test_init_creates_safe_project(project):
    cfg = (project / "instax.yaml").read_text()
    assert "password:" not in cfg.lower()
    assert (project / "bot.py").exists() and (project / "workflows").is_dir()
    assert oct((project / "data").stat().st_mode & 0o777) == "0o700"
    assert runner.invoke(app, ["init", "."]).exit_code == 1  # refuses to overwrite


def test_doctor(project, monkeypatch):
    monkeypatch.delenv("INSTAX_USERNAME", raising=False)
    monkeypatch.delenv("INSTAX_PASSWORD", raising=False)
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1 and "cannot log in" in result.output
    monkeypatch.setenv("INSTAX_USERNAME", "u")
    monkeypatch.setenv("INSTAX_PASSWORD", "p")
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "no inline secrets" in result.output


def test_doctor_rejects_secret_config(project):
    (project / "instax.yaml").write_text("instagram:\n  password: hunter2\n")
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1 and "inline secrets" in result.output


def test_plugins_cli(project, tmp_path):
    out = runner.invoke(app, ["plugin", "list"]).output
    assert "analytics" in out and "daily_publisher" in out
    result = runner.invoke(app, ["plugin", "enable", "backup", "-y"])
    assert result.exit_code == 0 and "analytics, backup" in result.output
    state = json.loads((project / "data/plugins.json").read_text())
    assert state["enabled"] == ["analytics", "backup"]
    result = runner.invoke(app, ["plugin", "configure", "analytics", "media_amount=10"])
    assert result.exit_code == 0
    result = runner.invoke(app, ["plugin", "configure", "analytics", "api_token=x"])
    assert result.exit_code == 1
    result = runner.invoke(app, ["plugin", "create", "myplug", "--directory", str(tmp_path / "src")])
    assert result.exit_code == 0
    result = runner.invoke(app, ["plugin", "install", str(tmp_path / "src/myplug")], input="n\n")
    assert result.exit_code == 0 and "Not approved" in result.output
    result = runner.invoke(app, ["plugin", "enable", "myplug"], input="y\n")
    assert result.exit_code == 0 and "Enabled: myplug" in result.output
    assert runner.invoke(app, ["plugin", "disable", "analytics"]).exit_code == 1  # backup depends on it
    assert runner.invoke(app, ["plugin", "remove", "myplug"]).exit_code == 0


def test_schedule_cli(project):
    r = runner.invoke(app, ["schedule", "add", "publish_daily_post", "--daily", "18:00", "--name", "daily"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["schedule", "add", "x", "--cron", "*/5 * * * *", "--priority", "3"])
    assert r.exit_code == 0
    assert runner.invoke(app, ["schedule", "add", "x", "--cron", "bad"]).exit_code == 1
    assert runner.invoke(app, ["schedule", "add", "x"]).exit_code == 1
    out = runner.invoke(app, ["schedule", "list"]).output
    assert "daily" in out and "publish_daily_post" in out
    assert runner.invoke(app, ["schedule", "pause", "daily"]).exit_code == 0
    assert "paused" in runner.invoke(app, ["schedule", "list"]).output
    assert runner.invoke(app, ["schedule", "remove", "daily"]).exit_code == 0
    assert runner.invoke(app, ["schedule", "remove", "nope"]).exit_code == 1


def test_status_review_logs_run(project):
    out = runner.invoke(app, ["status"]).output
    assert "Running" in out and "no" in out
    assert runner.invoke(app, ["review", "list"]).exit_code == 0
    r = runner.invoke(app, ["run", "help", "--offline"])
    assert r.exit_code == 0, r.output
    assert "profile" in r.output and "approve" in r.output
    assert runner.invoke(app, ["logs", "--audit"]).exit_code in (0, 1)
    assert runner.invoke(app, ["stop"]).output.startswith("Bot is not running")
