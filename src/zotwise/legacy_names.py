"""Names from before a rename of the project, honoured for a while so an installed machine keeps working.

This copy has none: every table is empty, and the functions below return the current names only.
"""

import logging
import os
from datetime import date
from typing import Dict, List, Optional, Set

__all__ = ["OLD_NAME", "SUNSET", "OLD_AGENT_LABELS", "OLD_KEYCHAIN_SERVICES", "OLD_TIMEOUT_EVENT",
           "env_names", "env_value", "keychain_services", "honoured", "resave_line"]

logger = logging.getLogger(__name__)

OLD_NAME = ""
SUNSET = date(2027, 3, 1)

# New environment switch, the old one it replaces.
OLD_ENV: Dict[str, str] = {
}
# New Keychain service, the old one it replaces.
OLD_KEYCHAIN_SERVICES: Dict[str, str] = {
}
# New launchd label, the old one it replaces.
OLD_AGENT_LABELS: Dict[str, str] = {
}
# Transcripts written before the rename end a timed-out session with this event; they are history and stay
# readable for good, so this one has no sunset.
OLD_TIMEOUT_EVENT = "zotwise_timeout"  # no older event: the current one

_warned: Set[str] = set()


def honoured(today: Optional[date] = None) -> bool:
    """True while old names are still read."""
    return (today or date.today()) < SUNSET


def env_value(name: str, environ: Optional[Dict[str, str]] = None, today: Optional[date] = None) -> Optional[str]:
    """The switch's value: the new name if set, else the old one (with a one-line warning, once per process)
    until SUNSET; None when neither is set."""
    env = os.environ if environ is None else environ
    if name in env:
        return env[name]
    old = OLD_ENV.get(name)
    if old is None or old not in env or not honoured(today):
        return None
    if old not in _warned:
        _warned.add(old)
        logger.warning("%s is deprecated and stops being read on %s: set %s instead", old, SUNSET.isoformat(), name)
    return env[old]


def env_names(name: str) -> List[str]:
    """The switch's name and its old name, for code that clears it from a child's environment."""
    old = OLD_ENV.get(name)
    return [name, old] if old else [name]


def keychain_services(service: str, today: Optional[date] = None) -> List[str]:
    """The services to try, in order: the new one, then the old one until SUNSET."""
    old = OLD_KEYCHAIN_SERVICES.get(service)
    return [service, old] if old and honoured(today) else [service]


def resave_line(service: str, store_command: str, account: str = "") -> str:
    """The warning printed when a secret was found only under the old Keychain service. `account` is the
    placeholder for a service that holds one item per account, so each delete removes the right one."""
    old = OLD_KEYCHAIN_SERVICES.get(service, service)
    delete = f"security delete-generic-password -s {old}" + (f" -a {account}" if account else "")
    return (f"read from the old Keychain service {old}, which stops being read on {SUNSET.isoformat()}: "
            f"re-save it with `{store_command}`, then `{delete}`")
