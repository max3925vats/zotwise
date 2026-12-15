"""`zotwise check [--items KEY ...] [--dry-run] [--suspects]`.

A real check (and `--dry-run --suspects`) refuses with one line while any threshold is unset; a plain dry run
reports anyway and says a real check would refuse. Otherwise takes the library lock, checks every extracted paper
whose newest extraction or PDF changed since it was last checked (all of them once the thresholds change; with
--items it then refuses, exit 1, and changes nothing, since the reset would drop every other paper's results),
recomputes duplicates over the library, prints counts per outcome and the suspect list, and appends one `check`
line to run_log.jsonl for the weekly note. Writes only `data/checks.sqlite`, the run log and that line.
"""

import io
import json
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Set, TextIO, Tuple

from ..cli_args import Parser
from ..config import Config, ConfigError, load_config
from ..console import alert, cut, examples, progress, run_console, run_id_for, say
from ..eligibility import WHY, Library, load_library
from ..lock import LIBRARY, LockHeld, locks
from ..exit_codes import EXIT_LOCK, EXIT_UNSET
from ..ingest import state as ingest_state
from ..render.errors import RenderError
from . import pool, store
from .hubs import hub_line
from .attachments import TITLE_NOT_FOUND
from .pages import PdfUnavailable, item_text
from .quotes import FLAGGED, FOUND, NOT_FOUND, NUMBER_MISMATCH, OUTCOMES, PAGE_OUT_OF_RANGE
from .rows import FIELDS, PARAMETERS, Thresholds, check_paper, dict_items, thresholds

REFUSED = ("zotwise check: the check thresholds are not set yet; run `zotwise check calibrate` and set them "
           "in config.toml")
# How many of a suspect's not_found rows the report lists under it.
FLAG_ROWS_SHOWN = 2
# --items after the thresholds or match rules changed: a reset would delete every paper's results and recheck only
# the listed ones, so the stored results stay until a full check redoes them all.
ITEMS_REFUSED = ("check --items refused: the thresholds or match rules changed since the stored results; "
                 "run a full `zotwise check` first")


@dataclass
class Report:
    run_id: str
    started: str
    checked: List[str] = field(default_factory=list)
    up_to_date: int = 0
    not_checked: Dict[str, str] = field(default_factory=dict)      # key -> why
    suspects: List[str] = field(default_factory=list)
    new_suspects: List[str] = field(default_factory=list)
    flagged_rows: int = 0                                          # in this run's papers
    flagged_keys: List[str] = field(default_factory=list)
    # Rows citing only pages the PDF does not have, in this run's papers: a sign of a wrong page reading or the
    # wrong file, counted apart from flagged rows for the weekly note.
    out_of_range_rows: int = 0
    out_of_range_keys: List[str] = field(default_factory=list)

    def add(self, key: str, outcomes: List[str]) -> None:
        """One checked paper's row outcomes into the run's tallies."""
        self.checked.append(key)
        flagged = sum(1 for o in outcomes if o in FLAGGED)
        self.flagged_rows += flagged
        if flagged:
            self.flagged_keys.append(key)
        beyond = outcomes.count(PAGE_OUT_OF_RANGE)
        self.out_of_range_rows += beyond
        if beyond:
            self.out_of_range_keys.append(key)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Rule changes that change row outcomes without a threshold changing (such as the number reading fixes): a
# new value here makes every stored outcome due again, as new thresholds do.
MATCH_RULES = 2
# Quote outcomes that mean the quote was scored on a readable page: the denominator of the suspect share.
_SCORED_QUOTE = (FOUND, NUMBER_MISMATCH, NOT_FOUND)


def _threshold_key(t: Thresholds) -> str:
    """What decides row outcomes. The suspect rule's values are left out: they act on stored outcomes, so a
    change to them needs no paper checked again."""
    values = {k: v for k, v in asdict(t).items() if not k.startswith("suspect_")}
    return json.dumps({**values, "match_rules": MATCH_RULES}, sort_keys=True)


def plan(lib: Library, done: Dict[str, Tuple[Optional[str], Optional[str]]], items: Optional[List[str]],
         report: Report) -> List[str]:
    """The papers due: extracted, eligible, and changed since their last check. Others are counted or named."""
    wanted = list(dict.fromkeys(items)) if items is not None else sorted(lib.records)
    due = []
    for key in wanted:
        if key not in lib.records:
            report.not_checked[key] = "not extracted"
        elif key not in lib.eligible:
            why = lib.why_out.get(key)
            report.not_checked[key] = WHY.get(why, why) if why else "not in the corpus"
        # An unknown current read hash (several PDFs, or an inventory from before sha256_read) cannot show a
        # change: the hash the last check read stands in, so only a new extraction makes the paper due.
        elif store.is_due(done, key, lib.read_hash.get(key) or (done.get(key) or (None, None))[0],
                          lib.extracted_at(key)):
            due.append(key)
        else:
            report.up_to_date += 1
    return due


