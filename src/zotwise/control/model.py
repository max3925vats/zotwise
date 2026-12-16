"""The shape of one control action and one group, and the helpers the catalogue files build entries with."""

import shutil
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..config import REPO_ROOT
from .params import Param, ParamError, build_args

__all__ = ["Action", "BATCH_ROUTE", "DRY_FLAGS", "Group", "KINDS", "LOCKS", "PAID", "default_prefix", "dry", "p",
           "script_prefix"]

KINDS = ("read", "write", "destructive")
LOCKS = ("none", "library", "discovery", "both")
# The flags that make a command print what it would do and write nothing.
DRY_FLAGS = ("--dry-run", "--check", "--plan")
BATCH_ROUTE = "batch_api"
# How an action can reach the paid API: "" never; "route" when its route parameter is batch_api; "always" on
# every start (an action that only sends paid requests); "config" when config.toml's route and fallback keys
# decide (the scheduled runs), which a start without Batch API permission turns off for that run.
PAID = ("", "route", "always", "config")


@dataclass(frozen=True)
class Group:
    name: str
    title: str
    help: str


@dataclass(frozen=True)
class Action:
    """One startable action. `program` is "zotwise" or a script under scripts/; argv is
    program + words + fixed + the parameters' words + tail + the tail parameters' words, always a list."""

    name: str
    group: str
    line: str
    help: str
    kind: str
    program: str = "zotwise"
    words: Tuple[str, ...] = ()
    fixed: Tuple[str, ...] = ()
    params: Tuple[Param, ...] = ()
    tail: Tuple[str, ...] = ()
    tail_params: Tuple[Param, ...] = ()
    locks: str = "none"
    model_task: Optional[str] = None      # the [usage] task whose caps a start checks; None for no model work
    # False for a run whose model step comes after work that needs no model (fetching and scoring): it is not
    # refused at its task's cap, since that work still runs and the model step stops at the cap and names it.
    cap_at_start: bool = True
    # Why the action cannot be started at all for now (the PaperQA2 benchmark, whose model cannot run its agent);
    # "" when it can. Every caller is refused with this line; its dry run still works.
    parked: str = ""
    long: bool = False
    paid: str = ""
    # The config key that, set to batch_api, sends what is left to the Batch API at a usage limit even on the
    # subscription route (ingest extract_fallback, summaries summary_fallback, equations equations_fallback, weekly
    # and explore triage triage_fallback); "" when no config key does. The app counts such a start as paid.
    fallback_key: str = ""
    network: bool = False                 # talks to a service beyond localhost
    warning: str = ""
    cli: Tuple[str, ...] = ()             # the CLI command it covers, for the coverage test; zotwise's words
    no_chat: bool = False                 # a read action kept from chat all the same
    one_of: Tuple[str, ...] = ()          # exactly one of these parameters must be given

    @property
    def dry(self) -> bool:
        """It carries a dry-run flag and writes nothing."""
        return self.kind == "read" and any(f in DRY_FLAGS for f in (*self.fixed, *self.tail))

    @property
    def route(self) -> bool:
        """It has a Batch API route (or only one)."""
        return self.paid != ""

    @property
    def chat(self) -> bool:
        """A chat may run it: it writes nothing, reaches no outside service, starts no model work and no paid
        request."""
        return (self.kind == "read" and not self.network and self.model_task is None and self.paid == ""
                and not self.no_chat)

    @property
    def covers(self) -> Tuple[str, ...]:
        return self.cli or (self.words if self.program == "zotwise" else ())

    def all_params(self) -> Tuple[Param, ...]:
        return self.params + self.tail_params

    def argv(self, given: Mapping[str, Any], caps: Mapping[str, int], prefix: Sequence[str],
             forced: Sequence[str] = ()) -> Tuple[List[str], Dict[str, Any]]:
        """(argv, the checked values). `prefix` runs zotwise (`uv run --directory REPO zotwise`) or bash for a
        script; `forced` goes where zotwise's own options go (after the tail for a script that runs
        zotwise)."""
        if self.one_of and sum(given.get(k) not in (None, "", []) for k in self.one_of) != 1:
            raise ParamError(f"give exactly one of {', '.join(self.one_of)}")
        # Checked against every parameter first: split into head and tail, an unknown name would be refused
        # against the tail alone and the message would leave out the head's names.
        known = {q.name for q in self.all_params()}
        unknown = sorted(set(given) - known)
        if unknown:
            raise ParamError(f"unknown parameter(s) {', '.join(unknown)}; this action takes "
                             f"{', '.join(sorted(known)) or 'none'}")
        head_given = {k: v for k, v in given.items() if k in {q.name for q in self.params}}
        tail_given = {k: v for k, v in given.items() if k not in head_given}
        head, checked = build_args(self.params, head_given, caps)
        tail, checked_tail = build_args(self.tail_params, tail_given, caps)
        program = [*prefix] if self.program == "zotwise" else [*prefix, str(REPO_ROOT / self.program)]
        argv = [*program, *self.words, *self.fixed, *head, *self.tail, *tail, *forced]
        return argv, {**checked, **checked_tail}

    def describe(self) -> Dict[str, Any]:
        """The action as `control actions --json` and the app show it."""
        return {"name": self.name, "group": self.group, "line": self.line, "help": self.help, "kind": self.kind,
                "warning": self.warning, "params": [q.describe() for q in self.all_params()],
                "locks": self.locks, "model_work": self.model_task is not None, "model_task": self.model_task,
                "long": self.long, "route": self.route, "paid": self.paid, "fallback_key": self.fallback_key,
                "network": self.network,
                "chat": self.chat, "dry_run": self.dry, "one_of": list(self.one_of), "parked": self.parked,
                "command": self.command_line()}

    def command_line(self) -> str:
        """The command it runs, for reading only (never executed as a string)."""
        program = "zotwise" if self.program == "zotwise" else self.program
        parts = [program, *self.words, *self.fixed, *(f"<{q.name}>" for q in self.params), *self.tail,
                 *(f"<{q.name}>" for q in self.tail_params)]
        return " ".join(parts)


