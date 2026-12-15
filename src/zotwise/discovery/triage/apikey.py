"""The Anthropic API key's failures and expiry.

The key lives in the macOS Keychain (service `zotwise-anthropic-api`) and is read into memory only. Three things
stop the Batch API route at once, each with one line saying how to store a new key, and none is retried:
- the API answers 401 or 403 (the key was revoked or has expired),
- the Keychain has no entry,
- today is past `anthropic_key_expires`.
From 7 days before that date, `discovery status`, `discovery triage` and the run report print a warning line.

Neither line ever holds the key; a 401 or 403 is turned into the fixed line with `from None`, so the SDK's own
message (which could echo request details) is not chained onto it.
"""

import logging
import subprocess
from datetime import date
from typing import Any, Callable, Optional

from ...legacy_names import keychain_services, resave_line

logger = logging.getLogger(__name__)

KEYCHAIN_SERVICE = "zotwise-anthropic-api"
STORE_COMMAND = f"security add-generic-password -U -s {KEYCHAIN_SERVICE} -a zotwise -w"
REJECTED = f"Anthropic API key rejected (expired or revoked): make a new key and store it with `{STORE_COMMAND}`"
MISSING = (f"No Anthropic API key in the Keychain (service {KEYCHAIN_SERVICE}): make a key and store it with "
           f"`{STORE_COMMAND}`")
WARN_DAYS = 7
KEY_STATUSES = (401, 403)


class KeyFailure(Exception):
    """The key was rejected, is missing or is past its date: the Batch API route stops. str() is the one line."""


def keychain_key(runner: Callable[..., Any] = subprocess.run) -> str:
    """The API key, read with `security find-generic-password -w`; never echoed anywhere. A subscription-only run
    (started without Batch API permission) never reads it, so nothing that costs money is sent."""
    from ...subscription_only import OFF_LINE, active
    if active():
        raise KeyFailure(OFF_LINE)
    for service in keychain_services(KEYCHAIN_SERVICE):
        try:
            done = runner(["security", "find-generic-password", "-s", service, "-w"], capture_output=True,
                          text=True, check=False)
        except OSError:
            continue        # an error on one name must not hide a key stored under the next
        key = (done.stdout or "").strip()
        if done.returncode == 0 and key:
            if service != KEYCHAIN_SERVICE:
                logger.warning("Anthropic API key %s", resave_line(KEYCHAIN_SERVICE, STORE_COMMAND))
            return key
    raise KeyFailure(MISSING)


def is_key_error(exc: BaseException) -> bool:
    """A 401 or 403 from the API (anthropic.AuthenticationError, PermissionDeniedError or any status error with
    that code). Read by status code so the test fakes need not import `anthropic`."""
    return getattr(exc, "status_code", None) in KEY_STATUSES


def guarded(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Runs one API call; a 401 or 403 becomes KeyFailure(REJECTED). Anything else propagates unchanged."""
    try:
        return call(*args, **kwargs)
    except Exception as exc:   # noqa: BLE001  (re-raised unless it is a key error)
        if is_key_error(exc):
            raise KeyFailure(REJECTED) from None
        raise


def expiry_warning(expires: Optional[date], today: date) -> Optional[str]:
    """The line to print when the key expires within WARN_DAYS days (or has expired); None otherwise."""
    if expires is None:
        return None
    if today > expires:
        return REJECTED
    if (expires - today).days <= WARN_DAYS:
        return (f"Anthropic API key expires on {expires.isoformat()}: make a new one and update Keychain and this "
                "date (anthropic_key_expires)")
    return None


def check_not_expired(expires: Optional[date], today: date) -> None:
    """Refuses the Batch API route after the date."""
    if expires is not None and today > expires:
        raise KeyFailure(REJECTED)