def suspects(conn: sqlite3.Connection, t: Thresholds, released: Optional[Mapping[str, str]] = None,
             keep: Optional[Set[str]] = None) -> Dict[str, List[str]]:
    """Key -> why, for papers with a whole-paper failure only: wrong_pdf
    (unless `ingest release` accepted the very file checked), duplicate_content, or at least `suspect_rows`
    quotes not_found making up at least `suspect_share` of the paper's scored quotes. Number mismatches never
    count: most are text-layer faults. `released` maps a key to the sha256_read release accepted. With `keep`,
    papers outside it (no longer in the library, or no longer eligible) are left out; their stored rows stay, so
    a paper that comes back needs no new check."""
    # A quote row is a results row with a score (a number check has none); scored means on a readable page.
    counts: Dict[str, Tuple[int, int]] = {}
    for r in conn.execute(f"SELECT item_key, SUM(outcome = ?) missing, COUNT(*) scored FROM row_checks "
                          f"WHERE score IS NOT NULL AND outcome IN ({','.join('?' * len(_SCORED_QUOTE))}) "
                          "GROUP BY item_key", (NOT_FOUND, *_SCORED_QUOTE)):
        counts[r["item_key"]] = (r["missing"], r["scored"])
    out: Dict[str, List[str]] = {}
    for r in conn.execute("SELECT item_key, attachment_outcome, duplicate_of, sha256_read FROM paper_checks "
                          "ORDER BY item_key"):
        key = r["item_key"]
        if keep is not None and key not in keep:
            continue
        why = []
        if r["attachment_outcome"] == TITLE_NOT_FOUND and (released or {}).get(key) != r["sha256_read"]:
            why.append("wrong_pdf")
        if r["duplicate_of"]:
            why.append(f"duplicate_content of {r['duplicate_of'].replace(',', ', ')}")
        missing, scored = counts.get(key, (0, 0))
        if missing >= t.suspect_rows and missing >= t.suspect_share * scored:
            why.append(f"{missing} of {scored} quotes not_found")
        if why:
            out[key] = why
    return out


def _released(cfg: Config) -> Dict[str, str]:
    """The files `ingest release` accepted, from the state database opened read-only (empty without one)."""
    conn = ingest_state.open_readonly(cfg.state_path)
    try:
        return ingest_state.attachment_releases(conn)
    finally:
        if conn is not None:
            conn.close()


def _check_one(conn: sqlite3.Connection, lib: Library, key: str, t: Thresholds, report: Report) -> None:
    try:
        pdf = item_text(lib.snapshot[key])
    except PdfUnavailable as exc:
        report.not_checked[key] = str(exc)
        return
    record = lib.records[key]
    # The checks are against the PDF the extraction read. Eligibility already compared the hashes on
    # state's record; this compares the bytes actually read now.
    expected = lib.json_hash(key)
    if expected is not None and pdf.sha256_read != expected:
        report.not_checked[key] = "PDF differs from the one extracted from"
        return
    result = check_paper(lib.snapshot[key], record, pdf, t)
    a = result.attachment
    store.write_paper(conn, key, [(r.field, r.position, r.outcome, r.score, r.pages) for r in result.rows],
                      a.outcome if a else None, a.score if a else None, _now(), pdf.sha256_read,
                      lib.extracted_at(key))
    report.add(key, [r.outcome for r in result.rows])


def _write_one(conn: sqlite3.Connection, lib: Library, key: str, result: Tuple[str, Any], report: Report) -> None:
    """A worker's result for one paper, written as `_check_one` writes its own."""
    status, payload = result
    if status != pool.OK:
        report.not_checked[key] = payload if status == pool.NOT_CHECKED else f"check failed: {payload}"
        return
    rows, outcome, score, sha = payload
    store.write_paper(conn, key, rows, outcome, score, _now(), sha, lib.extracted_at(key))
    report.add(key, [r[2] for r in rows])


