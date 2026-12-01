"""Plugin manager: install, approve, enable, load, reload, update, configure and remove plugins.

Security model
--------------
* Installing only *copies* files and reads the static ``plugin.json``. No plugin
  code is imported, and no plugin requirement is pip-installed, until the user
  approves the declared permissions. The approval (permissions, version and a
  digest of the plugin files) is stored in the plugin state file.
* If a plugin's version or permissions change (update), it must be approved again.
  If its files change without a version bump, loading is refused until re-approved.
* PyPI installs use ``pip download --only-binary=:all:`` so no ``setup.py`` runs.
* At runtime a plugin receives only the capabilities it was granted.
* Python plugins are NOT sandboxed: approved plugin code runs with the same OS
  privileges as the bot. Approve only code you trust.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import importlib
import importlib.util
import inspect
import shutil
import sys
import tempfile
import time
import types
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from packaging.specifiers import SpecifierSet
from packaging.version import Version
from pydantic import BaseModel, ValidationError

from instax._version import __version__ as INSTAX_VERSION
from instax.exceptions import (
    CommandError,
    PluginApprovalRequired,
    PluginDependencyError,
    PluginError,
    PluginManifestError,
    PluginNotFoundError,
    PluginPermissionError,
)
from instax.logging import get_logger
from instax.plugins.manifest import MANIFEST_NAME, PluginManifest, directory_digest, read_manifest
from instax.plugins.permissions import DESCRIPTIONS, Permission, PermissionedInstagram
from instax.plugins.sdk import Plugin, PluginContext
from instax.storage import KeyValueStore, RecordStore
from instax.utils.fs import read_json, secure_write_json

if TYPE_CHECKING:
    from instax.bot import Bot

THIRD_PARTY_PACKAGE = "instax_plugins"


@dataclass
class PluginInfo:
    name: str
    version: str
    description: str
    source: str
    path: str
    builtin: bool
    installed: bool
    enabled: bool
    approved: bool
    loaded: bool
    permissions: list[str]
    dependencies: dict[str, str]
    errors: int = 0
    load_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class PluginManager:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        cfg = bot.config.plugins
        self.config = cfg
        self.directory = bot.config.resolve(cfg.directory)
        self.state_path = bot.config.profile_path(cfg.state_file, bot.profile)
        self.builtin_dir = Path(importlib.import_module("instax.builtin_plugins").__file__ or "").parent
        self.log = get_logger("plugins")
        self.loaded: dict[str, Plugin] = {}
        # Plugins defined in the user's own code and registered with ``register()`` (no plugin.json).
        self.inline: dict[str, type[Plugin]] = {}
        self.load_errors: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self.state = self._read_state()
        for name in cfg.enabled:
            if name not in self.state["enabled"]:
                self.state["enabled"].append(name)

    # ------------------------------------------------------------------ state
    def _read_state(self) -> dict[str, Any]:
        data = read_json(self.state_path, default=None) or {}
        data.setdefault("installed", {})
        data.setdefault("enabled", [])
        data.setdefault("approvals", {})
        data.setdefault("config", {})
        return data

    def _save(self) -> None:
        secure_write_json(self.state_path, self.state)

    # ------------------------------------------------------------------ discovery
    def builtin_names(self) -> list[str]:
        if not self.builtin_dir.exists():
            return []
        return sorted(p.name for p in self.builtin_dir.iterdir() if (p / MANIFEST_NAME).exists())

    def is_builtin(self, name: str) -> bool:
        return (self.builtin_dir / name / MANIFEST_NAME).exists()

    def is_inline(self, name: str) -> bool:
        return name in self.inline

    def plugin_path(self, name: str) -> Path:
        if self.is_builtin(name) and self.state["installed"].get(name, {}).get("source", "builtin") == "builtin":
            return self.builtin_dir / name
        return self.directory / name

    def known(self) -> list[str]:
        return sorted(set(self.builtin_names()) | set(self.state["installed"]) | set(self.inline))

    @staticmethod
    def manifest_from_class(cls: type[Plugin]) -> PluginManifest:
        """Build a manifest from a Plugin subclass's class attributes (for plugins registered in code)."""
        try:
            return PluginManifest(
                name=cls.name,
                version=cls.version,
                description=cls.description,
                author=cls.author,
                entry=f"inline:{cls.__name__}",
                dependencies=dict(cls.dependencies),
                permissions=list(cls.permissions),
            )
        except ValidationError as exc:
            raise PluginManifestError(f"plugin class {cls.__qualname__} has invalid metadata: {exc}") from exc

    def manifest(self, name: str) -> PluginManifest:
        if name in self.inline:
            return self.manifest_from_class(self.inline[name])
        path = self.plugin_path(name)
        if not (path / MANIFEST_NAME).exists():
            raise PluginNotFoundError(f"plugin {name!r} is not installed")
        m = read_manifest(path)
        if m.name != name:
            raise PluginManifestError(f"manifest name {m.name!r} does not match directory {name!r}")
        return m

    def is_installed(self, name: str) -> bool:
        return self.is_builtin(name) or name in self.state["installed"] or name in self.inline

    def _digest(self, name: str) -> str:
        if name in self.inline:
            cls = self.inline[name]
            try:
                source = inspect.getsource(cls)
            except (OSError, TypeError):
                source = f"{cls.__module__}.{cls.__qualname__}"
            return "inline:" + hashlib.sha256(source.encode("utf-8")).hexdigest()
        return directory_digest(self.plugin_path(name))

    def is_approved(self, name: str) -> bool:
        if self.is_builtin(name) and self.config.trust_builtin and name not in self.state["installed"]:
            return True
        approval = self.state["approvals"].get(name)
        if not approval:
            return False
        try:
            m = self.manifest(name)
        except PluginError:
            return False
        if approval.get("version") != m.version or sorted(approval.get("permissions", [])) != sorted(m.permissions):
            return False
        if name in self.inline or not self.is_builtin(name) or name in self.state["installed"]:
            return bool(approval.get("digest") == self._digest(name))
        return True

    def granted_permissions(self, name: str) -> set[str]:
        if not self.is_approved(name):
            return set()
        return set(self.manifest(name).permissions)

    def info(self, name: str) -> PluginInfo:
        m = self.manifest(name)
        inst = self.state["installed"].get(name, {})
        return PluginInfo(
            name=name,
            version=m.version,
            description=m.description,
            source=inst.get("source", "inline" if name in self.inline else "builtin" if self.is_builtin(name) else "?"),
            path="<code>" if name in self.inline else str(self.plugin_path(name)),
            builtin=self.is_builtin(name),
            installed=self.is_installed(name),
            enabled=name in self.state["enabled"],
            approved=self.is_approved(name),
            loaded=name in self.loaded,
            permissions=list(m.permissions),
            dependencies=dict(m.dependencies),
            errors=self.loaded[name].errors if name in self.loaded else 0,
            load_error=self.load_errors.get(name),
        )

    def list_plugins(self) -> list[PluginInfo]:
        out = []
        for name in self.known():
            try:
                out.append(self.info(name))
            except PluginError as exc:
                self.log.warning("skipping broken plugin %s: %s", name, exc)
        return out

    @staticmethod
    def describe_permissions(perms: list[str]) -> list[tuple[str, str]]:
        return [(p, DESCRIPTIONS.get(p, "")) for p in perms]

    # ------------------------------------------------------------------ install / approve / remove
    def register(
        self, cls: type[Plugin], *, approve: bool = False, enable: bool = False, by: str = "code"
    ) -> PluginManifest:
        """Register a Plugin subclass defined in your own code (no plugin.json needed).

        Metadata comes from the class (``name``, ``version``, ``permissions``, ``dependencies``).
        Like any plugin it is not loaded until its permissions are approved: pass ``approve=True``
        (you are approving the permissions it declares) or call ``approve()`` later. ``enable=True``
        also marks it enabled for this run so it loads when the bot starts.
        """
        if not (inspect.isclass(cls) and issubclass(cls, Plugin)):
            raise PluginManifestError(f"{cls!r} is not a Plugin subclass")
        manifest = self.manifest_from_class(cls)
        if self.is_builtin(manifest.name) or manifest.name in self.state["installed"]:
            raise PluginError(f"a plugin named {manifest.name!r} is already installed")
        self.inline[manifest.name] = cls
        self.bot.audit.record(
            "plugin_registered",
            actor=by,
            target=manifest.name,
            version=manifest.version,
            permissions=manifest.permissions,
        )
        if approve:
            self._record_approval(manifest, by)
        if enable and manifest.name not in self.state["enabled"]:
            self.state["enabled"].append(manifest.name)
        return manifest

    async def install(self, source: str, *, approve: bool = False, by: str = "user") -> PluginManifest:
        """Install from a built-in name, a local directory, a Git URL, or ``pypi:<requirement>``.

        Returns the manifest so the caller can show the permissions to approve.
        """
        async with self._lock:
            kind, ref = self._classify(source)
            if kind == "builtin":
                manifest = read_manifest(self.builtin_dir / ref)
                self.state["installed"].pop(ref, None)
                self._save()
            else:
                with tempfile.TemporaryDirectory(prefix="instax-plugin-") as tmp:
                    staged = await self._fetch(kind, ref, Path(tmp))
                    manifest = read_manifest(staged)
                    if self.is_builtin(manifest.name):
                        raise PluginError(f"{manifest.name!r} is a built-in plugin name; choose another name")
                    self._check_compat(manifest)
                    dest = self.directory / manifest.name
                    if dest.exists():
                        shutil.rmtree(dest)
                    self.directory.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(staged, dest, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
                self.state["installed"][manifest.name] = {
                    "source": kind,
                    "ref": ref,
                    "version": manifest.version,
                    "installed_at": time.time(),
                }
                self.state["approvals"].pop(manifest.name, None)
                self._save()
            self.bot.audit.record(
                "plugin_installed",
                actor=by,
                target=manifest.name,
                source=kind,
                version=manifest.version,
                permissions=manifest.permissions,
            )
        if approve:
            await self.approve(manifest.name, by=by)
        return manifest

    def _classify(self, source: str) -> tuple[str, str]:
        if source.startswith("builtin:"):
            name = source.split(":", 1)[1]
            if not self.is_builtin(name):
                raise PluginNotFoundError(f"no built-in plugin {name!r}; available: {self.builtin_names()}")
            return "builtin", name
        if source.startswith("pypi:"):
            return "pypi", source.split(":", 1)[1]
        if source.startswith(("git+", "https://", "http://", "ssh://", "git@")) or source.endswith(".git"):
            return "git", source[4:] if source.startswith("git+") else source
        if Path(source).expanduser().exists():
            return "local", str(Path(source).expanduser().resolve())
        if self.is_builtin(source):
            return "builtin", source
        raise PluginNotFoundError(f"cannot find plugin source {source!r}")

    async def _run(self, *cmd: str, timeout: float = 300) -> str:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise PluginError(f"command timed out: {cmd[0]} {cmd[1] if len(cmd) > 1 else ''}") from None
        text = out.decode(errors="replace")
        if proc.returncode != 0:
            raise PluginError(f"{' '.join(cmd[:3])} failed:\n{text[-2000:]}")
        return text

    async def _fetch(self, kind: str, ref: str, tmp: Path) -> Path:
        if kind == "local":
            src = Path(ref)
            if not (src / MANIFEST_NAME).exists():
                raise PluginManifestError(f"{src} has no {MANIFEST_NAME}")
            dest = tmp / "plugin"
            shutil.copytree(src, dest, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
            return dest
        if kind == "git":
            url, _, sub = ref.partition("#subdirectory=")
            if shutil.which("git") is None:
                raise PluginError("git is not installed")
            await self._run("git", "clone", "--depth", "1", "--", url, str(tmp / "repo"), timeout=180)
            root = tmp / "repo" / sub if sub else tmp / "repo"
            if not (root / MANIFEST_NAME).exists():
                raise PluginManifestError(f"no {MANIFEST_NAME} at the repository root{' ' + sub if sub else ''}")
            return root
        if kind == "pypi":
            dl = tmp / "dl"
            await self._run(
                sys.executable,
                "-m",
                "pip",
                "download",
                "--no-deps",
                "--only-binary=:all:",
                "--disable-pip-version-check",
                "-d",
                str(dl),
                ref,
                timeout=300,
            )
            wheels = list(dl.glob("*.whl"))
            if not wheels:
                raise PluginError(f"no wheel downloaded for {ref!r} (source distributions are refused)")
            extracted = tmp / "wheel"
            with zipfile.ZipFile(wheels[0]) as zf:
                for member in zf.namelist():
                    target = (extracted / member).resolve()
                    if extracted.resolve() not in target.parents and target != extracted.resolve():
                        raise PluginError(f"unsafe path in wheel: {member}")
                zf.extractall(extracted)
            candidates = [p.parent for p in extracted.glob(f"*/{MANIFEST_NAME}")]
            if len(candidates) != 1:
                raise PluginManifestError(f"wheel must contain exactly one package with {MANIFEST_NAME}")
            return candidates[0]
        raise PluginError(f"unknown source kind {kind!r}")

    def _check_compat(self, manifest: PluginManifest) -> None:
        if not manifest.compatible_with_instax(INSTAX_VERSION):
            raise PluginError(f"plugin {manifest.name} requires instax{manifest.instax}; this is {INSTAX_VERSION}")

    async def approve(self, name: str, *, by: str = "user", install_requirements: bool = True) -> None:
        """Record the user's approval of the plugin's declared permissions."""
        m = self.manifest(name)
        self._check_compat(m)
        if m.python_requires and install_requirements and not self.is_builtin(name) and name not in self.inline:
            await self._run(
                sys.executable, "-m", "pip", "install", "--disable-pip-version-check", *m.python_requires, timeout=600
            )
        self._record_approval(m, by)

    def _record_approval(self, m: PluginManifest, by: str) -> None:
        self.state["approvals"][m.name] = {
            "version": m.version,
            "permissions": list(m.permissions),
            "approved_at": time.time(),
            "approved_by": by,
            "digest": self._digest(m.name),
        }
        self._save()
        self.bot.audit.record("plugin_approved", actor=by, target=m.name, version=m.version, permissions=m.permissions)

    async def revoke(self, name: str, *, by: str = "user") -> None:
        await self.disable(name, by=by, force=True)
        self.state["approvals"].pop(name, None)
        self._save()
        self.bot.audit.record("plugin_revoked", actor=by, target=name)

    async def remove(self, name: str, *, by: str = "user") -> None:
        if not self.is_installed(name):
            raise PluginNotFoundError(f"plugin {name!r} is not installed")
        await self.disable(name, by=by)
        if name in self.state["installed"]:
            shutil.rmtree(self.directory / name, ignore_errors=True)
            self.state["installed"].pop(name, None)
        self.inline.pop(name, None)
        self.state["approvals"].pop(name, None)
        self.state["config"].pop(name, None)
        self._save()
        self.bot.audit.record("plugin_removed", actor=by, target=name)

    async def update(self, name: str, *, by: str = "user") -> PluginManifest:
        """Re-fetch a plugin from its original source. Changed permissions require a new approval."""
        if name in self.inline:
            raise PluginError(f"{name!r} is defined in your code; edit the code and call reload()")
        inst = self.state["installed"].get(name)
        if inst is None:
            raise PluginError(f"{name!r} is built-in; it is updated together with InstaX")
        was_loaded = name in self.loaded
        old = self.state["approvals"].get(name)
        if was_loaded:
            await self.unload(name)
        source = {"local": inst["ref"], "git": f"git+{inst['ref']}", "pypi": f"pypi:{inst['ref']}"}[inst["source"]]
        manifest = await self.install(source, by=by)
        if old and sorted(old["permissions"]) == sorted(manifest.permissions):
            self.log.info(
                "plugin %s updated to %s; permissions unchanged but re-approval is required for new code",
                name,
                manifest.version,
            )
        if was_loaded and self.is_approved(name):
            await self.load(name)
        return manifest

    # ------------------------------------------------------------------ dependencies
    def resolve(self, names: list[str]) -> list[str]:
        """Topologically sort ``names`` and their dependencies (dependencies first)."""
        order: list[str] = []
        visiting: set[str] = set()

        def visit(n: str, chain: list[str]) -> None:
            if n in order:
                return
            if n in visiting:
                raise PluginDependencyError(f"dependency cycle: {' -> '.join([*chain, n])}")
            if not self.is_installed(n):
                raise PluginDependencyError(f"plugin {chain[-1] if chain else n!r} needs {n!r}, which is not installed")
            visiting.add(n)
            m = self.manifest(n)
            for dep, spec in m.dependencies.items():
                if not self.is_installed(dep):
                    raise PluginDependencyError(f"plugin {n!r} needs {dep!r}{spec}, which is not installed")
                dep_version = Version(self.manifest(dep).version)
                if spec and dep_version not in SpecifierSet(spec):
                    raise PluginDependencyError(f"plugin {n!r} needs {dep}{spec} but {dep_version} is installed")
                visit(dep, [*chain, n])
            visiting.discard(n)
            order.append(n)

        for name in names:
            visit(name, [])
        return order

    def dependents(self, name: str, among: list[str] | None = None) -> list[str]:
        pool = among if among is not None else self.state["enabled"]
        out = []
        for other in pool:
            if other == name:
                continue
            try:
                if name in self.manifest(other).dependencies:
                    out.append(other)
            except PluginError:
                continue
        return out

    # ------------------------------------------------------------------ enable / disable
    async def enable(self, name: str, *, by: str = "user") -> list[str]:
        order = self.resolve([name])
        for n in order:
            if not self.is_approved(n):
                m = self.manifest(n)
                raise PluginApprovalRequired(
                    f"plugin {n!r} {m.version} needs approval for permissions: {', '.join(m.permissions) or 'none'}"
                )
        for n in order:
            if n not in self.state["enabled"]:
                self.state["enabled"].append(n)
        self._save()
        self.bot.audit.record("plugin_enabled", actor=by, target=name)
        if self.bot.started:
            for n in order:
                if n not in self.loaded:
                    await self.load(n)
                    await self._safe(self.loaded[n], "on_ready")
        return order

    async def disable(self, name: str, *, by: str = "user", force: bool = False) -> None:
        deps = self.dependents(name)
        if deps and not force:
            raise PluginDependencyError(f"cannot disable {name!r}: required by {', '.join(deps)}")
        if name in self.loaded:
            await self.unload(name)
        if name in self.state["enabled"]:
            self.state["enabled"].remove(name)
            self._save()
            self.bot.audit.record("plugin_disabled", actor=by, target=name)

    # ------------------------------------------------------------------ config
    def plugin_config(self, name: str) -> dict[str, Any]:
        merged = dict(self.config.config.get(name, {}))
        merged.update(self.state["config"].get(name, {}))
        return merged

    async def configure(self, name: str, values: dict[str, Any], *, by: str = "user") -> Any:
        from instax.config import find_secrets

        secrets = find_secrets(values)
        if secrets:
            raise PluginError(f"refusing to store secrets in plugin config: {secrets}; use *_env keys")
        new_raw = {**self.state["config"].get(name, {}), **values}
        plugin = self.loaded.get(name)
        if plugin is not None:
            new_cfg = self._validate_config(type(plugin), {**self.config.config.get(name, {}), **new_raw})
            old = plugin.config
            plugin.config = new_cfg
            await self._safe(plugin, "on_config_change", old, new_cfg)
        self.state["config"][name] = new_raw
        self._save()
        self.bot.audit.record("plugin_configured", actor=by, target=name, keys=sorted(values))
        return new_raw

    @staticmethod
    def _validate_config(cls: type[Plugin], raw: dict[str, Any]) -> Any:
        if cls.Config is None:
            return raw
        try:
            return cls.Config.model_validate(raw)
        except ValidationError as exc:
            raise PluginError(f"invalid config for plugin {cls.name!r}:\n{exc}") from exc

    def config_schema(self, name: str) -> dict[str, Any] | None:
        plugin = self.loaded.get(name)
        if plugin is None or plugin.Config is None:
            return None
        return plugin.Config.model_json_schema()

    # ------------------------------------------------------------------ import / load
    def _import_class(self, name: str, manifest: PluginManifest) -> type[Plugin]:
        if not self.is_approved(name):
            raise PluginApprovalRequired(f"plugin {name!r} is not approved; refusing to import its code")
        if name in self.inline:
            return self.inline[name]
        module_part, _, attr = manifest.entry.partition(":")
        try:
            if self.plugin_path(name) == self.builtin_dir / name:
                module = importlib.import_module(f"instax.builtin_plugins.{name}.{module_part}")
            else:
                module = self._import_third_party(name, module_part)
        except PluginError:
            raise
        except Exception as exc:
            self._purge_modules(name)
            raise PluginError(f"importing plugin {name!r} failed: {type(exc).__name__}: {exc}") from exc
        cls = getattr(module, attr, None)
        if not (inspect.isclass(cls) and issubclass(cls, Plugin)):
            raise PluginManifestError(f"entry {manifest.entry!r} of {name!r} is not a Plugin subclass")
        if cls.name != manifest.name or cls.version != manifest.version:
            raise PluginManifestError(
                f"plugin class declares {cls.name} {cls.version}, manifest says {manifest.name} {manifest.version}"
            )
        return cls

    def _import_third_party(self, name: str, module_part: str) -> types.ModuleType:
        root = sys.modules.get(THIRD_PARTY_PACKAGE)
        if root is None:
            root = types.ModuleType(THIRD_PARTY_PACKAGE)
            root.__path__ = []
            sys.modules[THIRD_PARTY_PACKAGE] = root
        pkg_name = f"{THIRD_PARTY_PACKAGE}.{name}"
        pkg_dir = self.directory / name
        if pkg_name not in sys.modules:
            init = pkg_dir / "__init__.py"
            spec = importlib.util.spec_from_file_location(
                pkg_name, init if init.exists() else None, submodule_search_locations=[str(pkg_dir)]
            )
            if spec is None:
                raise PluginError(f"cannot import plugin package {pkg_dir}")
            pkg = importlib.util.module_from_spec(spec)
            sys.modules[pkg_name] = pkg
            if spec.loader is not None and init.exists():
                spec.loader.exec_module(pkg)
        return importlib.import_module(f"{pkg_name}.{module_part}")

    def _purge_modules(self, name: str) -> None:
        prefixes = (f"{THIRD_PARTY_PACKAGE}.{name}", f"instax.builtin_plugins.{name}")
        for mod in [m for m in sys.modules if m.startswith(prefixes)]:
            del sys.modules[mod]

    def _context(self, name: str, granted: set[str], raw_cfg: dict[str, Any]) -> PluginContext:
        bot = self.bot
        # Directories the user configured for this plugin (any *_dir / *_dirs key) are allowed path roots.
        media_dirs: list[Path] = []
        for key, value in raw_cfg.items():
            if key.endswith("_dir") and isinstance(value, str) and value:
                media_dirs.append(bot.config.resolve(value))
            elif key.endswith("_dirs") and isinstance(value, list):
                media_dirs.extend(bot.config.resolve(v) for v in value if isinstance(v, str))
        manifest = self.manifest(name)
        deps: dict[str, Callable[[], Any]] = {
            dep: functools.partial(self.loaded.__getitem__, dep) for dep in manifest.dependencies
        }
        return PluginContext(
            name=name,
            granted=granted,
            instagram=PermissionedInstagram(bot.instagram, granted, name),
            logger=get_logger(f"plugin.{name}"),
            data_dir=bot.data_dir / "plugins" / name,
            storage=KeyValueStore(bot.db, f"plugin:{name}"),
            records=RecordStore(bot.db, f"plugin:{name}:"),
            review=bot.review,
            notifications=bot.notifications,
            emit=bot.emit,
            scheduler=bot.scheduler,
            media_dirs=media_dirs,
            dependencies=deps,
            run_task=bot.tasks.run,
            app_config=bot.config.model_dump(mode="json", exclude={"base_dir"}),
            base_dir=bot.config.base_dir,
        )

    async def load(self, name: str) -> Plugin:
        if name in self.loaded:
            return self.loaded[name]
        manifest = self.manifest(name)
        for dep in manifest.dependencies:
            if dep not in self.loaded:
                raise PluginDependencyError(f"plugin {name!r} needs {dep!r} to be loaded first")
        cls = self._import_class(name, manifest)
        granted = self.granted_permissions(name)
        raw_cfg = self.plugin_config(name)
        plugin = cls(self._context(name, granted, raw_cfg), self._validate_config(cls, raw_cfg))
        self.loaded[name] = plugin
        try:
            self._register_hooks(plugin, granted)
        except Exception as exc:
            await self.unload(name)
            raise PluginError(f"plugin {name!r} could not register its hooks: {exc}") from exc
        self.load_errors.pop(name, None)
        try:
            await plugin.on_load()
        except Exception as exc:
            await self.unload(name)
            self.load_errors[name] = f"{type(exc).__name__}: {exc}"
            raise PluginError(f"plugin {name!r} failed in on_load: {exc}") from exc
        self.log.info("plugin %s %s loaded", name, manifest.version)
        await self.bot.emit("plugin.loaded", {"name": name, "version": manifest.version})
        return plugin

    def _register_hooks(self, plugin: Plugin, granted: set[str]) -> None:
        from instax.bot.tasks import BackgroundTask
        from instax.commands import Command, as_filter

        name = plugin.name
        bot = self.bot
        for attr, kind, opts in type(plugin).hooks():
            method = getattr(plugin, attr)
            if kind == "listen":
                self._need(granted, Permission.EVENTS, name, attr)
                bot.events.on(
                    opts["event"], self._isolated(plugin, method, attr), priority=opts["priority"], owner=name
                )
            elif kind == "command":
                self._need(granted, Permission.COMMANDS, name, attr)
                bot.commands.add(
                    Command(
                        name=opts["name"],
                        callback=self._counted(plugin, method, attr),
                        aliases=tuple(opts["aliases"]),
                        description=opts["description"],
                        filters=[as_filter(f) for f in opts["filters"]],
                        cooldown=opts["cooldown"],
                        owner=name,
                    )
                )
            elif kind == "task":
                self._need(granted, Permission.TASKS, name, attr)
                bot.tasks.register(
                    self._counted(plugin, method, attr), opts["name"] or f"{name}.{attr}", owner=name, replace=True
                )
            elif kind == "background":
                self._need(granted, Permission.TASKS, name, attr)
                bname = f"{name}.{attr}"
                bt = BackgroundTask(
                    bname, self._counted(plugin, method, attr), opts["interval"], opts["run_immediately"], owner=name
                )
                bot.background_tasks[bname] = bt
                if bot.started and bot._stop_event is not None:
                    bt.start(bot._stop_event)

    @staticmethod
    def _need(granted: set[str], perm: Permission, plugin: str, attr: str) -> None:
        if perm.value not in granted:
            raise PluginPermissionError(f"plugin {plugin!r} uses {attr} which needs permission {perm.value!r}")

    def _isolated(self, plugin: Plugin, method: Any, where: str) -> Any:
        @functools.wraps(method)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await method(*args, **kwargs)
            except Exception as exc:
                await self._record_error(plugin, exc, where)
                return None

        return wrapper

    def _counted(self, plugin: Plugin, method: Any, where: str) -> Any:
        @functools.wraps(method)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await method(*args, **kwargs)
            except CommandError:
                raise
            except Exception as exc:
                await self._record_error(plugin, exc, where)
                raise

        return wrapper

    async def _record_error(self, plugin: Plugin, exc: BaseException, where: str) -> None:
        plugin.errors += 1
        self.log.error("plugin %s failed in %s: %s", plugin.name, where, exc, exc_info=exc)
        try:
            await plugin.on_error(exc, where)
        except Exception:
            self.log.exception("plugin %s on_error raised", plugin.name)
        try:
            await self.bot.emit("plugin.error", {"plugin": plugin.name, "where": where, "error": str(exc)})
        except Exception:
            self.log.exception("plugin.error listeners failed")

    async def _safe(self, plugin: Plugin, hook: str, *args: Any) -> None:
        try:
            await getattr(plugin, hook)(*args)
        except Exception as exc:
            await self._record_error(plugin, exc, hook)

    async def unload(self, name: str) -> None:
        plugin = self.loaded.pop(name, None)
        if plugin is None:
            return
        for dep_name in self.dependents(name, list(self.loaded)):
            await self.unload(dep_name)
        await self._safe(plugin, "on_unload")
        bot = self.bot
        bot.events.remove_owner(name)
        bot.commands.remove_owner(name)
        bot.tasks.remove_owner(name)
        bot.scheduler.unregister_callables(name)
        for bname in [n for n, b in bot.background_tasks.items() if b.owner == name]:
            await bot.background_tasks.pop(bname).cancel()
        await bot.emit("plugin.unloaded", {"name": name})
        self.log.info("plugin %s unloaded", name)

    async def reload(self, name: str) -> Plugin:
        was_started = self.bot.started
        await self.unload(name)
        self._purge_modules(name)
        plugin = await self.load(name)
        if was_started:
            await self._safe(plugin, "on_ready")
        return plugin

    async def load_enabled(self) -> list[str]:
        """Import and start every enabled plugin in dependency order. Failures are isolated."""
        loaded: list[str] = []
        try:
            order = self.resolve(list(self.state["enabled"]))
        except PluginError as exc:
            self.log.error("plugin dependency problem: %s", exc)
            order = [n for n in self.state["enabled"] if self.is_installed(n)]
        for name in order:
            if name not in self.state["enabled"]:
                self.log.warning("enabling dependency %s automatically", name)
            try:
                await self.load(name)
                loaded.append(name)
            except Exception as exc:
                self.load_errors[name] = str(exc)
                self.log.error("plugin %s not loaded: %s", name, exc)
        return loaded

    async def ready_all(self) -> None:
        for plugin in list(self.loaded.values()):
            await self._safe(plugin, "on_ready")

    async def unload_all(self) -> None:
        for name in reversed(list(self.loaded)):
            await self.unload(name)

    # ------------------------------------------------------------------ scaffolding
    @staticmethod
    def scaffold(name: str, directory: str | Path, *, permissions: list[str] | None = None) -> Path:
        """Create a new plugin skeleton (used by ``instax plugin create``)."""
        from instax.plugins.manifest import _NAME_RE

        if not _NAME_RE.match(name):
            raise PluginManifestError("plugin names are lowercase letters, digits and underscores")
        dest = Path(directory) / name
        if dest.exists():
            raise PluginError(f"{dest} already exists")
        dest.mkdir(parents=True)
        perms = permissions or ["account.read", "commands", "storage"]
        import json

        (dest / MANIFEST_NAME).write_text(
            json.dumps(
                {
                    "name": name,
                    "version": "0.1.0",
                    "description": f"The {name} plugin",
                    "author": "",
                    "entry": "plugin:Main",
                    "instax": ">=0.1",
                    "dependencies": {},
                    "python_requires": [],
                    "permissions": perms,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (dest / "__init__.py").write_text("", encoding="utf-8")
        class_name = "Main"
        (dest / "plugin.py").write_text(
            f'''"""{name} plugin for InstaX."""

from __future__ import annotations

from pydantic import BaseModel

from instax.plugins import Plugin, command


class Config(BaseModel):
    greeting: str = "Hello from {name}"


class {class_name}(Plugin):
    name = "{name}"
    version = "0.1.0"
    description = "The {name} plugin"
    Config = Config

    async def on_load(self) -> None:
        self.log.info("{name} loaded")

    @command("{name}")
    async def main_command(self, ctx) -> None:
        """Reply with the configured greeting and the account name."""
        profile = await self.instagram.account_info()
        count = (await self.storage.get("uses", 0)) + 1
        await self.storage.set("uses", count)
        await ctx.reply(f"{{self.config.greeting}}, {{profile.username}} (used {{count}} times)")
''',
            encoding="utf-8",
        )
        return dest


def config_model_defaults(model: type[BaseModel] | None) -> dict[str, Any]:
    if model is None:
        return {}
    return model().model_dump(mode="json")
