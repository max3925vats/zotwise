"""A discovery run's outcome in parts: the feeds, the triage and the note.

A real run writes its `runs` row as it starts, with an empty `outcome`; the outcome is filled in when the feeds
finish (it moves the weekly window), hours before triage and the note, which go into `counts.triage` and
`counts.note` only when they end. So "ok" there says nothing about the rest of the run, and every screen reads the
three apart from here, for example `feeds ok · triage stopped at 72 of 310 (usage cap: ...) · no note`. An empty
outcome is a run still in its feeds while it lives, and one that died before they finished after. Only
`feed_failures` reads a store, one value.
"""

import sqlite3
from pathlib import PurePath
from typing import Any, Dict, List, Mapping, Optional, Sequence

__all__ = ["FEEDS_STOPPED", "GOOD_RUN", "SEP", "failed_feeds", "feed_failures", "feed_names", "feeds_outcome",
           "feeds_words", "good_run", "run_outcome"]

SEP = " · "


# The feeds part of a run that died before its feeds finished: its row has no outcome and nothing holds it.
FEEDS_STOPPED = "stopped before the feeds finished"


_PARTIAL, _FAILED = "partial: ", "failed: "

# The SQL test for a good run: its feeds finished, all of them (ok) or some (partial). A partial run moves the
# window like an ok one, since each failed feed keeps its own collected-through day and is asked from there next
# time. Every reader of "the last run" goes through this, so none of them holds the window back on one flaky feed.
GOOD_RUN = f"(outcome = 'ok' OR outcome LIKE '{_PARTIAL}%')"

# How a person reads a feed's name; a feed missing here is shown as it is.
_FEED_NAMES = {"journal": "Journals", "author": "Authors", "scholar_alert": "Scholar alerts", "topic": "Topics",
               "europepmc": "Europe PMC", "preprint": "Preprints", "s2_recs": "Semantic Scholar recommendations",
               "citation": "Citations", "s2_similar": "Semantic Scholar similar", "keyword": "Keywords"}


def feeds_outcome(failed: Sequence[str], asked: Sequence[str]) -> str:
    """A run's `runs` outcome from the feeds that failed: ok, partial (some failed, at least one finished) or
    failed (every feed it asked failed, the only case that leaves the window where it was)."""
    if not failed:
        return "ok"
    names = ", ".join(failed)
    return f"{_FAILED}{names}" if len(set(failed)) >= len(set(asked)) else f"{_PARTIAL}{names}"


def good_run(outcome: Optional[str]) -> bool:
    """Whether a run's outcome counts as a good run (the Python side of GOOD_RUN)."""
    return outcome == "ok" or bool(outcome and outcome.startswith(_PARTIAL))


def failed_feeds(outcome: Optional[str]) -> List[str]:
    """The feeds a partial or failed outcome names, in order; none for ok or an empty outcome."""
    for head in (_PARTIAL, _FAILED):
        if outcome and outcome.startswith(head):
            return [f.strip() for f in outcome[len(head):].split(",") if f.strip()]
    return []


def feed_names(feeds: Sequence[str]) -> str:
    """The feeds as a person reads them: "Europe PMC", "Journals and Europe PMC"."""
    names = [_FEED_NAMES.get(f, f) for f in feeds]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1] if names else ""


def feeds_words(outcome: str) -> str:
    """The feeds' outcome as a line says it: `ok`, `partial (europepmc failed)`, `failed: europepmc`."""
    if outcome.startswith(_PARTIAL):
        return f"partial ({outcome[len(_PARTIAL):]} failed)"
    return outcome


def feed_failures(conn: sqlite3.Connection, feed: str) -> int:
    """How many runs in a row (nightly or real) this feed has failed; 0 once it finishes."""
    try:
        row = conn.execute("SELECT value FROM store_state WHERE key = ?", (f"feed_failures:{feed}",)).fetchone()
    except sqlite3.OperationalError:
        return 0        # a store from before the table, opened read-only
    return int(row[0]) if row and str(row[0]).isdigit() else 0


def _feeds(outcome: str, live: bool = True) -> str:
    if not outcome:
        return "feeds running" if live else FEEDS_STOPPED
    if outcome.startswith(_FAILED):
        return f"feeds failed ({outcome[len(_FAILED):]})"
    return f"feeds {feeds_words(outcome)}"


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