def _counts(conn: sqlite3.Connection, keys: Set[str]) -> str:
    counts = {o: 0 for o in OUTCOMES}
    for r in conn.execute("SELECT item_key, outcome FROM row_checks"):
        if r["item_key"] in keys:
            counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1
    return ", ".join(f"{o} {n}" for o, n in counts.items())


def _flag_lines(conn: sqlite3.Connection, lib: Library, key: str) -> List[str]:
    # The not_found rows, the ones the suspect rule counts (number mismatches do not).
    rows = conn.execute("SELECT field, position, outcome, pages_searched FROM row_checks WHERE item_key = ? AND "
                        "outcome = ? ORDER BY field DESC, position", (key, NOT_FOUND)).fetchmany(FLAG_ROWS_SHOWN)
    out = []
    for r in rows:
        items = dict_items(lib.records.get(key) or {}, FIELDS[r["field"]])
        row = items[r["position"] - 1] if r["position"] <= len(items) else {}
        claim = row.get("name") if r["field"] == PARAMETERS else row.get("claim")
        where = row.get("evidence_location") or "anywhere in the PDF"
        out.append(f"      {r['field']} {r['position']} {r['outcome']}: {str(claim or '')[:100]} ({where})")
    return out


def _suspect_lines(conn: sqlite3.Connection, lib: Library, found: Dict[str, List[str]]) -> List[str]:
    lines = [f"Suspects: {len(found)}"]
    for key, why in found.items():
        lines.append(f"  {key}  {lib.cite(key)}  {'; '.join(why)}")
        lines += _flag_lines(conn, lib, key)
    return lines


def _log_line(cfg: Config, report: Report) -> None:
    line = {"type": "check", "run_id": report.run_id, "started": report.started, "ended": _now(),
            "checked": report.checked, "not_checked": report.not_checked, "suspects": report.suspects,
            "new_suspects": report.new_suspects, "flagged_rows": report.flagged_rows,
            "flagged_keys": report.flagged_keys, "page_out_of_range_rows": report.out_of_range_rows,
            "page_out_of_range_keys": report.out_of_range_keys}
    with (cfg.data_dir / "run_log.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")


def run_check(cfg: Config, items: Optional[List[str]], dry_run: bool, keys_only: bool, out: TextIO) -> int:
    t = thresholds(cfg)
    # A dry run reads and reports, and plan() needs no threshold, so only a real check (and the stored suspects,
    # which the suspect rule decides) refuses before calibration.
    if t is None and not (dry_run and not keys_only):
        alert(REFUSED, out)
        return EXIT_UNSET
    report = Report(run_id=run_id_for("check"), started=_now())
    # --suspects prints keys alone, for scripts: the console's own lines (the log path among them) go only to the
    # run log, and the keys straight to `out`.
    with run_console(cfg.data_dir, report.run_id, io.StringIO() if keys_only else out):
        try:
            if dry_run and not keys_only:
                return _dry_run(cfg, items, t, report, out)
            assert t is not None
            if dry_run:
                return _stored_suspects(cfg, t, out)
            with locks(cfg.data_dir, (LIBRARY,), "check"):
                return _locked(cfg, items, t, report, keys_only, out)
        except LockHeld as exc:
            alert(str(exc), out)
            return EXIT_LOCK
        except RenderError as exc:
            alert(str(exc), out)
            return 1


def _stale(conn: sqlite3.Connection, t: Thresholds) -> bool:
    """Stored results decided under other thresholds or match rules. An empty store has nothing to redo."""
    if store.get_meta(conn, "thresholds") == _threshold_key(t):
        return False
    return conn.execute("SELECT 1 FROM paper_checks LIMIT 1").fetchone() is not None


def _dry_run(cfg: Config, items: Optional[List[str]], t: Optional[Thresholds], report: Report,
             out: TextIO) -> int:
    lib = load_library(cfg)
    conn = store.open_readonly(cfg.checks_path)
    done = store.checked(conn) if conn is not None else {}
    stale = conn is not None and t is not None and _stale(conn, t)
    if conn is not None:
        conn.close()
    say("DRY RUN: nothing written but this run's log.", out)
    if t is None:
        say("The check thresholds are not set yet, so a real check would refuse: run `zotwise check calibrate` "
            "and set them in config.toml.", out)
    if stale and items is not None:
        # What the real run would print, as this run's plan: it would refuse and change nothing.
        say(ITEMS_REFUSED, out)
        return 0
    if stale:
        say("The thresholds or match rules changed since the stored results: a full check resets them and "
            "checks every paper again.", out)
        done = {}
    due = plan(lib, done, items, report)
    say(f"Would check {len(due)} papers ({report.up_to_date} up to date, {len(report.not_checked)} not checkable)"
        + (f": {examples(due)}" if due else ""), out)
    for line in cut([f"  not checked {key}: {why}" for key, why in sorted(report.not_checked.items())]):
        say(line, out)
    say(hub_line(cfg), out)
    return 0


