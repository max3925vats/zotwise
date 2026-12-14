"""Which config.toml keys are current, which moved (still read, at their new place, until the line is moved) and
which are retired (still accepted so an old config loads, then ignored).

`config show` labels each key by this, and `config set` takes only current keys: writing a moved or retired key
would add a line that is either overridden by its new place or does nothing.
"""

from typing import Dict, List, Tuple

from ..config import KNOWN_KEYS
from ..control.settings import CAP_KEYS as CONTROL_KEYS
from ..discovery_schedule import KEYS as DISCOVERY_KEYS
from ..run_keys import RETIRED_KEYS
from ..usage_caps import _LEGACY as LEGACY_CAPS, CAP_KEYS as USAGE_KEYS, TASKS
from ..weekly_settings import KEYS as WEEKLY_KEYS

__all__ = ["ADDRESS_KEYS", "ADDRESS_TABLES", "MOVED", "RETIRED", "SECRET_KEYS", "TABLES", "kind", "settable"]

# Keyed by address, so never shown or set by name.
ADDRESS_TABLES = frozenset({"scholar_imap_hosts", "scholar_imap_mailboxes"})
# Never shown and never set from a command line (a value typed there stays in the shell's history).
SECRET_KEYS = frozenset({"hf_token", "openalex_api_key", "s2_api_key"})
ADDRESS_KEYS = frozenset({"scholar_imap_user", "scholar_imap_backlog_users"})


def _dotted(where: str, key: str) -> str:
    """`[usage.ask_eval]`, `five_hour_max` -> `usage.ask_eval.five_hour_max`; a top-level key stays as it is."""
    table = where.strip("[]")
    return f"{table}.{key}" if table else key


# Old key -> the key it now stands in for. The usage caps' own table of old keys, so the two never disagree.
MOVED: Dict[str, str] = {_dotted(old_where, old_key): _dotted(new_table, new_key)
                         for old_where, old_key, new_table, new_key in LEGACY_CAPS}
# Read only to say they are ignored: consolidate runs on the subscription only, and there is one title rule now.
RETIRED: Tuple[str, ...] = (*RETIRED_KEYS, "alert_title_rule")

TABLES = {"weekly_run": WEEKLY_KEYS, "discovery_run": DISCOVERY_KEYS, "usage": USAGE_KEYS, "control": CONTROL_KEYS,
          **{f"usage.{task}": USAGE_KEYS for task in TASKS}}


def settable() -> List[str]:
    """Every key `config set` takes: the current ones, tables' keys dotted. Secrets and addresses are current
    keys but are edited by hand, so they are not offered (nor suggested for a mistyped name)."""
    top = [k for k in sorted(KNOWN_KEYS)
           if k not in TABLES and k not in ADDRESS_TABLES and k not in SECRET_KEYS and k not in ADDRESS_KEYS]
    every = top + [f"{t}.{k}" for t, keys in TABLES.items() for k in keys]
    return [k for k in every if k not in MOVED and k not in RETIRED]


def kind(name: str) -> str:
    """`moved`, `retired`, `current` (a key the code reads where it is) or `unknown`."""
    if name in MOVED:
        return "moved"
    if name in RETIRED:
        return "retired"
    if name in KNOWN_KEYS or name in settable() or name.split(".")[0] in ADDRESS_TABLES:
        return "current"
    return "unknown"
