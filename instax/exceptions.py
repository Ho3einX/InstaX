"""InstaX exception hierarchy.

Every error raised by InstaX derives from :class:`InstaXError`. Errors coming
from instagrapi are translated by :func:`instax.client.errors.map_exception`
into the :class:`InstagramError` branch so bot code never has to import
instagrapi exception classes.
"""

from __future__ import annotations

from typing import Any


class InstaXError(Exception):
    """Base class for all InstaX errors."""

    def __init__(self, message: str = "", **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def __str__(self) -> str:
        return self.message or self.__class__.__name__


# --------------------------------------------------------------------------- config
class ConfigError(InstaXError):
    """The configuration file is missing, malformed, or unsafe."""


class CredentialsError(InstaXError):
    """Credentials are missing or could not be loaded from env / keyring."""


# --------------------------------------------------------------------------- instagram
class InstagramError(InstaXError):
    """Base class for errors that come from Instagram (via instagrapi)."""

    def __init__(self, message: str = "", *, original: BaseException | None = None, **details: Any) -> None:
        super().__init__(message, **details)
        self.original = original


class AuthError(InstagramError):
    """Authentication failed or the session is no longer valid."""


class LoginRequiredError(AuthError):
    """The session expired; a fresh login is needed."""


class BadCredentialsError(AuthError):
    """Username or password were rejected."""


class TwoFactorRequiredError(AuthError):
    """Two-factor authentication is required. Provide INSTAX_TOTP_SEED or INSTAX_TOTP_CODE."""


class ChallengeRequiredError(AuthError):
    """Instagram asked for a security challenge. Resolve it in the official app, then retry."""


class AccountSuspendedError(AuthError):
    """The account is suspended or disabled."""


class RateLimitedError(InstagramError):
    """Instagram asked us to slow down (PleaseWaitFewMinutes, 429, throttling).

    ``retry_after`` is the minimum number of seconds InstaX will wait before the
    account sends another request.
    """

    def __init__(self, message: str = "", *, retry_after: float = 300.0, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.retry_after = retry_after


class ActionBlockedError(RateLimitedError):
    """Instagram returned feedback_required: an action was blocked. Back off for a long time."""


class NotFoundError(InstagramError):
    """A user, media, comment or thread does not exist or is not visible."""


class NetworkError(InstagramError):
    """Connection problem or timeout talking to Instagram."""


class RequestTimeoutError(NetworkError):
    """A call did not finish within the configured timeout."""


class UploadError(InstagramError):
    """Uploading or configuring media failed."""


class UnsupportedOperationError(InstagramError):
    """The installed instagrapi does not provide the requested operation."""


# --------------------------------------------------------------------------- media
class MediaValidationError(InstaXError):
    """A media file does not satisfy Instagram's publishing limits."""

    def __init__(self, message: str = "", *, problems: list[str] | None = None, **details: Any) -> None:
        super().__init__(message, **details)
        self.problems = problems or []


class CaptionError(MediaValidationError):
    """A caption exceeds Instagram's length, hashtag or mention limits."""


# --------------------------------------------------------------------------- bot
class BotError(InstaXError):
    """Generic bot engine error."""


class CommandError(BotError):
    """A command failed or was used incorrectly."""


class CommandNotFound(CommandError):
    """No command matches the invoked name."""


class CheckFailure(CommandError):
    """A command filter or middleware rejected the invocation."""


class TaskNotRegisteredError(BotError):
    """A scheduled job references a task name that is not registered."""


# --------------------------------------------------------------------------- scheduler
class SchedulerError(InstaXError):
    """Scheduler error."""


class JobNotFoundError(SchedulerError):
    """No job with this id exists."""


class InvalidTriggerError(SchedulerError):
    """A schedule expression (cron, time, weekday...) is invalid."""


# --------------------------------------------------------------------------- plugins
class PluginError(InstaXError):
    """Generic plugin engine error."""


class PluginNotFoundError(PluginError):
    """The plugin is not installed or cannot be located."""


class PluginManifestError(PluginError):
    """The plugin manifest is missing or invalid."""


class PluginDependencyError(PluginError):
    """Dependencies cannot be resolved (missing, wrong version, or a cycle)."""


class PluginApprovalRequired(PluginError):
    """The plugin's declared permissions have not been approved by the user."""


class PluginPermissionError(PluginError):
    """A plugin used a capability it did not declare or that was not approved."""


# --------------------------------------------------------------------------- review / algorithms / workflows
class ReviewError(InstaXError):
    """Review queue error (unknown item, item not approved, etc.)."""


class AlgorithmError(InstaXError):
    """An algorithm failed."""


class WorkflowError(InstaXError):
    """A workflow definition is invalid or failed to run."""


class StorageError(InstaXError):
    """A persistence backend failed."""


class NotificationError(InstaXError):
    """Sending a notification failed."""