def _stored_suspects(cfg: Config, t: Thresholds, out: TextIO) -> int:
    """The suspect keys the last check stored, one per line, from the store opened read-only: a dry run checks
    nothing, so it can only report what is already recorded (none before the first check)."""
    conn = store.open_readonly(cfg.checks_path)
    if conn is None:
        return 0
    try:
        if _stale(conn, t):
            # Today's suspect rule on outcomes decided under other thresholds: the keys may not be what a full
            # check would now list. Said on stderr, so stdout stays keys only.
            alert("check --suspects: these results were stored under other thresholds or match rules; "
                  "run a full `zotwise check` to redo them", out)
        for key in suspects(conn, t, _released(cfg), load_library(cfg).eligible):
            out.write(key + "\n")
    finally:
        conn.close()
    return 0


def _locked(cfg: Config, items: Optional[List[str]], t: Thresholds, report: Report, keys_only: bool,
            out: TextIO) -> int:
    lib = load_library(cfg)
    conn = store.connect(cfg.checks_path)
    try:
        released = _released(cfg)
        # Taken before any reset, so a paper that was a suspect under the old thresholds and still is one counts
        # as known, not new.
        if items is not None and _stale(conn, t):
            alert(ITEMS_REFUSED, out)
            return 1
        before = set(suspects(conn, t, released, lib.eligible))
        if store.get_meta(conn, "thresholds") != _threshold_key(t):
            # New thresholds: every stored outcome was decided on others, so everything is due again.
            conn.execute("DELETE FROM paper_checks")
            conn.execute("DELETE FROM row_checks")
            store.set_meta(conn, "thresholds", _threshold_key(t))
        due = plan(lib, store.checked(conn), items, report)
        workers = pool.worker_count(cfg.check_workers)
        with progress(len(due), "papers") as bar:
            if workers > 1 and len(due) > 1:
                # Workers read and score; only this process writes, in queue order.
                tasks = [(lib.snapshot[k], lib.records[k], lib.json_hash(k), t) for k in due]

                def done(i: int, result: Tuple[str, Any]) -> None:
                    _write_one(conn, lib, due[i], result, report)
                    conn.commit()
                    bar.advance()

                pool.ordered(tasks, pool.check_task, workers, done)
            else:
                for key in due:
                    bar.active(key)
                    _check_one(conn, lib, key, t, report)
                    conn.commit()
                    bar.advance()
        store.write_duplicates(conn, lib.duplicates())
        conn.commit()
        found = suspects(conn, t, released, lib.eligible)
        report.suspects = sorted(found)
        report.new_suspects = sorted(set(found) - before)
        if keys_only:
            for key in found:
                out.write(key + "\n")
        else:
            say(f"Check: {len(report.checked)} papers checked, {report.up_to_date} up to date, "
                f"{len(report.not_checked)} not checked", out)
            for line in cut([f"  not checked {key}: {why}" for key, why in sorted(report.not_checked.items())]):
                say(line, out)
            say(f"Rows this run: {_counts(conn, set(report.checked))}", out)
            # Rows of papers that left the library are kept for their return, not counted.
            say(f"Rows, all checked papers: {_counts(conn, lib.eligible)}", out)
            for line in _suspect_lines(conn, lib, found):
                say(line, out)
            say(hub_line(cfg), out)
    finally:
        conn.close()
    _log_line(cfg, report)
    return 0


def run_main(argv: List[str], out: TextIO) -> int:
    parser = Parser(prog="zotwise check", description=__doc__.splitlines()[0])
    parser.add_argument("--items", nargs="+", metavar="KEY", help="only these papers (still only when changed)")
    parser.add_argument("--dry-run", action="store_true", help="list what would be checked; write nothing")
    parser.add_argument("--suspects", action="store_true", help="run the checks, then print only the suspect keys, one per line; "
                             "with -n, those the last check stored")
    args = parser.parse_args(argv)
    try:
        cfg = load_config()
    except ConfigError as exc:
        alert(f"{exc}", out)
        return 1
    return run_check(cfg, args.items, args.dry_run, args.suspects, out)


__all__ = ["EXIT_UNSET", "ITEMS_REFUSED", "REFUSED", "run_check", "run_main", "suspects"]
