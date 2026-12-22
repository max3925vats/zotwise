"""Papers (ingest and the holds) and the corpus (notes, hubs, database, citation graph, checks, Zotero)."""

from typing import List

from ..model import Action, Group, dry, p
from .common import COLLECTION, ITEMS, KEYS_POS, NO_FALLBACK, ROUTE, USD, limit, session_params

GROUPS = [
    Group("papers", "Papers",
          "Extracting papers from your Zotero library into notes, and the holds that keep a paper out of the "
          "queue. An extraction starts model sessions on your subscription, one per paper, and usually takes a few "
          "minutes per paper; with its Batch API fallback switched on in Settings, what a usage limit leaves goes to "
          "the Batch API, which costs money. Holds are cleared here when you have fixed their cause."),
    Group("corpus", "Notes, hubs and database",
          "Rebuilding the paper notes and concept hubs from the stored extractions, the corpus database, the "
          "citation graph, the integrity checks and the Zotero snapshot. None of these starts a model session; "
          "they rewrite files that can always be rebuilt from the extractions."),
]

_INGEST = Action(
    name="ingest", group="papers", kind="write", words=("ingest",), locks="library", model_task="ingest", long=True,
    paid="route", fallback_key="extract_fallback",
    line="Extract the papers due from Zotero into notes",
    help="Reads the papers in your Zotero library that have no extraction yet, extracts each in a model session "
         "and writes its JSON record and its note in the vault. A paper usually takes a few minutes. New "
         "extractions are added beside older ones and never overwrite them; a bad one can be rerun.",
    params=(limit("max_papers", "papers"), ITEMS, COLLECTION, *session_params(), ROUTE, USD, NO_FALLBACK))
_REFUSED = Action(
    name="ingest.refused", group="papers", kind="write", words=("ingest",), fixed=("--refused",), locks="library",
    model_task="ingest", long=True, paid="route", fallback_key="extract_fallback",
    line="Extract again the papers a model refused",
    help="Runs the papers whose extraction a model refused and that have no extraction yet, in model sessions. "
         "With a refusal fallback list set, each paper starts on the first listed model that has not refused it and "
         "goes on down the list if refused again. Papers held for refusals on the model they would run on are "
         "skipped unless you name them. Takes a few minutes per paper; the earlier refusals stay on record.",
    params=(limit("max_papers", "papers"), ITEMS, *session_params(), ROUTE, USD, NO_FALLBACK))
_RERUN = Action(
    name="ingest.rerun", group="papers", kind="write", words=("ingest", "rerun"), locks="library",
    model_task="ingest", long=True, paid="route", fallback_key="extract_fallback",
    line="Extract chosen papers again",
    help="Extracts the named papers again in model sessions, for example after a skill update or a bad "
         "extraction. The new record is added beside the old one, which is kept, and the note is re-rendered "
         "from the newest. Takes a few minutes per paper.",
    params=(p("keys", "key", "The papers to extract again.", many=True), limit("max_papers", "papers"),
            *session_params(), ROUTE, USD, NO_FALLBACK))
_RERUN_OLDER = Action(
    name="ingest.rerun_older", group="papers", kind="write", words=("ingest", "rerun"), fixed=("--older-only",),
    locks="library", model_task="ingest", long=True, paid="route", fallback_key="extract_fallback",
    cli=("ingest", "rerun"),
    line="Extract again the papers made with an older skill",
    help="Finds the papers whose newest extraction was made with an older skill version and extracts them "
         "again in model sessions. The older records are kept. Use the dry run first to see how many there are.",
    params=(limit("max_papers", "papers"), *session_params(), ROUTE, USD, NO_FALLBACK))
_RERUN_MODEL = Action(
    name="ingest.rerun_model", group="papers", kind="write", words=("ingest", "rerun"), locks="library",
    model_task="ingest", long=True, paid="route", fallback_key="extract_fallback",
    cli=("ingest", "rerun"),
    line="Extract again the papers made with one model",
    help="Finds the papers whose newest extraction was made with the named model and extracts them again in "
         "model sessions, for example to move off a retired model. The older records are kept.",
    params=(p("extracted_with", "model", "The model whose extractions are redone.", "--extracted-with",
              required=True), limit("max_papers", "papers"), *session_params(), ROUTE, USD, NO_FALLBACK))

