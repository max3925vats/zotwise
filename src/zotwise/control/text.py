"""The human lines of `zotwise control`: a status snapshot, the action list, one action's help, jobs. The same
data goes out whole with --json; these keep to what a person scans."""

from typing import Any, Dict, List

from .model import Action, Group

__all__ = ["action_lines", "actions_lines", "holds_lines", "job_lines", "status_lines"]


def _section(snap: Dict[str, Any], name: str) -> Any:
    part = snap.get(name) or {}
    return part.get("value") if part.get("ok") else None


def _pct(w: Dict[str, Any]) -> str:
    """A window without a current reading is unknown, never 0 percent."""
    return "unknown" if w["pct"] is None else f"{w['pct']}% (resets {w['resets']})"


def _failed(snap: Dict[str, Any]) -> List[str]:
    return [f"  {name}: could not be read ({part['error']})" for name, part in snap.items()
            if isinstance(part, dict) and part.get("ok") is False]


def status_lines(snap: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    locks = _section(snap, "locks")
    if locks is not None:
        held = [f"{d} held by {v['holder']} since {v['since']}" for d, v in locks.items()
                if isinstance(v, dict) and v.get("holder")]
        out.append("locks: " + ("; ".join(held) if held else "free"))
    running = _section(snap, "jobs")
    if running is not None:
        out.append("jobs: " + (", ".join(f"{j['id']} (pid {j['pid']})" for j in running) or "none running"))
    usage = _section(snap, "usage")
    if usage is not None:
        src = usage.get("from_log") or {}
        if usage.get("state") == "current":
            out.append(f"usage: 5-hour {_pct(usage['five_hour'])}, weekly {_pct(usage['weekly'])}")
        elif usage.get("state") == "stale":
            out.append(f"usage: no recent usage reading (the newest is from a {src.get('kind')} log written "
                       f"{src.get('written')}, past its reset)")
        else:
            out.append("usage: no recent usage reading (no session log holds one)")
        ingest = usage["caps"].get("ingest", {})
        out.append(f"  caps (ingest): 5-hour {ingest.get('five_hour_max')} ({ingest.get('five_hour_source')}), "
                   f"weekly {ingest.get('weekly_max')} ({ingest.get('weekly_source')})")
    corpus = _section(snap, "corpus")
    if corpus is not None:
        p = corpus["papers"]
        kinds = ", ".join(f"{n} {k}" for k, n in p["on_hold_by_kind"].items() if n)
        out.append(f"papers: {p['extracted']} extracted, {p['waiting'] if p['waiting'] is not None else '?'} "
                   f"waiting, {p['on_hold']} on hold" + (f" ({kinds})" if kinds else ""))
        out.append(f"  refusals: {p['refused_waiting']} refused and not extracted, {p['refused_then_extracted']} "
                   f"refused before and extracted since ({p['ever_refused']} ever refused)")
        out.append(f"  {p['extracted_with_other_model']} extracted with a model other than the configured "
                   f"{p['configured_model']} ({p['extracted_with_other_model_and_refused_before']} of them refused "
                   "before); refusal fallback " + (", ".join(p["refusal_fallback"]) or "off"))
        out.append(f"  database built {corpus['database']['built']}, last render {corpus['render']['last']}")
    concepts = _section(snap, "concepts")
    if concepts is not None:
        out.append(f"concepts: {concepts['summaries_due']} summaries due, {concepts['equations_due']} equations due "
                   f"({concepts['null_equations']} null), {concepts['merges_pending']} merges pending")
    disc = _section(snap, "discovery")
    if disc is not None:
        out.append(f"discovery: {disc['candidates']} candidates, about {disc['waiting_for_triage_about']} "
                   "waiting for triage")
    runs = _section(snap, "last_runs")
    if runs is not None:
        w, s = runs.get("weekly"), runs.get("sunday")
        out.append("last weekly run: " + (f"{w['started']}, {w['outcome']}" if w else "none"))
        out.append("last discovery run: " + (f"{s['started']}, {s['outcome'] or 'running or stopped'}" if s else "none"))
    sched = _section(snap, "schedules")
    if sched is not None:
        for name, v in sched.items():
            if v.get("on") is False and not v["installed"]:
                out.append(f"schedule {name}: off")
                continue
            out.append(f"schedule {name}: " + (f"installed, next {v['next']}" if v["installed"]
                                               else f"not installed, no next run (install: {v['fix']})"))
    notes = _section(snap, "notes")
    if notes is not None:
        out += [f"latest {k} note: {v}" for k, v in notes.items() if v]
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
                                     (a.kind, a.kind != "read")) if on]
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
        out.append(f"{j['id']}  {j['state']}{end}  ({j['caller']}; log {j['log']})")
    return out or ["no control jobs yet"]