def p(name: str, kind: str, help: str, flag: str = "", **kw: Any) -> Param:
    """A parameter, shorter to write in the catalogue."""
    return Param(name=name, kind=kind, help=help, flag=flag, **kw)


def dry(action: Action, name: str = "", flag: str = "--dry-run", long: bool = False, note: str = "",
        keep: Sequence[str] = ()) -> Action:
    """The dry-run twin of a write action: the same command with its dry-run flag, writing nothing, taking no
    lock, starting no model work and sending no paid request. `keep` names the parameters it takes (default:
    all but the route and the caps, whose values only matter to a real start)."""
    names = set(keep) if keep else {q.name for q in action.all_params()} - {"route", "usd_total", "five_hour_max",
                                                                            "weekly_max"}
    loose = tuple(replace(q, cap="", required=q.required and q.name in names) for q in action.params
                  if q.name in names)
    loose_tail = tuple(replace(q, cap="", required=q.required and q.name in names) for q in action.tail_params
                       if q.name in names)
    text = note or ("This is the dry run: it shows what the real action would do, sends nothing and changes "
                    "nothing.")
    return replace(action, name=name or f"{action.name}.dry_run", line=f"{action.line} (dry run)",
                   help=f"{action.help} {text}", kind="read", fixed=(*action.fixed, flag), params=loose,
                   tail_params=loose_tail, locks="none", model_task=None, long=long, paid="", fallback_key="", warning="",
                   parked="")


def default_prefix() -> List[str]:
    """How zotwise is run: `uv run --directory REPO zotwise`, uv by its full path when found (launchd and the
    app start processes with a short PATH)."""
    return [shutil.which("uv") or "uv", "run", "--directory", str(REPO_ROOT), "zotwise"]


def script_prefix() -> List[str]:
    return [shutil.which("bash") or "/bin/bash"]


