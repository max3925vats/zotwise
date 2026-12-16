"""A discovery run's outcome in parts: the feeds, the triage and the note.

A real run writes its `runs` row as it starts, with an empty `outcome`; the outcome is filled in when the feeds
finish (it moves the weekly window), hours before triage and the note, which go into `counts.triage` and
`counts.note` only when they end. So "ok" there says nothing about the rest of the run, and every screen reads the
three apart from here, for example `feeds ok · triage stopped at 72 of 310 (usage cap: ...) · no note`. An empty
outcome is a run still in its feeds while it lives, and one that died before they finished after. Nothing here reads
a store.
"""

from pathlib import PurePath
from typing import Any, Dict, Mapping, Optional

__all__ = ["FEEDS_STOPPED", "SEP", "run_outcome"]

SEP = " · "


# The feeds part of a run that died before its feeds finished: its row has no outcome and nothing holds it.
FEEDS_STOPPED = "stopped before the feeds finished"


def _feeds(outcome: str, live: bool = True) -> str:
    if not outcome:
        return "feeds running" if live else FEEDS_STOPPED
    if outcome.startswith("failed: "):
        return f"feeds failed ({outcome[len('failed: '):]})"
    return f"feeds {outcome}"


def _skip_reason(skipped: str) -> str:
    """The reason inside the note's skip line ("Triage skipped: <why>; the candidates wait ...")."""
    return skipped.split(": ", 1)[-1].split("; ", 1)[0]


def run_outcome(outcome: Optional[str], counts: Mapping[str, Any],
                triaged_now: Optional[int] = None, live: bool = True) -> Dict[str, Any]:
    """The parts of a run's outcome and the line every screen shows.

    `triaged_now`: verdicts the run has stored so far, for a run with no triage record yet (still triaging, or
    stopped before it could write one). `live`: the run still holds its lock or is waiting for usage. A run with no
    triage record that is not live was killed or stopped before triage could write one, so it reads "stopped",
    never "not finished" for days after; one with no outcome either died before its feeds finished."""
    tri = counts.get("triage")
    note = counts.get("note") or {}
    out: Dict[str, Any] = {"feeds": outcome or ("running" if live else "stopped"), "triaged": None, "of": None,
                           "why": "", "note": note.get("file") or None}
    if not outcome and not isinstance(tri, dict):
        # Still fetching: triage comes after the feeds.
        out["triage"] = "not started"
        triage = "triage not started"
    elif not isinstance(tri, dict):
        out["triage"] = "not finished" if live else "stopped"
        out["triaged"] = triaged_now
        triage = f"triage {out['triage']}" + (f" ({triaged_now} triaged)" if triaged_now else "")
    else:
        done = tri.get("triaged")
        after = tri.get("due_after")
        out["triaged"] = done
        out["of"] = done + after if isinstance(done, int) and isinstance(after, int) else None
        if tri.get("skipped"):
            out["triage"], out["why"] = "skipped", _skip_reason(str(tri["skipped"]))
            triage = f"triage skipped ({out['why']})"
        elif tri.get("stopped") or tri.get("code"):
            out["triage"] = "stopped"
            out["why"] = str(tri.get("stopped") or f"exit {tri.get('code')}")
            where = (f" at {done} of {out['of']}" if out["of"] is not None
                     else f" after {done}" if isinstance(done, int) else "")
            triage = f"triage stopped{where} ({out['why']})"
        else:
            out["triage"] = "done"
            triage = "triage done" + (f" ({done} triaged)" if isinstance(done, int) else "")
    name = note.get("name") or (PurePath(str(note["file"])).stem if note.get("file") else "")
    out["text"] = SEP.join([_feeds(outcome or "", live), triage, f"note {name}" if out["note"] else "no note"])
    return out
