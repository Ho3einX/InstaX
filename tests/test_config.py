from __future__ import annotations

import pytest

from instax.config import config_from_dict, find_secrets, load_config
from instax.exceptions import ConfigError


def test_defaults_are_valid():
    cfg = config_from_dict({})
    assert cfg.bot.prefix == "!"
    assert cfg.scheduler.storage.backend == "sqlite"
    assert cfg.instagram.dm_polling.interval >= 15


@pytest.mark.parametrize(
    "data",
    [
        {"instagram": {"password": "hunter2"}},
        {"notifications": {"telegram": {"bot_token": "123:abc"}}},
        {"plugins": {"config": {"notifications": {"api_key": "x"}}}},
        {"plugins": {"config": {"x": {"items": [{"sessionid": "abc"}]}}}},
    ],
)
def test_inline_secrets_rejected(data):
    assert find_secrets(data)
    with pytest.raises(ConfigError, match="inline secrets"):
        config_from_dict(data)


def test_env_references_allowed():
    data = {"plugins": {"config": {"notifications": {"telegram_token_env": "TG_TOKEN"}}}}
    assert find_secrets(data) == []
    cfg = config_from_dict(data)
    assert cfg.plugins.config["notifications"]["telegram_token_env"] == "TG_TOKEN"


def test_unknown_keys_rejected():
    with pytest.raises(ConfigError):
        config_from_dict({"bot": {"nope": 1}})


def test_bad_timezone():
    with pytest.raises(ConfigError):
        config_from_dict({"scheduler": {"timezone": "Mars/Olympus"}})


def test_load_yaml_and_resolve(tmp_path):
    p = tmp_path / "instax.yaml"
    p.write_text("bot:\n  name: demo\nscheduler:\n  timezone: Asia/Tehran\n")
    cfg = load_config(p)
    assert cfg.bot.name == "demo"
    assert cfg.resolve("data/x.db") == tmp_path / "data/x.db"
    assert "demo" in cfg.to_yaml()


def test_profiles():
    cfg = config_from_dict(
        {"instagram": {"accounts": {"brand": {"session_file": "data/brand.json", "env_prefix": "BRAND_"}}}}
    )
    assert cfg.instagram.profile_config("brand").env_prefix == "BRAND_"
    assert cfg.instagram.profile_config().session_file.endswith("default.json")
    with pytest.raises(ConfigError):
        cfg.instagram.profile_config("missing")
