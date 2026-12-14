"""`zotwise refs resolve [--limit N]` and `zotwise refs status`.

Both read the Zotero snapshot <data_dir>/zotero/inventory.json (never Zotero itself) and the
newest-JSON-per-key corpus. Only `resolve` touches the network, and only Crossref and OpenAlex.
"""

import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO, Tuple

from ..cli_args import Parser
from ..console import CUT, alert, current, cut, examples, run_console, run_id_for, say, verbose_now
from ..config import Config, ConfigError, load_config
from ..lock import LIBRARY, LockHeld, locks
from ..exit_codes import EXIT_LOCK
from ..render.corpus import newest_per_key
from .client import NetworkError
from .run import make_clients, resolve, retracted_for, status

logger = logging.getLogger(__name__)


def snapshot_items(cfg: Config) -> List[Dict[str, Any]]:
    path = cfg.zotero_out_dir / "inventory.json"
    return json.loads(path.read_text(encoding="utf-8"))["items"]


def format_status(s: Dict[str, Any]) -> str:
    c, k, e = s["coverage"], s["key_citations"], s["edges"]
    lines = [f"OpenAlex coverage of the library ({c['library']} items): with a reference list {c['with_list']}, "
             f"without {c['without_list']} (of which not in OpenAlex {c['not_in_openalex']}), "
             f"no DOI {c['no_doi']}, not fetched yet {c['not_fetched']}",
             f"Key citations ({k['total']}, {s['unique_strings']} distinct strings): resolved {k['matched']}, "
             f"unmatched {k['unmatched']}, pending {k['pending']}",
             f"In-library edges: OpenAlex only {e['openalex_only']}, key only {e['key_only']}, both {e['both']}; "
             f"key citations to DOIs outside the library {e['outside_library_dois']}"]
    papers = s["per_paper"]
    if not verbose_now():
        # The five papers with the largest unmatched share stand for the list.
        papers = sorted(papers, key=lambda p: (-p["unmatched"] / max(p["total"], 1), p["item_key"]))
    lines.append(f"Unmatched share per paper ({len(papers)} papers"
                 + ("):" if verbose_now() or len(papers) <= CUT else f", the {CUT} highest shown):"))
    lines += cut([f"  {p['item_key']}  {p['unmatched']}/{p['total']} unmatched"
                  + (f", {p['pending']} pending" if p["pending"] else "") for p in papers])
    lines.append(f"Retraction flag known for {c['flag_known']} of {c['with_list'] + c['without_list'] - c['not_in_openalex']} "
                 "items OpenAlex knows")
    lines.append(short(signal_line(s["signal"], s["signal_rule"])))
    lines.append(short(retracted_line(s["retracted"])))
    return "\n".join(lines)


def short(text: str) -> str:
    """A head line with one row per paper below it: the head with up to five keys, all rows with --verbose."""
    head, *rows = text.splitlines()
    if verbose_now() or not rows:
        return text
    return f"{head} ({examples([r.split()[0] for r in rows])})"


def retracted_line(rows: List[Dict[str, Any]]) -> str:
    """Retracted library papers: shared by `refs status`, `ingest status` and run reports."""
    head = f"Library papers OpenAlex marks retracted: {len(rows)}"
    return head + "".join(f"\n  {r['item_key']}  {r['title'][:80]}" for r in rows)


def signal_line(rows: List[Dict[str, Any]], rule: Tuple[float, int] = (0.4, 5)) -> str:
    """Papers with many unmatched key citations, shared by `refs status`, `ingest status` and run reports.
    `rule` is the configured (unmatched_signal_share, unmatched_signal_min)."""
    head = f"Key citations {rule[0]:.0%} or more unmatched ({rule[1]} or more citations): {len(rows)}"
    return head + "".join(f"\n  {r['item_key']} ({r['unmatched']} of {r['total']})" for r in rows)


def refs_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    parser = Parser(prog="zotwise refs", description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=["resolve", "status"])
    parser.add_argument("--limit", type=int, help="`resolve` only: N OpenAlex items, N re-checks and N Crossref strings")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    if args.limit is not None and (args.action != "resolve" or args.limit < 1):
        parser.error("--limit applies to `resolve` and must be at least 1")
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    try:
        items = snapshot_items(cfg)
    except (OSError, KeyError, json.JSONDecodeError) as exc:
        logger.error("Zotero snapshot unreadable, run `zotwise zotero inventory` first: %s", exc)
        return 1
    paths = newest_per_key(cfg.out_dir)
    if args.action == "status":
        out.write(format_status(status(cfg, items, paths)) + "\n")
        return 0
    # The shared run output: a header, progress for the lookups, a short summary, the log path.
    with run_console(cfg.data_dir, run_id_for("refs-resolve"), out):
        return _resolve(cfg, items, paths, args.limit, out)


def _resolve(cfg: Config, items: List[Dict[str, Any]], paths: List[Path], limit: Optional[int], out: TextIO) -> int:
    say(f"refs resolve: {len(items)} library items, {len(paths)} corpus papers"
        + (f", at most {limit} each of OpenAlex items, re-checks and Crossref strings" if limit else ""), out)
    if not cfg.crossref_mailto:
        say("crossref_mailto is empty in config.toml: running without the polite-pool contact", out)
    if not cfg.openalex_api_key:
        # Without a key OpenAlex runs at 2 per second, one at a time.
        say("openalex_api_key is empty in config.toml: OpenAlex at 2 requests per second; add a free key "
            "(sign in at openalex.org, copy it from account settings)", out)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        # The library lock: resolve writes the caches and the state database, so it
        # waits for no one and runs alongside nothing that writes them.
        with locks(cfg.data_dir, (LIBRARY,), "refs resolve"):
            summary = resolve(cfg, items, paths, make_clients(cfg), limit=limit)
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK
    except NetworkError as exc:
        # R6 and the like: a failure no stage absorbed ends in one line, not a traceback.
        alert(f"refs resolve stopped: {exc}", out)
        return 1
    say("\n".join(summary.lines()), out)
    con = current()
    verbose = con is None or con.verbose
    if summary.recheck.demoted and not verbose:
        say(f"Demoted by the re-check: {len(summary.recheck.demoted)} (--verbose lists them)", out)
    for d in summary.recheck.demoted if verbose else []:
        # The one-time re-check: each demoted string beside the record it had matched.
        say(f"  demoted ({d['reason']}): {d['reference_string']}\n"
            f"    had matched: {d['cr_doi']} | {d['cr_family']} | {d['cr_year']} | {d['cr_title']}"
            f"{' | type ' + d['cr_type'] if d.get('cr_type') else ''}", out)
    retracted = retracted_line(retracted_for(cfg, items))
    say(retracted if verbose else retracted.splitlines()[0], out)
    return 0

