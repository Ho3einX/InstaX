"""Session persistence using instagrapi's settings JSON (get_settings / set_settings)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from instax.exceptions import AuthError
from instax.utils.fs import file_mode, harden_file, secure_write_text


class SessionStore:
    """Stores the instagrapi settings dict (cookies, device, uuids) for one account.

    The file is written atomically with mode 0600 because it grants full access
    to the account. Uses ``client.get_settings()`` / ``client.set_settings()``,
    the same data ``dump_settings`` / ``load_settings`` handle, so we control the
    file permissions.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)

    def exists(self) -> bool:
        return self.path.exists() and self.path.stat().st_size > 0

    def read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AuthError(f"Session file {self.path} is unreadable or corrupt: {exc}") from exc
        if not isinstance(data, dict):
            raise AuthError(f"Session file {self.path} does not contain a settings object")
        if file_mode(self.path) & 0o077:
            harden_file(self.path)
        return data

    def load_into(self, client: Any) -> bool:
        """Apply a saved session to an instagrapi client. Returns False if no session exists."""
        if not self.exists():
            return False
        client.set_settings(self.read())
        return True

    def save_from(self, client: Any) -> None:
        settings = client.get_settings()
        secure_write_text(self.path, json.dumps(settings, indent=2, default=str))

    def delete(self) -> bool:
        if self.path.exists():
            self.path.unlink()
            return True
        return False

    def info(self) -> dict[str, Any]:
        """Non-secret facts about the session file, for ``instax doctor``."""
        if not self.path.exists():
            return {"exists": False, "path": str(self.path)}
        out: dict[str, Any] = {
            "exists": True,
            "path": str(self.path),
            "mode": oct(file_mode(self.path)),
            "secure": not (file_mode(self.path) & 0o077),
            "size": self.path.stat().st_size,
        }
        try:
            data = self.read()
        except AuthError as exc:
            out["error"] = str(exc)
            return out
        out["has_cookies"] = bool(data.get("cookies") or data.get("authorization_data"))
        out["last_login"] = data.get("last_login")
        return out
