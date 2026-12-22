"""Discovery of new papers: the Sunday run and its steps, triage, labels, the learned fit and preprints."""

from typing import List

from ..model import Action, Group, p
from .common import FIVE_HOUR, ROUTE, USD, USD_ROUTE, WEEKLY, WORKERS

GROUPS = [
    Group("discovery", "Discovery",
          "Finding new papers worth reading: the feeds are fetched, each candidate is scored against your library "
          "and the best are judged by a model (triage), and a note lists them in the vault's Discovery folder. "
          "Most steps use the network (OpenAlex, Crossref, Semantic Scholar and others); triage starts model "
          "sessions."),
]

FEEDS = p("feeds", "text", "Only these feeds, comma separated (default discovery_feeds).", "--feeds")
SINCE = p("since", "date", "The first day to fetch, YYYY-MM-DD.", "--since")
BATCH = p("batch", "int", "Candidates per session.", "--batch", minimum=1, maximum=200)
CANDIDATES = p("limit", "int", "How many due candidates this start may triage (required; at most the [control] "
               "max_candidates).", "--limit", minimum=1, cap="max_candidates")
NO_ENRICH = p("no_enrich", "bool", "Use only what is stored; no OpenAlex lookups.", "--no-enrich")

_RUN = Action(
    name="discovery.run", group="discovery", kind="write", words=("discovery", "run"), locks="both",
    model_task="triage", cap_at_start=False, long=True, network=True, paid="config",
    params=(FEEDS, SINCE, WORKERS, FIVE_HOUR, WEEKLY),
    line="The discovery run now: fetch, score, triage and write the note",
    help="Adds the papers ticked in the Discovery notes to Zotero (the one write to Zotero), fetches the week's "
         "candidates from every feed, scores them against your library, triages the best in "
         "model sessions and writes the Discovery note. This is what the discovery schedule runs; it takes about an "
         "hour. Candidates are only added, never removed.")
_TRIAGE = Action(
    name="discovery.triage", group="discovery", kind="write", words=("discovery", "triage"), locks="discovery",
    model_task="triage", long=True, paid="route", fallback_key="triage_fallback",
    params=(CANDIDATES, BATCH, ROUTE, USD, WORKERS, FIVE_HOUR, WEEKLY),
    line="Judge the due candidates against the library",
    help="Gives the scored candidates that wait for a verdict to a model in batches, which judges each read or "
         "not and names the hubs it bears on. A batch of 25 takes a few minutes. Verdicts are added "
         "to the store; a candidate already judged is not judged again.")
_TRIAL = Action(
    name="discovery.triage_trial", group="discovery", kind="write", words=("discovery", "triage-trial"),
    locks="discovery", model_task="triage", long=True, paid="route",
    params=(CANDIDATES, BATCH, ROUTE, p("configs", "text", "MODEL:EFFORT configurations, comma separated.",
                                        "--configs"),
            p("sample", "int", "Candidates in the sample.", "--sample", minimum=1, maximum=2000),
            p("ticked", "bool", "Only the candidates you ticked.", "--ticked"), USD_ROUTE, WORKERS, FIVE_HOUR,
            WEEKLY),
    line="The same candidates judged by several configurations",
    help="Triages one sample of candidates with several model and effort settings, for choosing the triage "
         "settings. Starts model sessions for each configuration, so it takes a while; writes only the trial's "
         "own files.")

