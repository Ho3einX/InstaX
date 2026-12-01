"""Translate instagrapi exceptions into the InstaX hierarchy.

Mapping is done by class name along the exception's MRO, so this module does
not import instagrapi and keeps working when instagrapi adds subclasses.
"""

from __future__ import annotations

import asyncio

from instax import exceptions as ex

# Checked in MRO order of the raised exception: the most specific class wins.
_BY_NAME: dict[str, type[ex.InstagramError]] = {
    "TwoFactorRequired": ex.TwoFactorRequiredError,
    "ChallengeRequired": ex.ChallengeRequiredError,
    "ChallengeError": ex.ChallengeRequiredError,
    "ChallengeRedirection": ex.ChallengeRequiredError,
    "CaptchaChallengeRequired": ex.ChallengeRequiredError,
    "RecaptchaChallengeForm": ex.ChallengeRequiredError,
    "SelectContactPointRecoveryForm": ex.ChallengeRequiredError,
    "SubmitPhoneNumberForm": ex.ChallengeRequiredError,
    "AccountSuspended": ex.AccountSuspendedError,
    "LoginRequired": ex.LoginRequiredError,
    "ClientLoginRequired": ex.LoginRequiredError,
    "ReloginAttemptExceeded": ex.LoginRequiredError,
    "ClientUnauthorizedError": ex.LoginRequiredError,
    "BadPassword": ex.BadCredentialsError,
    "BadCredentials": ex.BadCredentialsError,
    "FeedbackRequired": ex.ActionBlockedError,
    "SentryBlock": ex.ActionBlockedError,
    "PleaseWaitFewMinutes": ex.RateLimitedError,
    "RateLimitError": ex.RateLimitedError,
    "ClientThrottledError": ex.RateLimitedError,
    "NotFoundError": ex.NotFoundError,
    "ClientNotFoundError": ex.NotFoundError,
    "UserNotFound": ex.NotFoundError,
    "MediaNotFound": ex.NotFoundError,
    "CommentNotFound": ex.NotFoundError,
    "DirectThreadNotFound": ex.NotFoundError,
    "PhotoNotUpload": ex.UploadError,
    "VideoNotUpload": ex.UploadError,
    "ClipNotUpload": ex.UploadError,
    "AlbumConfigureError": ex.UploadError,
    "AlbumUnknownFormat": ex.UploadError,
    "VideoTooLongException": ex.UploadError,
    "ClientConnectionError": ex.NetworkError,
    "ClientRequestTimeout": ex.RequestTimeoutError,
    "ClientIncompleteReadError": ex.NetworkError,
    "ConnectionError": ex.NetworkError,
    "Timeout": ex.RequestTimeoutError,
    "TimeoutError": ex.RequestTimeoutError,
}

_HINTS: dict[type[ex.InstagramError], str] = {
    ex.TwoFactorRequiredError: "Two-factor authentication required: set INSTAX_TOTP_SEED (or INSTAX_TOTP_CODE).",
    ex.ChallengeRequiredError: (
        "Instagram requires a security challenge. Open the official Instagram app, confirm it was you, "
        "then run the bot again. InstaX does not bypass challenges."
    ),
    ex.LoginRequiredError: "The Instagram session is no longer valid. A fresh login is required.",
    ex.BadCredentialsError: "Instagram rejected the username or password (INSTAX_USERNAME / INSTAX_PASSWORD).",
    ex.AccountSuspendedError: "The Instagram account is suspended or disabled.",
    ex.ActionBlockedError: "Instagram blocked this action (feedback_required). Pausing for a long cooldown.",
    ex.RateLimitedError: "Instagram asked to wait (rate limited). Pausing before the next request.",
}


def map_exception(
    exc: BaseException, *, rate_limit_cooldown: float = 300.0, action_block_cooldown: float = 3600.0
) -> ex.InstaXError:
    """Return the InstaX exception that corresponds to ``exc``."""
    if isinstance(exc, ex.InstaXError):
        return exc
    if isinstance(exc, asyncio.TimeoutError):
        return ex.RequestTimeoutError("Instagram request timed out", original=exc)
    target: type[ex.InstagramError] | None = None
    for klass in type(exc).__mro__:
        target = _BY_NAME.get(klass.__name__)
        if target is not None:
            break
    detail = str(exc) or type(exc).__name__
    if target is None:
        module = type(exc).__module__ or ""
        if module.startswith("instagrapi"):
            return ex.InstagramError(f"Instagram error ({type(exc).__name__}): {detail}", original=exc)
        if isinstance(exc, (ConnectionError, OSError)):
            return ex.NetworkError(f"Network error: {detail}", original=exc)
        return ex.InstagramError(f"Unexpected error ({type(exc).__name__}): {detail}", original=exc)
    hint = _HINTS.get(target, "")
    message = f"{hint} ({type(exc).__name__}: {detail})" if hint else f"{type(exc).__name__}: {detail}"
    if issubclass(target, ex.ActionBlockedError):
        return target(message, original=exc, retry_after=action_block_cooldown)
    if issubclass(target, ex.RateLimitedError):
        return target(message, original=exc, retry_after=rate_limit_cooldown)
    return target(message, original=exc)
