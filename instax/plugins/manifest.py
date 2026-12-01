"""Static plugin manifests (``plugin.json``), read without importing any plugin code."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from instax.exceptions import PluginManifestError, PluginPermissionError
from instax.plugins.permissions import normalize_permissions

MANIFEST_NAME = "plugin.json"
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,48}$")


class PluginManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    version: str
    description: str = ""
    author: str = ""
    license: str = ""
    entry: str = Field("plugin:Plugin", description="module:Class relative to the plugin package")
    instax: str = Field(">=0.1", description="Compatible InstaX versions (PEP 440 specifier)")
    dependencies: dict[str, str] = Field(default_factory=dict, description="other plugins: name -> specifier")
    python_requires: list[str] = Field(default_factory=list, description="pip requirements installed on approval")
    permissions: list[str] = Field(default_factory=list)
    homepage: str = ""

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError("plugin names are lowercase letters, digits and underscores (2-49 chars)")
        return v

    @field_validator("version")
    @classmethod
    def _version(cls, v: str) -> str:
        try:
            Version(v)
        except InvalidVersion as exc:
            raise ValueError(f"invalid version {v!r}") from exc
        return v

    @field_validator("instax")
    @classmethod
    def _spec(cls, v: str) -> str:
        try:
            SpecifierSet(v)
        except InvalidSpecifier as exc:
            raise ValueError(f"invalid specifier {v!r}") from exc
        return v

    @field_validator("dependencies")
    @classmethod
    def _deps(cls, v: dict[str, str]) -> dict[str, str]:
        for name, spec in v.items():
            try:
                SpecifierSet(spec or "")
            except InvalidSpecifier as exc:
                raise ValueError(f"invalid specifier for dependency {name!r}: {spec!r}") from exc
        return v

    @field_validator("permissions")
    @classmethod
    def _perms(cls, v: list[str]) -> list[str]:
        try:
            return normalize_permissions(v)
        except PluginPermissionError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("entry")
    @classmethod
    def _entry(cls, v: str) -> str:
        module, _, attr = v.partition(":")
        if not module or not attr or not all(p.isidentifier() for p in module.split(".")) or not attr.isidentifier():
            raise ValueError("entry must look like 'module:ClassName'")
        return v

    @property
    def parsed_version(self) -> Version:
        return Version(self.version)

    def compatible_with_instax(self, version: str) -> bool:
        return Version(version) in SpecifierSet(self.instax)


def read_manifest(directory: str | os.PathLike[str]) -> PluginManifest:
    path = Path(directory) / MANIFEST_NAME
    if not path.exists():
        raise PluginManifestError(f"no {MANIFEST_NAME} in {directory}")
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PluginManifestError(f"cannot read {path}: {exc}") from exc
    try:
        return PluginManifest.model_validate(data)
    except ValidationError as exc:
        raise PluginManifestError(f"invalid manifest {path}:\n{exc}") from exc


def directory_digest(directory: str | os.PathLike[str]) -> str:
    """SHA-256 over all regular files (path + content), ignoring caches. Detects code changes."""
    root = Path(directory)
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if not p.is_file() or "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo"):
            continue
        h.update(str(p.relative_to(root)).encode())
        h.update(p.read_bytes())
    return h.hexdigest()