PAPERS: List[Action] = [
    _INGEST, dry(_INGEST, keep=("limit", "items", "collection", "model", "effort", "workers", "route")),
    _REFUSED, dry(_REFUSED, keep=("limit", "items", "route")),
    _RERUN, dry(_RERUN, keep=("keys", "limit", "route")),
    _RERUN_OLDER, dry(_RERUN_OLDER, keep=("limit", "route")),
    _RERUN_MODEL, dry(_RERUN_MODEL, keep=("extracted_with", "limit", "route")),
    Action(name="ingest.status", group="papers", kind="read", words=("ingest", "status"),
           line="Holds, failures, refusals and mismatches",
           help="Lists every paper that is held, failed, refused or has a PDF that does not match its record, "
                "each with its reason. Reads only; takes a few seconds."),
    Action(name="ingest.clear_hold", group="papers", kind="write", words=("ingest", "clear-hold"),
           locks="library", params=(KEYS_POS,),
           line="Clear a failure hold so the paper is queued again",
           help="A paper that failed three times is held so the scheduled ingest stops trying it. Clearing the hold "
                "puts it back in the queue for the next ingest. Use it once you have fixed the cause (a missing "
                "or broken PDF, for example); it can be undone only by the paper failing again."),
    Action(name="ingest.release", group="papers", kind="destructive", words=("ingest", "release"),
           locks="library", params=(KEYS_POS,),
           line="Clear a false wrong-PDF hold for the paper's current PDF",
           help="A paper whose PDF looks like a different paper is held. Release says you checked the PDF and it "
                "is the right one, so the paper is extracted from it.",
           warning="The paper will be extracted from the PDF Zotero has now. Open that PDF first and check it is "
                   "really this paper: a wrong PDF gives a note about another paper. There is no undo command; if "
                   "the note turns out wrong, attach the right PDF in Zotero and rerun the paper."),
    Action(name="ingest.adopt", group="papers", kind="destructive", words=("ingest", "adopt"), locks="library",
           params=(p("experiment", "name", "The experiment's name.", "--experiment", required=True),
                   p("arm", "name", "The experiment arm.", "--arm", required=True),
                   p("pairs", "key_repeat", "KEY=REPEAT pairs: which repeat of which paper to adopt.",
                     required=True, many=True)),
           line="Make chosen experiment runs production extractions",
           help="Copies the chosen repeats of an experiment into the corpus as each paper's newest extraction, "
                "so its note is rendered from them. Takes seconds.",
           warning="The adopted extractions become the papers' newest records and their notes change at the "
                   "next render. Read the experiment's report first. The previous records are kept, so a rerun "
                   "of the paper or adopting another repeat replaces them again."),
]
for _what, _line in (("limits", "usage-limit stops"), ("refusals", "refusals"), ("auth", "claude login errors")):
    _one_time = Action(
        name=f"ingest.reclassify_{_what}", group="papers", kind="write", words=("ingest", f"reclassify-{_what}"),
        locks="library", line=f"Reclassify failures that were {_line} (one time)",
        help=f"A one-time repair of the failure counts: failures that were really {_line} are taken out of the "
             f"count that leads to a hold. Reads and rewrites the state store; takes seconds. Run the dry run "
             f"first to see which papers change.")
    PAPERS += [_one_time, dry(_one_time)]

_PASS_NOTE = ("It renders over the newest extraction of every paper. Comparison renders into another vault are "
              "done from the terminal.")
