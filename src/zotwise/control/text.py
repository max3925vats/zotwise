"""The human lines of `zotwise control`: a status snapshot, the action list, one action's help, jobs. The same
data goes out whole with --json; these keep to what a person scans."""

from typing import Any, Dict, List

from ..auto_log import GIVING_WAY
from .model import Action, Group

__all__ = ["action_lines", "actions_lines", "holds_lines", "job_lines", "status_lines"]


def _section(snap: Dict[str, Any], name: str) -> Any:
    part = snap.get(name) or {}
    return part.get("value") if part.get("ok") else None


def _pct(w: Dict[str, Any]) -> str:
    """A window without a current reading is unknown, never 0 percent; one whose reset has passed since the
    reading is a new window the reading cannot speak for."""
    if w["pct"] is not None:
        return f"{w['pct']}% (resets {w['resets']})"
    return "reset since the reading" if w.get("reset_since_reading") else "unknown"


def age(hours: Any) -> str:
    """"8 h ago", "2 min ago", "3 days ago": a reading's or a file's age in one short phrase."""
    if not isinstance(hours, (int, float)):
        return "at an unknown time"
    if hours < 1:
        return f"{max(int(round(hours * 60)), 0)} min ago"
    if hours < 48:
        return f"{int(round(hours))} h ago"
    return f"{int(hours // 24)} days ago"


def _old(hours: Any) -> str:
    """"20 h old": the age of a file a count is read from."""
    return age(hours).replace(" ago", " old")


def _usage(usage: Dict[str, Any]) -> List[str]:
    src = usage.get("from_log") or {}
    source = src.get("source") or src.get("kind") or "session"
    article = "an" if source[:1] in "aeiou" else "a"
    # The usage event carries no time of its own, and a log goes on being written after it: the age is the log's
    # last write, said as such, never as when the figures were read.
    read = f"from {article} {source} log last written {age(src.get('age_hours'))}"
    ingest = usage["caps"].get("ingest", {})
    if usage.get("state") == "current":
        line = f"usage: 5-hour {_pct(usage['five_hour'])}, weekly {_pct(usage['weekly'])}; {read}"
        line += "".join(f"; over the ingest {'5-hour' if w == 'five_hour' else w} cap"
                        for w in (usage.get("over") or {}).get("ingest", []))
    elif usage.get("state") == "stale":
        line = f"usage: no recent usage reading (the newest was {read}, past its reset)"
    else:
        line = "usage: no recent usage reading (no session log holds one)"
    if usage.get("rejected"):
        line += f"; rejected until {usage.get('rejected_until') or 'its reset'}"
    return [line, f"  caps (ingest): 5-hour {ingest.get('five_hour_max')} ({ingest.get('five_hour_source')}), "
                  f"weekly {ingest.get('weekly_max')} ({ingest.get('weekly_source')})"]


def _failed(snap: Dict[str, Any]) -> List[str]:
    return [f"  {name}: could not be read ({part['error']})" for name, part in snap.items()
            if isinstance(part, dict) and part.get("ok") is False]


def _zotwise_line(v: Dict[str, Any]) -> str:
    """The version and commit; when the files under src/ or scripts/ changed since this process started, the
    repository's commit and the fix."""
    loaded, now = v.get("loaded_commit"), v.get("commit")
    line = f"zotwise {v.get('version')} ({(loaded or 'no commit')[:7]})"
    if v.get("behind"):
        line += (f"; the code in the folder (src/ or scripts/, at {(now or 'no commit')[:7]}) changed since this "
                 "server started: restart the Claude app to load it")
    return line


def _weekly_state(w: Dict[str, Any]) -> str:
    """The last weekly run's outcome: its end line's, running, or stopped with no end line (its last line's time
    and the way to run it again); a run stopped by a signal gives the way to run it again too."""
    state = w.get("state")
    if state == "stopped":
        return f"{w['outcome']}, last line {w.get('last_line_at') or 'unknown'}; run {w.get('fix')}"
    if state == "running":
        return "running"
    # A run stopped by a signal has its end line, and nothing resumes it either.
    fix = f"; run {w['fix']}" if w.get("fix") else ""
    return (w.get("outcome") or "running or stopped (no end line)") + fix


