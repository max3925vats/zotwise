"""The map commands that change the map file: build, name, place and regroup. Each takes the library lock, reads
the corpus database and saves the map in one step. Only naming starts a model session (the pinned map-concepts
skill, on the subscription, under the `map` task's usage caps)."""

import json
import logging
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, List, Optional, Sequence, TextIO, Tuple

from ..config import Config
from ..console import alert, progress, result, say
from ..experiment.plan import skill_hash
from ..ingest.extract import Extractor, utc_iso, utc_stamp
from ..ingest.protected import protected_paths
from ..ingest.report import append_log
from ..ingest.transcript import login_stop
from ..logs.slim import slim_after_session
from ..refusal_fallback import Model, label
from ..exit_codes import EXIT_LIMIT, EXIT_UNREACHABLE
from ..run_lines import result_line, start_line, usage_line
from ..session_tmp import session_tmp
from ..skill_session import AUTH, OK, REFUSED, USAGE_LIMIT, SessionResult
from .grouping import Grouping, group_hubs
from .inputs import MapInputs, read_inputs
from .model import ConceptMap, Group, MapError
from .naming import SESSION, apply_names, check_reply, due, first_groups, skill_tag, write_inputs
from .note_files import write_notes
from .notes import all_notes, view
from .place import Changes, fold_in
from .meaning import dry_run_lines
from .step import current, meaning_for
from .store import load, save

logger = logging.getLogger(__name__)
Usage = Callable[[], Optional[str]]


@dataclass(frozen=True)
class NameOptions:
    model: str
    effort: str
    fallback: Tuple[Model, ...] = ()
    usage: Optional[Usage] = None


def grouping_lines(g: Grouping, cmap: ConceptMap, inputs: MapInputs) -> List[str]:
    members = cmap.members()
    sizes = sorted((len(members[x.id]) for x in cmap.groups), reverse=True)
    main = len(inputs.main_keys())
    placed = len({k for ks in members.values() for k in ks})
    return [f"Groups: {len(cmap.groups)} (sizes {', '.join(map(str, sizes))})",
            f"Hubs with {inputs.min_papers} or more papers: {main}; placed {placed}, unplaced {main - placed}",
            f"Split once more (over the size cap): {g.split}; moved into their broader hub's group: {g.moved_by_links}"]


def change_lines(changes: Changes) -> List[str]:
    return [f"New groups: {len(changes.appear)}; retired: {len(changes.gone)}; kept for their pins: "
            f"{len(changes.kept_for_pins)}; hubs whose groups change: {len(changes.moves)}"]


def build(cfg: Config, inputs: MapInputs, out: TextIO, dry_run: bool = False) -> Tuple[ConceptMap, Grouping, Changes]:
    """Group from scratch and fold the result into the current map (user edits kept). Saves unless `dry_run`."""
    g = group_hubs(inputs)
    old = load(cfg.map_path)
    cmap, changes = fold_in(old, g, inputs)
    say("\n".join(grouping_lines(g, cmap, inputs) + change_lines(changes)), out)
    if not dry_run:
        save(cfg.map_path, cmap)
        say(f"Saved {cfg.map_path}", out)
    return cmap, g, changes


def render_map_notes(cfg: Config, cmap: ConceptMap, inputs: MapInputs, out: TextIO) -> int:
    """Write the map's index notes now, so the map can be opened at once; hub notes get their Map: line at the
    next render."""
    report = write_notes(cfg.vault_root / cfg.map_dir, all_notes(view(cmap, inputs, cfg.map_dir)))
    say(f"Map notes: {report.line()} ({cfg.map_dir})", out)
    say("Hub notes show their Map: line after the next render (`zotwise all`, or the weekly run).", out)
    return 1 if report.failed else 0


def _session(cfg: Config, cmap: ConceptMap, inputs: MapInputs, groups: Sequence[Group], unplaced: Sequence[str],
             run_id: str, opts: NameOptions, extractor: Extractor, skill_dir: Path) -> SessionResult:
    built = session_tmp(cfg.data_dir) / f"map-{run_id}-inputs"
    logs = cfg.data_dir / "logs" / "map"
    try:
        sizes = write_inputs(built, cmap, groups, inputs, unplaced)
        say_sizes = ", ".join(f"{k} {v // 4} tokens" for k, v in sizes.items())
        logger.info("map naming inputs: %s", say_sizes)
        log = logs / f"{run_id}.log"
        with progress(None, "map naming session"):
            res = SESSION.run(built, session_tmp(cfg.data_dir) / f"map-{run_id}", log, protected_paths(cfg),
                              opts.model, opts.effort, extractor, skill_dir)
        slim_after_session(log, cfg.keep_full_transcripts)
    finally:
        shutil.rmtree(built, ignore_errors=True)
    if res.proposals is not None:
        (logs / f"{run_id}.names.json").write_text(res.proposals, encoding="utf-8")
    return res