CORPUS: List[Action] = [
    Action(name="all", group="corpus", kind="write", words=("all",), locks="library", long=True,
           line="Index, database, notes and hubs over the corpus",
           help="Rebuilds the concept index, the corpus database, every paper note and every concept hub from "
                f"the stored extractions. No model calls; usually a few minutes. {_PASS_NOTE}"),
    Action(name="index", group="corpus", kind="write", words=("index",), locks="library", long=True,
           line="Pass A alone: the concept index",
           help="Rebuilds the concept index from the stored extractions, the first of the three render passes. "
                "No model calls; takes about a minute."),
    Action(name="render", group="corpus", kind="write", words=("render",), locks="library", long=True,
           line="Pass B alone: the paper notes",
           help=f"Rewrites every paper note in the vault from its newest extraction. No model calls. {_PASS_NOTE}"),
    Action(name="hubs", group="corpus", kind="write", words=("hubs",), locks="library", long=True,
           line="Pass C alone: the concept hubs",
           help="Rewrites every concept hub in the vault from the concept index. No model calls; takes about a "
                "minute."),
    Action(name="hubs.dry_run", group="corpus", kind="read", words=("hubs",), fixed=("--dry-run",),
           line="The hub changes, without making them", cli=("hubs",),
           help="Lists every hub that a hubs pass would create, change or remove, and writes nothing. Takes a few seconds."),
    Action(name="db.build", group="corpus", kind="write", words=("db", "build"), locks="library", long=True,
           line="Rebuild the corpus database",
           help="Rebuilds the SQLite corpus database that the ask tools and discovery read, from the extractions "
                "and the index. No model calls; takes about a minute and can always be run again."),
    Action(name="db.status", group="corpus", kind="read", words=("db", "status"), line="The corpus database's state",
           help="Says how old the corpus database is, how many papers and concepts it holds and whether it is "
                "behind the extractions. Reads only."),
    Action(name="refs.resolve", group="corpus", kind="write", words=("refs", "resolve"), locks="library",
           long=True, network=True,
           params=(p("limit", "int", "At most this many OpenAlex items and Crossref strings.", "--limit",
                     minimum=1, maximum=5000),),
           line="Resolve references through OpenAlex and Crossref",
           help="Looks the papers' references up in OpenAlex and Crossref to build the citation graph the notes "
                "show. Uses the network at a polite rate, so a large library takes a while; results are cached "
                "and the next run continues where this one stopped."),
    Action(name="refs.status", group="corpus", kind="read", words=("refs", "status"),
           line="The citation graph's state",
           help="Counts the resolved and unresolved references and when the graph was last updated. Reads only."),
    Action(name="check", group="corpus", kind="write", words=("check",), locks="library", long=True,
           params=(ITEMS,), line="Integrity checks of the extractions against their PDFs",
           help="Compares each changed extraction with its PDF (quotes, numbers, pages, titles) and records "
                "the outcome, which marks suspect papers in their notes. No model calls; a few seconds per paper."),
    Action(name="check.dry_run", group="corpus", kind="read", words=("check",), fixed=("--dry-run",),
           params=(ITEMS,), cli=("check",), line="What the checks would look at",
           help="Lists the papers the integrity checks would look at, and writes nothing. Takes a few seconds."),
    Action(name="check.suspects", group="corpus", kind="read", words=("check",), fixed=("--dry-run", "--suspects"),
           cli=("check",), line="The suspect papers, one key per line",
           help="Prints the keys of the papers the checks found suspect, one per line. Reads only."),
    Action(name="check.calibrate", group="corpus", kind="write", words=("check", "calibrate"), long=True,
           params=(p("sample", "int", "Papers sampled (default all; at least 2).", "--sample", minimum=2, maximum=5000),),
           line="Scores for the check thresholds",
           help="Scores the papers against the check thresholds so you can see whether they are set well. "
                "Reads the PDFs, so it can take several minutes; writes its report (calibration.md and .tsv in "
                "the checks folder), so a chat cannot start it."),
    Action(name="related.compare", group="corpus", kind="write", words=("related", "compare"), locks="library",
           long=True, network=True, line="Compare the two embedding candidates",
           help="Embeds the library with both candidate embedding models and writes a side-by-side report. "
                "Downloads the models from Hugging Face the first time; takes several minutes."),
    Action(name="zotero.inventory", group="corpus", kind="write", words=("zotero", "inventory"), locks="library",
           line="Refresh the Zotero snapshot",
           help="Reads your Zotero library through its local API (Zotero must be open) and writes the snapshot "
                "every pass reads. Zotero itself is never changed. Takes under a minute."),
]