def status_lines(snap: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    mine = _section(snap, "zotwise")
    if mine is not None:
        out.append(_zotwise_line(mine))
    locks = _section(snap, "locks")
    if locks is not None:
        held = [f"{d} held by {v['holder']} since {v['since']}" for d, v in locks.items()
                if isinstance(v, dict) and v.get("holder")]
        out.append("locks: " + ("; ".join(held) if held else "free"))
    running = _section(snap, "jobs")
    if running is not None:
        out.append("jobs: " + (", ".join(f"{j['id']} (pid {j['pid']})" for j in running) or "none running"))
    # A scheduled run waiting for usage holds no lock and is no job, yet it is not idle.
    for w in (_section(snap, "last_runs") or {}).get("waiting") or []:
        if w.get("kind") == "weekly_run":
            # No time to give: it goes on when that run ends.
            out.append(f"{GIVING_WAY} ({w['run']}): {w['message']}")
            continue
        what = "a lock" if w.get("kind") == "lock" else "usage"
        out.append(f"waiting for {what} ({w['run']}): until {str(w['until']).replace('T', ' ')[:16]}, {w['message']}")
    usage = _section(snap, "usage")
    if usage is not None:
        out += _usage(usage)
    corpus = _section(snap, "corpus")
    if corpus is not None:
        p = corpus["papers"]
        kinds = ", ".join(f"{n} {k}" for k, n in p["on_hold_by_kind"].items() if n)
        inv, state = p.get("inventory_age_hours"), p.get("state_age_hours")
        queued = f"{p['waiting'] if p['waiting'] is not None else '?'} waiting" + \
            (f" (Zotero snapshot {_old(inv)})" if inv is not None else "")
        on_hold = f"{p['on_hold']} on hold" + (f" (state {_old(state)})" if state is not None else "")
        out.append(f"papers: {p['extracted']} extracted, {queued}, {on_hold}" + (f"; {kinds}" if kinds else ""))
        out.append(f"  refusals at this skill version: {p['refused_waiting']} not extracted, "
                   f"{p['refused_then_extracted']} extracted (at any version) ({p['ever_refused']} in all)")
        per_model = ", ".join(f"{m} {n:,}" for m, n in p["extracted_by_model"].items()) or "none recorded"
        out.append(f"  extracted per model: {per_model} (configured {p['configured_model']}); refusal fallback "
                   + (", ".join(p["refusal_fallback"]) or "off"))
        # A time zotwise has no record of reads as such, never "None".
        built = corpus["database"]["built"]
        last = corpus["render"]["last"]
        out.append(f"  database {f'built {built}' if built else 'not built yet'}, "
                   f"last render {last or 'not recorded yet'}")
    concepts = _section(snap, "concepts")
    if concepts is not None:
        refused = concepts.get("summaries_refused")
        out.append(f"concepts: {concepts['summaries_due']} summaries due"
                   + (f" (not counting {refused} refused hubs)" if refused else "")
                   + f", {concepts['equations_due']} equations due ({concepts['null_equations']} left empty by "
                     f"extraction: {concepts.get('equations_stored', '?')} with a stored answer, "
                     f"{concepts.get('equations_no_page_or_pdf', '?')} without a page or PDF), "
                     f"{concepts['merges_pending']} merges pending")
    disc = _section(snap, "discovery")
    if disc is not None:
        waiting = disc.get("waiting_for_triage")
        out.append(f"discovery: {disc['candidates']} candidates, "
                   + (f"{waiting} waiting for triage" if waiting is not None else "waiting for triage unknown "
                      "(no store, no bar or no triage tables yet)"))
        held = disc.get("held_out_of_weekly")
        if held:
            run = disc.get("held_explore_run")
            out.append(f"  {held} held out of weekly triage ({disc.get('held_above_bar', 0)} above the bar)"
                       + (f", in the explore run '{run}'" if run else ""))
        out.append(f"  {disc.get('explore_only', 0)} explore only, {disc.get('backlog_only', 0)} backlog or "
                   "backfill only (not in the weekly queue)")
    runs = _section(snap, "last_runs")
    if runs is not None:
        w, s = runs.get("weekly"), runs.get("sunday")
        out.append("last scheduled ingest: " + (f"{w['started']}, {_weekly_state(w)}" if w else "none"))
        if s:
            when = str(s.get("started_local") or s["started"]).replace("T", " ")[:16]
            parts = (s.get("parts") or {}).get("text") or s["outcome"]
            out.append(f"last scheduled discovery: {when}: {parts}")
        else:
            out.append("last scheduled discovery: none")
    sched = _section(snap, "schedules")
    if sched is not None:
        for name, v in sched.items():
            if v.get("on") is False and not v["installed"]:
                out.append(f"schedule {name}: off")
                continue
            if not v["installed"]:
                out.append(f"schedule {name}: not installed, no next run (install: {v['fix']})")
                continue
            # An installed agent whose own time cannot be read has no known next start.
            line = f"schedule {name}: installed, next {v['next'] or 'unknown'}"
            if v.get("fix") and v.get("installed_when") and v["installed_when"] != v["when"]:
                # launchd keeps the time it was installed with until the agent is installed again.
                line += f" (installed for {v['installed_when']}, config says {v['when']}: run {v['fix']})"
            elif v.get("fix"):
                line += f" (fix: {v['fix']})"
            out.append(line)
    notes = _section(snap, "notes")
    if notes is not None:
        for kind, label in (("weekly", "weekly"), ("sunday", "discovery")):
            if kind in notes:
                state = notes.get(f"{kind}_state")
                out.append(f"latest {label} note: " + (notes[kind] or f"none ({state or 'none written'})"))
    return out + _failed(snap)


def holds_lines(found: Dict[str, Any]) -> List[str]:
    out = [f"{h['key']}  {h['kind']}: {h['reason']}; clear with {h['clear_with']}" for h in found.get("holds", [])]
    refusals = found.get("refusals_ever", [])
    if refusals:
        waiting = sum(1 for r in refusals if not r["extracted_since"])
        out.append(f"refusals on record: {len(refusals)}, {waiting} still waiting, {len(refusals) - waiting} "
                   "extracted since (--json lists them)")
    return out or ["no holds"]


def actions_lines(groups: List[Group], actions: List[Action]) -> List[str]:
    out: List[str] = []
    for g in groups:
        mine = [a for a in actions if a.group == g.name]
        if not mine:
            continue
        out.append(f"{g.name}: {g.title}")
        for a in mine:
            marks = [m for m, on in (("chat", a.chat), ("long", a.long), ("model", a.model_task is not None),
                                     ("network", a.network), ("paid", a.paid != ""), (a.kind, a.kind != "read"),
                                     ("parked", bool(a.parked)))
                     if on]
            out.append(f"  {a.name:<34} {a.line}" + (f"  [{', '.join(marks)}]" if marks else ""))
    return out


def action_lines(action: Action, help_text: str) -> List[str]:
    out = [f"{action.name}: {action.line}", "", action.help]
    if action.warning:
        out += ["", f"warning: {action.warning}"]
    out += ["", f"kind {action.kind}; locks {action.locks}; " + ("long (a job)" if action.long else "short") +
            ("; starts model work" if action.model_task else "") + ("; chat may dry-run it" if action.chat else "")]
    params = action.all_params()
    if params:
        out.append("parameters (--param NAME=VALUE):")
        for q in params:
            d = q.describe()
            extra = [f"default {d['default']}" if d.get("default") not in (None, False) else "",
                     "required" if d.get("required") else "", f"capped by [control] {d['cap']}" if d.get("cap") else "",
                     "repeatable" if d.get("many") else ""]
            out.append(f"  {q.name} ({q.kind}): {q.help}" + (f" [{', '.join(x for x in extra if x)}]"
                                                             if any(extra) else ""))
    out += ["", f"runs: {action.command_line()}"]
    if help_text:
        out += ["", help_text]
    return out


def job_lines(rows: List[Dict[str, Any]]) -> List[str]:
    out = []
    for j in rows:
        end = f", exit {j['exit_code']} at {j['ended']}" if j["exit_code"] is not None else ""
        # A stopped job's words say how it stopped (`stopped at a usage cap`); otherwise its result, so a job
        # that exited 3 never reads `finished` as its process state would.
        result = j.get("result")
        word = j.get("result_why") if result == "stopped" else result
        out.append(f"{j['id']}  {word or j['state']}{end}  ({j['caller']}; log {j['log']})")
    return out or ["no control jobs yet"]