def usage_text(res: SessionResult) -> str:
    u = res.usage or {}
    return (f"Tokens: input {u.get('input_tokens')}, cache write {u.get('cache_creation_input_tokens')}, "
            f"cache read {u.get('cache_read_input_tokens')}, output {u.get('output_tokens')}; "
            f"turns {u.get('num_turns')}; cost {u.get('total_cost_usd')} USD; {res.seconds}s")


def name_groups(cfg: Config, cmap: ConceptMap, inputs: MapInputs, groups: Sequence[Group], out: TextIO,
                opts: NameOptions, extractor: Extractor, skill_dir: Path, unplaced: Sequence[str] = (),
                run_id: str = "") -> Tuple[int, Optional[ConceptMap]]:
    """One naming session over `groups` (and suggested places for `unplaced`), then one per refusal fallback model
    while refused. Returns (exit code, the named map or None when nothing checked out). Nothing is saved here."""
    run_id = run_id or utc_stamp()
    tag = skill_tag(skill_dir)
    models: List[Model] = [(opts.model, opts.effort), *[m for m in opts.fallback if m != (opts.model, opts.effort)]]
    named: Optional[ConceptMap] = None
    code = 1
    for k, (model, effort) in enumerate(models):
        why = opts.usage() if opts.usage is not None else None
        if why is not None:
            alert(f"Stopped: {why}", out)
            return EXIT_LIMIT, None
        rid = run_id if k == 0 else f"{run_id}-fallback{k}"
        if k:
            say(f"Refusal fallback: naming run {rid} on {label((model, effort))}", out)
        say(f"Naming run {rid}: skill {tag} ({skill_hash(skill_dir)[:8]}), {len(groups)} groups"
            + (f", {len(unplaced)} unplaced hubs" if unplaced else ""), out)
        say(start_line(model, effort), out)
        started = utc_iso()
        res = _session(cfg, cmap, inputs, groups, unplaced, rid, replace(opts, model=model, effort=effort),
                       extractor, skill_dir)
        reason = res.reason
        if res.outcome == OK:
            try:
                checked = check_reply(res.proposals or "", groups, {a.id for a in cmap.areas}, unplaced,
                                      {g.id for g in cmap.groups})
                named = apply_names(cmap, checked, tag)
                code = 0
            except MapError as exc:
                res.outcome, reason = "failed", f"{exc}; nothing saved"
        append_log(cfg.data_dir / "run_log.jsonl", {
            "type": "map-name", "run_id": rid, "started": started, "ended": utc_iso(), "outcome": res.outcome,
            "reason": reason, "model": model, "effort": effort, "skill": tag, "skill_hash": skill_hash(skill_dir),
            "served": res.served, "groups": len(groups), "unplaced": len(unplaced), "usage": res.usage,
            "seconds": res.seconds, "tool_warning": res.tool_warning})
        say(f"Naming {res.outcome}" + (f" ({reason})" if reason else ""), out)
        say(usage_text(res), out)
        if res.outcome == AUTH:
            say(login_stop("the naming session", res.limit_text or ""), out)
            return EXIT_UNREACHABLE, None
        if res.outcome == USAGE_LIMIT:
            return EXIT_LIMIT, None
        if res.outcome != REFUSED:
            break
    if (line := usage_line(cfg.data_dir)) is not None:
        say(line, out)
    return code, named


