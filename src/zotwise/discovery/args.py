"""The arguments of `zotwise discovery`: one subcommand parser per action, each with only the options it reads.

Every option is defined once, on a parser that is never used to parse; each action's parser takes the ones it
reads. The top parser holds every option's default, so each action's code sees the same names it always did.
"""

import argparse
from datetime import date
from typing import Dict, List, Optional, Sequence

from ..cli_args import Parser
from ..run_options import add_session_options
from .alerts.command import REFRESH_FIXTURES
from .alerts.command import add_arguments as alerts_arguments
from .backfill import WHATS as BACKFILL_WHATS
from .backlog.command import WHATS as BACKLOG_WHATS
from .backlog.command import add_arguments as backlog_arguments
from .explore.command import WHATS as EXPLORE_WHATS
from .feeds import BUILT
from .refresh import REFRESHABLE
from .title_refresh import TITLES
from .triage import add_arguments as triage_arguments

ALERTS_WHATS = ("fetch", "parse", "match", "match-sample", "rematch", "review-sheet", "sample-score", "status", "fixture",
                "mailboxes", "confidence")
SESSION = ("workers", "five_hour_max", "weekly_max")
TRIAGE = ("batch", "limit", "route")
WINDOW = ("date_from", "date_to", "usd_cap", "fallback", "redo_month", "no_enrich")

# action: (one line on what it does, (what choices or None), the options it reads (by dest), up to two examples)
ACTIONS: Dict[str, tuple] = {
    "status": ("library abstracts, vectors and candidates, read only", None, (), ["discovery status"]),
    "run": ("the discovery run (starts model sessions): a real run first adds the ticked papers to Zotero (into "
            "discovery_add_collection), then fetches the feeds, stores and scores candidates, triages and writes "
            "the note", None, ("dry_run", "collect_only", "plan", "feeds", "since", "scheduled", *SESSION),
            ["discovery run -n", "discovery run --collect-only --feeds journal,author"]),
    "library-abstracts": ("OpenAlex abstracts for library papers without one (network)", None, (),
                          ["discovery library-abstracts"]),
    "vectors": ("embed the library vectors that are missing", None, (), ["discovery vectors"]),
    "score": ("enrich, embed and score every unscored candidate (network)", None, ("no_enrich", "report"),
              ["discovery score --no-enrich --report"]),
    "topics": ("the topic list with its counts (network with --recompute)", None, ("recompute",),
               ["discovery topics"]),
    "cuts": ("what each staged cut removes from the stored candidates, read only", None, (), ["discovery cuts -v"]),
    "enrich": ("look a stored field up again", None, ("refresh",),
               ["discovery enrich --refresh titles", "discovery enrich --refresh language"]),
    "triage": ("judge the due candidates against the library (starts model sessions)", None,
               (*TRIAGE, *SESSION), ["discovery triage -l 50", "discovery triage -r batch_api"]),
    "triage-trial": ("the same candidates judged by several configurations (starts model sessions)", None,
                     (*TRIAGE, "configs", "sample", "score", "ticked", "from_ticks", "variant", "skill_dir", "left", "score_ticks",
                      *SESSION),
                     ["discovery triage-trial --score", "discovery triage-trial --configs claude-opus-5:medium"]),
    "ticks": ("reading ticks from a Markdown checklist into the store, kept apart from labels", ("import",),
              ("files", "tick_list", "all_seen", "dry_run"),
              ["discovery ticks import close_papers.md --list close-2026-12",
               "discovery ticks import not_sample.md --list not-sample-2026-12 --all-seen -n"]),
    "add-ticked": ("add the papers ticked in weekly Discovery notes to Zotero (writes new Zotero items)", None,
                   ("dry_run", "tick_list", "yes"), ["discovery add-ticked -n",
                                                     "discovery add-ticked --list close-2026-12 -n"]),
    "note": ("write or refresh the weekly note from the verdicts in the store (no network, no model)", None,
             ("dry_run",), ["discovery note -n", "discovery note"]),
    "labels": ("refresh the inventory and write the labels", ("sync",), (), ["discovery labels sync"]),
    "alerts": ("Scholar Alerts: fetch, parse and match the listings", ALERTS_WHATS,
               ("since", "limit", "account", "until", "reparse", "msg_uid", "n", "apply", "partial", "redo", "override",
                "rematch_status", "sample", "exclude", "out", "seed", "files", "refresh", "fill", "dry_run"),
               ["discovery alerts status", "discovery alerts confidence --dry-run"]),
    "backlog": ("the alert backlog: harvest, match, link, rank, triage (starts model sessions), notes",
                tuple(BACKLOG_WHATS), ("max_mb", "limit", *WINDOW, "batch", "route", *SESSION),
                ["discovery backlog status", "discovery backlog triage -r batch_api --usd-cap 20"]),
    "backfill": ("past months from the feeds: harvest, rank, triage (starts model sessions), notes",
                 tuple(BACKFILL_WHATS), ("feeds", "limit", *WINDOW, "batch", "route", *SESSION),
                 ["discovery backfill status", "discovery backfill harvest --from 2026-01 --to 2026-06"]),
    "explore": ("older papers around a collection or recent additions: estimate, pull and score (network), list, "
                "show, triage (starts model sessions), migrate", EXPLORE_WHATS,
                ("explore_name", "collection", "recent", "explore_run_name", "years", "all_citers", "no_citers",
                 "estimate", "yes", "route", "limit", "usd_cap", "dry_run", *SESSION),
                ["discovery explore --collection Multimodal --estimate",
                 "discovery explore triage \"Multimodal 2026-12-13\" -l 100"]),
    "fit": ("a manual learned fit and its report", None, ("no_enrich",), ["discovery fit --no-enrich"]),
    "feeds": ("yield per feed and source, and pruning proposals, read only", None, (), ["discovery feeds"]),
    "preprints": ("published versions of stored preprints: the one-time catch-up (network)", ("published",),
                  ("dry_run", "limit", "rematch_status"),
                  ["discovery preprints published --status", "discovery preprints published --limit 300"]),
}