DISCOVERY: List[Action] = [
    _RUN,
    Action(name="discovery.run.plan", group="discovery", kind="read", words=("discovery", "run"), fixed=("--plan",),
           params=(FEEDS, SINCE), line="What the discovery run would fetch, sending nothing",
           help="Prints the feeds, dates and queries the discovery run would use, without sending a request or "
                "writing anything. Takes a few seconds."),
    Action(name="discovery.run.dry_run", group="discovery", kind="read", words=("discovery", "run"),
           fixed=("--dry-run",), params=(FEEDS, SINCE), network=True,
           line="Check: would the discovery run work",
           help="Checks config, keys, locks, the store and Zotero, sends one small request to each service the "
                "feeds use, and says what a real run would do: window, seeds, papers due and held. Writes nothing. "
                "Takes a few seconds."),
    Action(name="discovery.run.collect_only", group="discovery", kind="write", words=("discovery", "run"),
           fixed=("--collect-only",), params=(FEEDS, SINCE), locks="both", network=True, long=True,
           line="Collect only: fetch and score, no triage",
           help="Fetches the feeds, stores and scores the candidates and looks up published versions, as the "
                "discovery run does, then stops: no triage, no note, and the weekly window stays where it is. "
                "This is what the nightly discovery collect runs. Uses the network, often for half an hour or more."),
    Action(name="discovery.status", group="discovery", kind="read", words=("discovery", "status"),
           line="Library abstracts, vectors and candidates",
           help="Counts the library abstracts and vectors, the stored candidates by stage and verdict, and when "
                "the last run was. Reads only."),
    Action(name="discovery.cuts", group="discovery", kind="read", words=("discovery", "cuts"),
           line="What each staged cut removes",
           help="Shows how many stored candidates each scoring cut would remove, to help set the cut values. "
                "Reads only."),
    Action(name="discovery.feeds", group="discovery", kind="read", words=("discovery", "feeds"),
           line="Yield per feed and source",
           help="Shows how many useful candidates each feed and source has brought, with proposals for pruning "
                "weak ones. Reads only."),
    Action(name="discovery.topics", group="discovery", kind="read", words=("discovery", "topics"),
           line="The topic list with its counts",
           help="Lists the topics of your library with how many papers each has. Reads only."),
    Action(name="discovery.topics.recompute", group="discovery", kind="write", words=("discovery", "topics"),
           fixed=("--recompute",), locks="discovery", network=True, cli=("discovery", "topics"),
           line="Recompute the topic list through OpenAlex",
           help="Looks your library's topics up again in OpenAlex and stores the new list. Takes a few minutes; "
                "the next recompute replaces it."),
    Action(name="discovery.library_abstracts", group="discovery", kind="write",
           words=("discovery", "library-abstracts"), locks="discovery", long=True, network=True,
           line="Fetch abstracts for library papers without one",
           help="Fetches from OpenAlex the abstracts of library papers that have none stored, for scoring. Uses "
                "the network; a large library takes several minutes. Only adds."),
    Action(name="discovery.vectors", group="discovery", kind="write", words=("discovery", "vectors"),
           locks="both", long=True, network=True, line="Embed the library papers that have no vector",
           help="Embeds the library papers that have no vector yet with the local embedding model (downloaded "
                "from Hugging Face the first time). Takes a few minutes; only adds."),
    Action(name="discovery.score", group="discovery", kind="write", words=("discovery", "score"), locks="both",
           long=True, network=True,
           params=(NO_ENRICH, p("report", "bool", "Write the score report too.", "--report")),
           line="Enrich, embed and score every unscored weekly candidate",
           help="Looks the unscored weekly candidates up in OpenAlex, embeds them and scores them against your library. "
                "Takes a few minutes; candidates already scored are left alone."),
    Action(name="discovery.enrich", group="discovery", kind="write", words=("discovery", "enrich"),
           locks="discovery", long=True, network=True,
           params=(p("refresh", "enum", "The field to look up again.", "--refresh", required=True,
                     choices=("primary-topic", "language", "titles")),),
           line="Look a stored field up again",
           help="Looks one field of the stored candidates up again: the primary topic or language through "
                "OpenAlex, or the titles from what is stored (no network). Overwrites that field only."),
    _TRIAGE, _TRIAL,
    Action(name="discovery.triage_trial.score", group="discovery", kind="write",
           words=("discovery", "triage-trial"), fixed=("--score",), line="Score the triage trial against your ticks",
           help="Compares each configuration's verdicts in the triage trial with the candidates you ticked and "
                "prints the scores. Opens the store read-only; a chat cannot start it, since scoring a trial is "
                "yours to run."),
    Action(name="discovery.add_ticked", group="discovery", kind="write", words=("discovery", "add-ticked"),
           locks="both", network=True, cli=("discovery", "add-ticked"),
           line="Add the papers ticked in Discovery notes to Zotero",
           help="Reads the ticked boxes in the weekly, explore, backlog and backfill notes and adds each paper to Zotero, in the "
                "discovery_add_collection collection, skipping papers already in Zotero. A tick on a preprint adds "
                "the published version once zotwise knows it. Names the ticked lines it leaves, and why. Zotero must be open (it "
                "is opened if not) and allowed to take writes. Takes under a minute; the weekly and discovery "
                "runs do the same at their start."),
    Action(name="discovery.add_ticked.dry_run", group="discovery", kind="read", words=("discovery", "add-ticked"),
           fixed=("--dry-run",), line="Which ticked papers would be added to Zotero",
           help="Lists the ticked papers the next add would create in Zotero and those already there, from the "
                "last Zotero snapshot, and names the ticked lines it would leave, and why. Writes nothing."),
    Action(name="discovery.note", group="discovery", kind="write", words=("discovery", "note"), locks="discovery",
           line="Write note from the verdicts already stored",
           help="Writes the weekly Discovery note from the triage verdicts already stored: the read papers no "
                "earlier weekly note listed. When today already has a note it is rewritten in place, keeping your "
                "ticks and marks. No network and no model; takes seconds. Use it after `discovery triage` when a "
                "run stopped before its note."),
    Action(name="discovery.note.dry_run", group="discovery", kind="read", words=("discovery", "note"),
           fixed=("--dry-run",), line="Which papers a new note would list",
           help="Lists the read papers the note would add and the file it would write or rewrite, from the store "
                "opened read-only. Writes nothing."),
    Action(name="discovery.tidy", group="discovery", kind="write", words=("discovery", "tidy"), locks="both",
           line="Tidy the discovery store: retired scores, old alert emails, seen records",
           help="Deletes score rows no run reads any more, the second copy of each alert match record and the "
                "cached alert emails parsed more than alerts_raw_keep_days ago, and turns old papers below the bar "
                "that were never triaged, shown or ticked into seen records (identifiers, title and dates kept). "
                "No paper is deleted, so a feed that returns one never brings it back as new. Every real "
                "discovery run ends with it; no network and no model, and it takes under a minute."),
    Action(name="discovery.tidy.dry_run", group="discovery", kind="read", words=("discovery", "tidy"),
           fixed=("--dry-run",), line="What a tidy of the discovery store would remove",
           help="Counts what the tidy would remove in each of its four steps and the space it would free inside "
                "the files. Writes nothing."),
    Action(name="discovery.compact", group="discovery", kind="write", words=("discovery", "compact"), locks="both",
           line="Give the space freed inside the discovery store back to the disk",
           help="Rewrites the discovery store and then the embedding cache without their free pages (SQLite "
                "VACUUM), printing each file's size before and after. It loses nothing, and refuses while a run "
                "holds either lock or when the disk has less free space than the larger file. Takes a few "
                "minutes on a large store."),
    Action(name="discovery.labels.sync", group="discovery", kind="write", words=("discovery", "labels", "sync"),
           locks="both", line="Refresh the inventory and write the labels",
           help="Refreshes the Zotero snapshot (Zotero must be open) and records which candidates you saved, as "
                "the labels the learned fit trains on. Takes under a minute."),
    Action(name="discovery.fit", group="discovery", kind="write", words=("discovery", "fit"), locks="both",
           long=True, network=True, line="A manual learned fit and its report",
           help="Fits the learned score on the labelled candidates (looking missing fields up in OpenAlex) and "
                "writes its report. Takes a few minutes; the next fit replaces it."),
    Action(name="discovery.fit.local", group="discovery", kind="write", words=("discovery", "fit"),
           fixed=("--no-enrich",), locks="both", long=True, cli=("discovery", "fit"),
           line="The learned fit from stored fields only",
           help="Fits the learned score on the labelled candidates using only what is stored, with no network, "
                "and writes its report. The next fit replaces it."),
    Action(name="discovery.preprints.published", group="discovery", kind="write",
           words=("discovery", "preprints", "published"), locks="discovery", long=True, network=True,
           params=(p("limit", "int", "At most this many preprints.", "--limit", minimum=1, maximum=100000),),
           line="Look stored preprints up for a published version",
           help="Checks each stored preprint for a published version (bioRxiv, arXiv, Crossref) and merges the "
                "two. The one-time catch-up; it gives way to scheduled runs and continues where it stopped."),
    Action(name="discovery.preprints.published.dry_run", group="discovery", kind="read",
           words=("discovery", "preprints", "published"), fixed=("--dry-run",),
           line="How many preprints the catch-up would check",
           help="Counts the preprints the catch-up would look up. It sends nothing and writes nothing."),
    Action(name="discovery.preprints.published.status", group="discovery", kind="read",
           words=("discovery", "preprints", "published"), fixed=("--status",), cli=("discovery", "preprints",
                                                                                     "published"),
           line="How far the preprint catch-up is", help="Shows how many preprints are checked and how many "
                                                         "remain. Reads only."),
]
