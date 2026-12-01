"""InstaX: an async Instagram automation framework built on instagrapi.

The public names are imported lazily so that ``import instax`` stays cheap and
subsystems can be used (and tested) independently::

    from instax import Bot, Algorithm
    from instax.plugins import Plugin
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from instax._version import __version__

_LAZY = {
    "Bot": "instax.bot",
    "Context": "instax.commands",
    "Algorithm": "instax.algorithms",
    "AlgorithmContext": "instax.algorithms",
    "Plugin": "instax.plugins",
    "Scheduler": "instax.scheduler",
    "InstagramClient": "instax.client",
    "Instagram": "instax.instagram",
    "InstaXConfig": "instax.config",
    "load_config": "instax.config",
    "ReviewQueue": "instax.review",
    "RetryPolicy": "instax.utils.retry",
}

if TYPE_CHECKING:
    from instax.algorithms import Algorithm, AlgorithmContext
    from instax.bot import Bot
    from instax.client import InstagramClient
    from instax.commands import Context
    from instax.config import InstaXConfig, load_config
    from instax.instagram import Instagram
    from instax.plugins import Plugin
    from instax.review import ReviewQueue
    from instax.scheduler import Scheduler
    from instax.utils.retry import RetryPolicy


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module 'instax' has no attribute {name!r}")
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted([*globals(), *_LAZY])


__all__ = [
    "Algorithm",
    "AlgorithmContext",
    "Bot",
    "Context",
    "InstaXConfig",
    "Instagram",
    "InstagramClient",
    "Plugin",
    "RetryPolicy",
    "ReviewQueue",
    "Scheduler",
    "__version__",
    "load_config",
]
