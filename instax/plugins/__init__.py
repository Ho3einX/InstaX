"""Plugin engine and SDK.

``from instax.plugins import Plugin`` is the entry point for plugin authors.
See docs/PLUGIN_DEVELOPMENT.md. Python plugins are not sandboxed: approved
plugins run with the bot's privileges, limited only by the capabilities the
plugin context hands them.
"""

from __future__ import annotations

from instax.plugins.manifest import MANIFEST_NAME, PluginManifest, directory_digest, read_manifest
from instax.plugins.permissions import DESCRIPTIONS, Permission, PermissionedInstagram
from instax.plugins.sdk import Plugin, PluginContext, background, command, listen, task

__all__ = [
    "DESCRIPTIONS",
    "MANIFEST_NAME",
    "Permission",
    "PermissionedInstagram",
    "Plugin",
    "PluginContext",
    "PluginManifest",
    "background",
    "command",
    "directory_digest",
    "listen",
    "read_manifest",
    "task",
]


def __getattr__(name: str) -> object:
    if name == "PluginManager":
        from instax.plugins.manager import PluginManager

        return PluginManager
    raise AttributeError(name)
