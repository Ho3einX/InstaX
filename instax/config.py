"""YAML configuration, validated with pydantic.

Secrets never live in the config file. Credentials come from environment
variables (``INSTAX_USERNAME``, ``INSTAX_PASSWORD``, ``INSTAX_TOTP_SEED``) or,
optionally, the OS keyring. :func:`load_config` rejects any file that contains
something that looks like a password, token or session cookie. A key ending in
``_env`` is allowed because it only names the environment variable to read.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from instax.exceptions import ConfigError

SECRET_KEY_PATTERN = re.compile(
    r"(pass(word|wd)?|secret|token|api[_-]?key|totp|session_?id|cookie|authorization|private[_-]?key)",
    re.IGNORECASE,
)
# Keys that look sensitive but only point at something (env var names, file paths).
SAFE_KEY_SUFFIXES = ("_env", "_file", "_path", "_dir")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DMPollingConfig(_Model):
    enabled: bool = True
    interval: float = Field(60.0, ge=15.0, description="Seconds between inbox polls (minimum 15).")
    thread_amount: int = Field(20, ge=1, le=100)
    message_amount: int = Field(10, ge=1, le=50)


class AccountProfileConfig(_Model):
    """A named Instagram account. Credentials are read from ``<env_prefix>USERNAME`` etc."""

    session_file: str
    env_prefix: str = "INSTAX_"
    proxy_env: str | None = None


class InstagramConfig(_Model):
    profile: str = "default"
    session_file: str = "data/sessions/default.json"
    env_prefix: str = "INSTAX_"
    accounts: dict[str, AccountProfileConfig] = Field(default_factory=dict)
    min_request_delay: float = Field(2.0, ge=0.0, description="Minimum seconds between two requests.")
    request_timeout: float = Field(60.0, gt=0)
    max_retries: int = Field(2, ge=0, le=5)
    rate_limit_cooldown: float = Field(300.0, ge=30.0)
    action_block_cooldown: float = Field(3600.0, ge=300.0)
    executor_workers: int = Field(2, ge=1, le=16)
    auto_relogin: bool = True
    dry_run: bool = False
    locale: str | None = None
    timezone_offset: int | None = None
    proxy_env: str | None = None
    dm_polling: DMPollingConfig = Field(default_factory=DMPollingConfig)

    def profile_config(self, name: str | None = None) -> AccountProfileConfig:
        name = name or self.profile
        if name in self.accounts:
            return self.accounts[name]
        if name == self.profile:
            return AccountProfileConfig(
                session_file=self.session_file, env_prefix=self.env_prefix, proxy_env=self.proxy_env
            )
        raise ConfigError(f"Unknown account profile {name!r}. Known: {sorted(self.accounts) or [self.profile]}")


def _check_timezone(value: str | None) -> str | None:
    if value is None:
        return None
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone {value!r}") from exc
    return value


class BotConfig(_Model):
    name: str = "instax-bot"
    timezone: str | None = Field(
        None, description="Default IANA timezone of the bot; used by the scheduler unless scheduler.timezone is set."
    )
    prefix: str = "!"
    data_dir: str = "data"
    workers: int = Field(4, ge=1, le=64)
    command_access: Literal["owners", "anyone"] = "owners"
    owners: list[str] = Field(default_factory=list, description="Usernames allowed to run DM commands.")
    case_insensitive: bool = True
    shutdown_timeout: float = Field(20.0, gt=0)

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, value: str | None) -> str | None:
        return _check_timezone(value)


class StorageConfig(_Model):
    backend: Literal["sqlite", "postgres"] = "sqlite"
    path: str = "data/instax.db"
    dsn_env: str = "INSTAX_POSTGRES_DSN"


class SchedulerConfig(_Model):
    enabled: bool = True
    timezone: str = "UTC"
    poll_interval: float = Field(1.0, gt=0, le=60)
    max_workers: int = Field(4, ge=1, le=64)
    misfire_grace_seconds: float = Field(3600.0, ge=0)
    lock_timeout_seconds: float = Field(3600.0, ge=10)
    storage: StorageConfig = Field(default_factory=StorageConfig)

    @field_validator("storage", mode="before")
    @classmethod
    def _storage_shorthand(cls, value: Any) -> Any:
        """Allow ``storage: sqlite`` / ``storage: postgres`` as a shorthand for ``storage: {backend: ...}``."""
        if isinstance(value, str):
            return {"backend": value}
        return value

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, value: str) -> str:
        return _check_timezone(value) or "UTC"


class PluginsConfig(_Model):
    directory: str = "plugins"
    state_file: str = "data/plugins.json"
    enabled: list[str] = Field(default_factory=list)
    auto_load: bool = Field(
        True, description="Load enabled (and approved) plugins when the bot starts. False: load only on enable()."
    )
    trust_builtin: bool = Field(True, description="Built-in plugins ship with InstaX and are pre-approved.")
    config: dict[str, dict[str, Any]] = Field(default_factory=dict)


class LoggingConfig(_Model):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    format: Literal["text", "json"] = "text"
    file: str | None = "logs/instax.log"
    audit_file: str = "logs/audit.jsonl"


class InstaXConfig(_Model):
    bot: BotConfig = Field(default_factory=BotConfig)
    instagram: InstagramConfig = Field(default_factory=InstagramConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    plugins: PluginsConfig = Field(default_factory=PluginsConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    base_dir: Path = Field(default_factory=Path.cwd, exclude=True)

    @model_validator(mode="after")
    def _inherit_timezone(self) -> InstaXConfig:
        # bot.timezone is the default for the scheduler unless scheduler.timezone was given explicitly.
        if self.bot.timezone and "timezone" not in self.scheduler.model_fields_set:
            self.scheduler.timezone = self.bot.timezone
        return self

    @property
    def timezone(self) -> str:
        """The effective timezone (scheduler.timezone, which defaults to bot.timezone, then UTC)."""
        return self.scheduler.timezone

    def resolve(self, path: str | os.PathLike[str]) -> Path:
        """Resolve a config path relative to the directory of the config file."""
        p = Path(path).expanduser()
        return p if p.is_absolute() else (self.base_dir / p)

    def profile_path(self, path: str | os.PathLike[str], profile: str | None = None) -> Path:
        """Resolve a shared state path for one account profile.

        The default profile uses the path as configured. Other profiles get the profile name
        inserted before the suffix (``data/instax.db`` -> ``data/instax.brand.db``) so several
        bots in one process never share a job store or plugin state file.
        """
        resolved = self.resolve(path)
        if not profile or profile == self.instagram.profile:
            return resolved
        return resolved.with_name(f"{resolved.stem}.{profile}{resolved.suffix}")

    def to_yaml(self) -> str:
        data = self.model_dump(mode="json", exclude={"base_dir"})
        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def find_secrets(data: Any, path: str = "") -> list[str]:
    """Return dotted paths of values that look like inline secrets."""
    found: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            key_s = str(key)
            sub = f"{path}.{key_s}" if path else key_s
            sensitive = SECRET_KEY_PATTERN.search(key_s) and not key_s.lower().endswith(SAFE_KEY_SUFFIXES)
            if sensitive and value not in (None, "", [], {}) and not isinstance(value, (dict, bool)):
                found.append(sub)
            found.extend(find_secrets(value, sub))
    elif isinstance(data, list):
        for i, item in enumerate(data):
            found.extend(find_secrets(item, f"{path}[{i}]"))
    return found


def config_from_dict(data: dict[str, Any] | None, base_dir: Path | None = None) -> InstaXConfig:
    data = dict(data or {})
    secrets = find_secrets(data)
    if secrets:
        raise ConfigError(
            "Refusing config with inline secrets at: "
            + ", ".join(secrets)
            + ". Put credentials in environment variables (INSTAX_USERNAME, INSTAX_PASSWORD, "
            "INSTAX_TOTP_SEED) and reference other secrets with a *_env key.",
            paths=secrets,
        )
    try:
        cfg = InstaXConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration:\n{exc}") from exc
    if base_dir is not None:
        cfg.base_dir = base_dir
    return cfg


def load_config(path: str | os.PathLike[str] | None = None) -> InstaXConfig:
    """Load and validate a YAML config. ``None`` looks for ``$INSTAX_CONFIG`` then ``./instax.yaml``."""
    if path is None:
        env = os.environ.get("INSTAX_CONFIG")
        path = env if env else "instax.yaml"
        if not Path(path).exists():
            return InstaXConfig()
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"Config file not found: {p}")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Config file {p} is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"Config file {p} must contain a mapping at the top level")
    return config_from_dict(raw, base_dir=p.resolve().parent)
