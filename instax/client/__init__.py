"""Instagram client subsystem: the async instagrapi adapter, sessions and credentials."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

from instax.client.adapter import READ_METHODS, WRITE_METHODS, InstagramClient, default_client_factory
from instax.client.credentials import (
    Credentials,
    forget_keyring,
    keyring_available,
    load_credentials,
    store_in_keyring,
)
from instax.client.errors import map_exception
from instax.client.session import SessionStore
from instax.config import InstagramConfig, InstaXConfig
from instax.logging import AuditLog


def build_client(
    config: InstaXConfig,
    profile: str | None = None,
    *,
    executor: ThreadPoolExecutor | None = None,
    audit: AuditLog | None = None,
    client: Any = None,
    on_event: Any = None,
) -> InstagramClient:
    """Create an :class:`InstagramClient` for an account profile defined in the config."""
    import os

    ig: InstagramConfig = config.instagram
    name = profile or ig.profile
    prof = ig.profile_config(name)
    proxy = os.environ.get(prof.proxy_env) if prof.proxy_env else None

    def factory() -> Any:
        return default_client_factory(proxy=proxy, locale=ig.locale, timezone_offset=ig.timezone_offset)

    return InstagramClient(
        profile=name,
        session_file=config.resolve(prof.session_file),
        credentials_loader=lambda: load_credentials(prof.env_prefix, required=False),
        client=client,
        client_factory=factory,
        executor=executor,
        max_workers=ig.executor_workers,
        min_delay=ig.min_request_delay,
        request_timeout=ig.request_timeout,
        max_retries=ig.max_retries,
        rate_limit_cooldown=ig.rate_limit_cooldown,
        action_block_cooldown=ig.action_block_cooldown,
        auto_relogin=ig.auto_relogin,
        dry_run=ig.dry_run,
        audit=audit,
        on_event=on_event,
    )


class ClientPool:
    """One :class:`InstagramClient` per account profile, sharing a bounded executor."""

    def __init__(self, config: InstaXConfig, *, audit: AuditLog | None = None, max_workers: int | None = None):
        self.config = config
        self.audit = audit
        self.executor = ThreadPoolExecutor(
            max_workers=max_workers or config.instagram.executor_workers, thread_name_prefix="instax-ig"
        )
        self._clients: dict[str, InstagramClient] = {}

    def get(self, profile: str | None = None, *, client: Any = None) -> InstagramClient:
        name = profile or self.config.instagram.profile
        if name not in self._clients:
            self._clients[name] = build_client(
                self.config, name, executor=self.executor, audit=self.audit, client=client
            )
        return self._clients[name]

    def profiles(self) -> list[str]:
        return sorted(set(self.config.instagram.accounts) | {self.config.instagram.profile})

    async def close(self) -> None:
        for c in self._clients.values():
            await c.close()
        self.executor.shutdown(wait=False, cancel_futures=True)


__all__ = [
    "READ_METHODS",
    "WRITE_METHODS",
    "ClientPool",
    "Credentials",
    "InstagramClient",
    "SessionStore",
    "build_client",
    "default_client_factory",
    "forget_keyring",
    "keyring_available",
    "load_credentials",
    "map_exception",
    "store_in_keyring",
]