def _all_options() -> argparse.ArgumentParser:
    """Every discovery option, defined once."""
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--dry-run", action="store_true", help="check the step would work; writes nothing")
    p.add_argument("--collect-only", action="store_true", help="run: fetch, store and score; triage nothing, "
                                                               "write no note, leave the window where it is")
    p.add_argument("--plan", action="store_true", help="list the requests, send none")
    p.add_argument("--scheduled", action="store_true",
                   help="run: the scheduled run (scripts/discovery_run.sh passes it): wait at a 5-hour usage cap and "
                        "skip triage at the weekly one; without it a cap stops the run with exit 3")
    p.add_argument("--feeds", help=f"comma-separated, of {', '.join(BUILT)}")
    p.add_argument("--since", type=date.fromisoformat, help="first day, YYYY-MM-DD")
    p.add_argument("--no-enrich", action="store_true", help="no OpenAlex enrichment first")
    p.add_argument("--report", action="store_true", help="bars, percentiles and shares per feed")
    p.add_argument("--refresh", nargs="?", const=REFRESH_FIXTURES, choices=(*REFRESHABLE, TITLES, REFRESH_FIXTURES),
                   help="enrich: the field to look up again (titles: local); alerts fixture: every fixture again")
    p.add_argument("--recompute", action="store_true", help="recompute the list now (network)")
    p.add_argument("--list", dest="tick_list", help="ticks import: the list's name, e.g. close-2026-12")
    p.add_argument("--all-seen", action="store_true", help="ticks import: every paper line counts as seen, "
                                                           "not only those under a ticked hub box")
    p.add_argument("--yes", action="store_true", help="explore: pull even over explore_max_papers; add-ticked --list: "
                                                     "add without asking")
    p.add_argument("explore_name", nargs="?", metavar="NAME", help="explore show, triage: the run's name")
    p.add_argument("--collection", help="explore: seeds from this Zotero collection and its sub-collections")
    p.add_argument("--recent", type=int, metavar="DAYS", help="explore: seeds from the library additions of the "
                                                               "last DAYS days")
    p.add_argument("--name", dest="explore_run_name", metavar="NAME", help="explore: the run's name (default: the target and the "
                                                           "date)")
    p.add_argument("--years", type=int, help="explore: citers from the last N years (default explore_years)")
    p.add_argument("--all-citers", action="store_true", help="explore: pull the classics' citers too")
    p.add_argument("--no-citers", action="store_true", help="explore: similar papers only")
    p.add_argument("--estimate", action="store_true", help="explore: print the estimate and stop")
    triage_arguments(p)
    alerts_arguments(p)
    backlog_arguments(p)
    # --workers and the usage caps for triage on the subscription route (weekly, backlog, backfill, the run).
    add_session_options(p)
    return p


def build() -> Parser:
    every = _all_options()
    by_dest = {a.dest: a for a in every._actions}
    parser = Parser(prog="zotwise discovery", description="discovery of new papers; one subcommand per step")
    # Each action's code reads the same names as before: every option's default is the top parser's.
    parser.set_defaults(**{a.dest: a.default for a in every._actions}, what=None, parse_only=False)
    sub = parser.add_subparsers(dest="action", required=True, metavar="ACTION")
    for name, (line, whats, dests, examples) in ACTIONS.items():
        p = sub.add_parser(name, help=line, description=line,
                           epilog="examples:\n" + "\n".join(f"  zotwise {e}" for e in examples[:2]),
                           formatter_class=argparse.RawDescriptionHelpFormatter)
        if whats:
            p.add_argument("what", nargs="?", choices=whats, metavar="|".join(whats))
        for dest in dests:
            # Shared with the defining parser, as argparse's own `parents` shares them.
            p._add_action(by_dest[dest])
        # scripts/auto_run.sh and auto_backlog.sh check a batch's arguments this way before running it.
        p.add_argument("--parse-only", action="store_true", help=argparse.SUPPRESS)
    return parser


def parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = build()
    args = parser.parse_args(list(argv))
    # Only `alerts sample-score` takes file names; anything else left over is a mistake, not a file.
    # `ticks import` takes one.
    if getattr(args, "files", None) and not ((args.action == "alerts" and args.what == "sample-score")
                                             or args.action == "ticks"):
        parser.error(f"unrecognized arguments: {' '.join(args.files)}")
    return args


def subcommands() -> List[str]:
    return list(ACTIONS)


def what_choices(action: str) -> Optional[Sequence[str]]:
    return ACTIONS[action][1]
