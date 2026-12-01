"""Credential loading from environment variables or (optionally) the OS keyring.

Credentials are never read from, or written to, the YAML config.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from instax.exceptions import CredentialsError

KEYRING_SERVICE = "instax"


@dataclass(frozen=True)
class Credentials:
    username: str
    password: str = field(repr=False)
    totp_seed: str | None = field(default=None, repr=False)
    totp_code: str | None = field(default=None, repr=False)
    source: str = "env"

    def __repr__(self) -> str:  # never leak secrets in logs or tracebacks
        return f"Credentials(username={self.username!r}, password=***, source={self.source!r})"


def _keyring_get(username: str, key: str) -> str | None:
    try:
        import keyring  # type: ignore[import-not-found,unused-ignore]
    except ImportError:
        return None
    try:
        value = keyring.get_password(KEYRING_SERVICE, f"{username}:{key}")
    except Exception:  # keyring backends raise many different errors
        return None
    return value if isinstance(value, str) else None


def keyring_available() -> bool:
    try:
        import keyring  # type: ignore[import-not-found,unused-ignore]  # noqa: F401
    except ImportError:
        return False
    return True


def store_in_keyring(username: str, password: str, totp_seed: str | None = None) -> None:
    """Save a password (and optional TOTP seed) in the OS keyring. Requires ``instax[keyring]``."""
    try:
        import keyring  # type: ignore[import-not-found,unused-ignore]
    except ImportError as exc:
        raise CredentialsError("Install the keyring extra: pip install 'instax[keyring]'") from exc
    keyring.set_password(KEYRING_SERVICE, f"{username}:password", password)
    if totp_seed:
        keyring.set_password(KEYRING_SERVICE, f"{username}:totp_seed", totp_seed)


def forget_keyring(username: str) -> int:
    """Delete the password and TOTP seed stored for ``username``. Returns how many entries were removed."""
    try:
        import keyring  # type: ignore[import-not-found,unused-ignore]
    except ImportError as exc:
        raise CredentialsError("Install the keyring extra: pip install 'instax[keyring]'") from exc
    removed = 0
    for key in ("password", "totp_seed"):
        if keyring.get_password(KEYRING_SERVICE, f"{username}:{key}") is None:
            continue
        keyring.delete_password(KEYRING_SERVICE, f"{username}:{key}")
        removed += 1
    return removed


def load_credentials(prefix: str = "INSTAX_", *, use_keyring: bool = True, required: bool = True) -> Credentials | None:
    """Read ``<prefix>USERNAME``/``PASSWORD``/``TOTP_SEED``/``TOTP_CODE``.

    If the password env var is missing and ``use_keyring`` is set, the password
    is looked up in the OS keyring under service ``instax``.
    """
    username = os.environ.get(f"{prefix}USERNAME", "").strip()
    password = os.environ.get(f"{prefix}PASSWORD")
    totp_seed = os.environ.get(f"{prefix}TOTP_SEED") or None
    totp_code = os.environ.get(f"{prefix}TOTP_CODE") or None
    source = "env"
    if username and not password and use_keyring:
        password = _keyring_get(username, "password")
        totp_seed = totp_seed or _keyring_get(username, "totp_seed")
        source = "keyring"
    if not username or not password:
        if required:
            raise CredentialsError(
                f"Missing credentials: set {prefix}USERNAME and {prefix}PASSWORD in the environment"
                + (" (or store the password in the OS keyring)" if use_keyring else "")
            )
        return None
    return Credentials(username=username, password=password, totp_seed=totp_seed, totp_code=totp_code, source=source)
