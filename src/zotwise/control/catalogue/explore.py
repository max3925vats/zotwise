"""Explore: older papers around a collection or the recent additions, apart from the weekly run."""

from dataclasses import replace
from typing import List

from ..model import Action, Group, dry, p
from .common import FIVE_HOUR, ROUTE, USD, WEEKLY, WORKERS

GROUPS = [
    Group("explore", "Explore",
          "Going back in time around part of your library: the papers that cite a collection's papers (or the "
          "recent additions') over the last years, and papers like them. Start with the estimate; each run is "
          "pulled and scored once, then triaged in batches you start, and gets its own note in the Discovery "
          "folder's Explore folder. It never runs in the window kept for the scheduled ingest."),
]

WORDS = ("discovery", "explore")
NAME = p("name", "text", "The explore run's name, as Explore runs lists it.", "", required=True)
TARGET = (p("collection", "text", "Seeds from this Zotero collection and its sub-collections.", "--collection"),
          p("recent", "int", "Seeds from the papers added to Zotero in the last N days.", "--recent", minimum=1,
            maximum=3650))
OPTIONS = (p("run_name", "text", "The run's name (default: the collection or days and today's date). The same "
                                 "name again continues that run.", "--name"),
           p("years", "int", "Citers from the last N years (default explore_years).", "--years", minimum=1,
             maximum=20),
           p("all_citers", "bool", "Pull the classics' citers too.", "--all-citers"),
           p("no_citers", "bool", "Similar papers only.", "--no-citers"))

# The start and its Pull anyway differ only in the middle sentence, so each help is put together from the shared
# parts rather than one edited out of the other.
_PULL_WHAT = ("Prints the estimate, then pulls every seed's citers from OpenAlex and its similar papers from Semantic "
              "Scholar and PubMed, scores them as the scheduled discovery scores its papers and writes the run's note. No "
              "model work. ")
_PULL_TIME = "Uses the network, from minutes to an hour or two; a stopped pull continues where it stopped."

_START = Action(
    name="explore.start", group="explore", kind="write", words=WORDS, locks="both", long=True, network=True,
    one_of=("collection", "recent"), params=(*TARGET, *OPTIONS),
    line="Pull and score an explore run",
    help=_PULL_WHAT + "Stops without pulling when the estimate is over explore_max_papers; Pull anyway starts it all "
                      "the same. " + _PULL_TIME,
    cli=WORDS)

# A write: the seeds' OpenAlex IDs and the explore tables it fills stay, so the pull need not ask again.
_ESTIMATE = Action(
    name="explore.estimate", group="explore", kind="write", words=WORDS, fixed=("--estimate",), locks="both",
    one_of=("collection", "recent"), params=(*TARGET, *OPTIONS), network=True, cli=WORDS,
    line="Estimate an explore run",
    help="Counts each seed's citers in OpenAlex (one small request per seed) and prints how many papers the run "
         "would pull, by source, seed and collection, with the classics, the skipped items and ways to make it "
         "smaller. Pulls nothing, but stores the seeds' OpenAlex IDs and the explore tables for the pull; takes a "
         "minute for a large collection.")

# No network and no model: the note is built from the store, under the discovery lock because it records the
# listed papers as shown.
_NOTE = Action(
    name="explore.note", group="explore", kind="write", words=(*WORDS, "note"), locks="discovery", params=(NAME,),
    line="Write explore note",
    help="Rewrites the run's note in the Discovery folder's Explore folder from what the store holds: the papers "
         "triage would read, grouped by seed, with their tick boxes. Asks no outside service and starts no model "
         "work; your own text, ticks and marks in the note are kept. Triage rewrites it after every batch anyway.")

EXPLORE: List[Action] = [
    _ESTIMATE,
    # Its -n reads the Zotero snapshot and the store only, so it reaches no outside service.
    replace(dry(_ESTIMATE, note="This is the dry run: it estimates from what the store already holds, asks nothing "
                                "and writes nothing."), network=False),
    _START,
    Action(name="explore.start.yes", group="explore", kind="write", words=WORDS, fixed=("--yes",),
           locks="both", long=True, network=True, one_of=("collection", "recent"), params=(*TARGET, *OPTIONS),
           cli=WORDS, line="Pull anyway (over explore_max_papers)",
           help=_PULL_WHAT + "Pulls even when the estimate is over explore_max_papers. " + _PULL_TIME,
           warning="Over explore_max_papers: read the estimate's trims first."),
    Action(name="explore.list", group="explore", kind="read", words=(*WORDS, "list"), line="Explore runs",
           help="Every explore run: its target, papers, above the bar, triaged, read and still to triage. Reads "
                "only."),
    Action(name="explore.show", group="explore", kind="read", words=(*WORDS, "show"), params=(NAME,),
           line="One explore run, seed by seed",
           help="The run's record: options, classics, and each seed's papers pulled, above the bar, triaged and "
                "read, with the note's path. Reads only."),
    Action(name="explore.triage", group="explore", kind="write", words=(*WORDS, "triage"), locks="discovery",
           model_task="triage", long=True, paid="route", fallback_key="triage_fallback",
           params=(NAME, p("limit", "int", "At most this many papers this start.", "--limit", minimum=1,
                           cap="max_candidates"), ROUTE, USD, WORKERS, FIVE_HOUR, WEEKLY),
           line="Triage an explore run",
           help="Judges the run's papers above the bar, highest score first, in model sessions of 100, and "
                "rewrites the run's note after each. Stops at a usage cap, in the scheduled ingest's window, or when a "
                "scheduled run waits for the lock; start it again to go on. Papers already triaged are never "
                "triaged again."),
    _NOTE,
    # The flag goes after the name: argparse would take `note --dry-run NAME` as no name.
    replace(dry(_NOTE, note="This is the dry run: it counts the papers the note would list and writes nothing."),
            fixed=(), tail=("--dry-run",)),
    Action(name="explore.migrate.dry_run", group="explore", kind="read", words=(*WORDS, "migrate"),
           fixed=("--dry-run",), line="What the look-back migration would do",
           help="Counts, rule by rule, which papers held for explore would form the run \"Look-back, Nov to Dec "
                "2026\", judging classics by the store's counts. Sends nothing and writes nothing."),
    Action(name="explore.migrate", group="explore", kind="write", words=(*WORDS, "migrate"), locks="discovery",
           network=True, line="Make the held look-back papers an explore run",
           help="Turns the papers held for explore into the run \"Look-back, Nov to Dec 2026\": Reference seeds, "
                "seeds gone from Zotero and non-journal seeds ignored, classics' citers dropped (OpenAlex counts "
                "each kept seed's citers). Dropped papers are kept and marked. Nothing is triaged. Running it again "
                "rebuilds the same run."),
]

__all__ = ["EXPLORE", "GROUPS"]
