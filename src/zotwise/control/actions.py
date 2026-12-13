"""The action catalogue: every zotwise action the app (and, for read-only actions and dry runs, a chat) can
start, as one table built from the entries in `catalogue/`.

Each entry names its argv as a fixed list plus typed parameters, so no free-form text ever reaches a shell. A
command of the CLI that is in no entry must be on `EXCLUDED`, with the reason; the coverage test reads the CLI's
own parsers, so a new command cannot land without a decision about it.
"""

from typing import Dict, List, Optional, Tuple

from .catalogue import alerts, concepts, discovery, experiments, explore, library, scripts
from .model import Action, Group

__all__ = ["ActionError", "EXCLUDED", "actions", "find", "group", "groups"]

# CLI commands that are not startable actions, and why.
EXCLUDED: Dict[Tuple[str, ...], str] = {
    ("mcp",): "the tool servers are started by the Claude app itself, over stdio",
    ("migrate-keys",): "a one-time migration, already run",
    ("control",): "the control layer itself: the app calls it directly",
    ("config",): "config.toml's own commands: the app's setup screen calls them directly",
    ("discovery", "ticks", "import"): "reading ticks for a one-off triage test, read by scripts/redesign_test.sh; "
                                      "the files are written by hand, not by the app",
}
# Not actions either: git, and comparison renders into another vault (`--vault`, `--index-dir`), which no entry
# offers as a parameter.


class ActionError(LookupError):
    """No action has that name; str() names the closest ones."""


def groups() -> List[Group]:
    return [*library.GROUPS, *concepts.GROUPS, *discovery.GROUPS, *explore.GROUPS, *alerts.GROUPS, *scripts.GROUPS,
            *experiments.GROUPS]


def actions() -> List[Action]:
    return [*library.PAPERS, *library.CORPUS, *concepts.CONCEPTS, *discovery.DISCOVERY, *explore.EXPLORE, *alerts.ALERTS,
            *alerts.BACKLOG, *scripts.SCRIPTS, *experiments.EXPERIMENTS]


def find(name: str) -> Action:
    """The action with this name.

    Raises:
        ActionError: No such action; the message names up to two close ones.
    """
    by_name = {a.name: a for a in actions()}
    if name in by_name:
        return by_name[name]
    from ..cli_args import closest
    near = closest(name, list(by_name))
    raise ActionError(f"no action {name!r}" + (f"; did you mean {' or '.join(near)}?" if near
                                               else "; `zotwise control actions` lists them"))


def group(name: str) -> Optional[Group]:
    return next((g for g in groups() if g.name == name), None)