def try_names(cfg: Config, inputs: MapInputs, n: int, out: TextIO, opts: NameOptions, extractor: Extractor,
              skill_dir: Path) -> int:
    """The small check: name the first `n` machine groups of the map (or of a fresh grouping when there is no map
    yet) and print the names. The map file is never written; the reply is kept in the run's log folder."""
    cmap = load(cfg.map_path)
    if cmap is None:
        cmap, _ = fold_in(None, group_hubs(inputs), inputs)
        say(f"No map file: trying on a fresh grouping of {len(cmap.groups)} groups (not saved).", out)
    groups = first_groups(cmap, n)
    run_id = f"{utc_stamp()}-try"
    code, named = name_groups(cfg, cmap, inputs, groups, out, opts, extractor, skill_dir, run_id=run_id)
    if named is None:
        return code
    members = named.members()
    rows = []
    for g in (named.group(x.id) for x in groups):
        assert g is not None
        top = sorted(members[g.id], key=lambda k: (-inputs.hubs[k].papers, k))[:5]
        tops = [inputs.hubs[k].canonical for k in top]
        rows.append({"id": g.id, "name": g.name, "area": g.area, "description": g.description,
                     "hubs": len(members[g.id]), "top_hubs": tops})
        say(f"  {g.id}: {g.name} [{g.area}] ({len(members[g.id])} hubs; {', '.join(tops)})", out)
        say(f"    {g.description}", out)
    path = cfg.data_dir / "logs" / "map" / f"{run_id}.check.json"
    path.write_text(json.dumps(rows, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    result(result_line(f"{len(rows)} groups named in the check; map not changed; {path}", cfg.data_dir), out)
    return code


def name_plan(cfg: Config, inputs: MapInputs, out: TextIO, opts: NameOptions, try_n: Optional[int] = None,
              rename_machine: bool = False) -> int:
    """What `map name` would send, read the same way the real run reads it, and nothing written: no session, no
    check file, no map file, no notes."""
    cmap = load(cfg.map_path)
    if try_n is not None:
        if cmap is None:
            cmap, _ = fold_in(None, group_hubs(inputs), inputs)
            say(f"No map file: the check would name a fresh grouping of {len(cmap.groups)} groups.", out)
        groups, unplaced = first_groups(cmap, try_n), []
    else:
        if cmap is None:
            alert("No map yet: run `zotwise map build` first.", out)
            return 1
        cmap, _ = current(cmap, inputs, cfg.index_dir, cfg.map_place_min_share, meaning_for(cfg))
        groups, unplaced = due(cmap, rename_machine), list(cmap.unplaced)
    members = cmap.members()
    say(f"Would name {len(groups)} groups" + (f", with {len(unplaced)} unplaced hubs to place" if unplaced else "")
        + (" into a check file (the map is not changed)" if try_n is not None else "") + ":", out)
    for g in groups:
        top = sorted(members.get(g.id, ()), key=lambda k: (-inputs.hubs[k].papers if k in inputs.hubs else 0, k))
        tops = ", ".join(inputs.hubs[k].canonical for k in top[:3] if k in inputs.hubs)
        say(f"  {g.id} ({len(members.get(g.id, ()))} hubs; {tops})", out)
    if groups:
        say(f"Naming would use {label((opts.model, opts.effort))} in one session.", out)
    say("DRY RUN: nothing written, no model started.", out)
    result(f"done: dry run, {len(groups)} groups would be named", out)
    return 0


def name_and_save(cfg: Config, inputs: MapInputs, out: TextIO, opts: NameOptions, extractor: Extractor,
                  skill_dir: Path, rename_machine: bool = False) -> int:
    """Name the groups due (unnamed machine groups, or every machine group) and save the map once checked."""
    cmap = load(cfg.map_path)
    if cmap is None:
        alert("No map yet: run `zotwise map build` first.", out)
        return 1
    cmap, _ = current(cmap, inputs, cfg.index_dir, cfg.map_place_min_share, meaning_for(cfg))
    groups = due(cmap, rename_machine)
    if not groups:
        say("Every machine group has a name: nothing to name (`--machine` names them all again).", out)
        return 0
    code, named = name_groups(cfg, cmap, inputs, groups, out, opts, extractor, skill_dir, list(cmap.unplaced))
    if named is None:
        return code
    save(cfg.map_path, named)
    still = len(named.unplaced)
    result(result_line(f"{len(groups)} groups named, {len(cmap.unplaced) - still} unplaced hubs placed, "
                       f"{still} still unplaced", cfg.data_dir), out)
    return render_map_notes(cfg, named, inputs, out) or code


def place(cfg: Config, inputs: MapInputs, out: TextIO, dry_run: bool = False) -> int:
    """Place new hubs without a model (what every render does) and re-render the map notes."""
    cmap = load(cfg.map_path)
    if cmap is None:
        alert("No map yet: run `zotwise map build` first.", out)
        return 1
    before = set(cmap.unplaced)
    new_map, res = current(cmap, inputs, cfg.index_dir, cfg.map_place_min_share, meaning_for(cfg))
    say(f"Placed: {len(res.placed)} ({len(res.by_meaning)} by meaning); unplaced: {len(res.unplaced)} "
        f"({len([k for k in res.unplaced if k not in before])} new); placements dropped (hub gone or now sparse): "
        f"{len(res.dropped)}", out)
    if res.by_meaning:
        say(f"Placed by meaning (bar {cfg.map_place_min_similarity:.2f}):", out)
        names = {g.id: g.name or g.id for g in new_map.groups}
        canonical = {k: h.canonical for k, h in inputs.hubs.items()}
        for line in dry_run_lines(res.by_meaning, canonical, names):
            say(line, out)
    if dry_run:
        say("DRY RUN: the map file and the notes are unchanged.", out)
        return 0
    save(cfg.map_path, new_map)
    return render_map_notes(cfg, new_map, inputs, out)


def corpus_inputs(cfg: Config) -> MapInputs:
    return read_inputs(cfg.corpus_db_path, cfg.summary_min_papers)
