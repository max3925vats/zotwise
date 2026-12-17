"""Experiments apart from the corpus, the ask evaluation and its PaperQA2 benchmark, and upkeep (logs, doctor)."""

from typing import List

from ..model import Action, Group, dry, p
from .common import (COLLECTION, EFFORT, FIVE_HOUR, ITEMS, MODEL, NAME, ROUTE, SKILL_DIR, USD_ROUTE, WEEKLY, WORKERS,
                     session_params)

GROUPS = [
    Group("experiments", "Experiments and evaluation",
          "Trying settings out apart from the corpus: repeated extractions, consolidate, summaries or equations "
          "runs into an experiment folder, the ask evaluation and its benchmark. Nothing here changes your notes "
          "or hubs; the model steps start sessions or paid API requests."),
    Group("upkeep", "Upkeep",
          "Looking after the install: whether it is ready (doctor) and how much room the logs take. Old "
          "session transcripts can be slimmed to save room."),
]

REPEATS = p("repeats", "int", "Runs per paper or batch.", "--repeats", minimum=1, maximum=20)
REPORT_ONLY = p("report_only", "bool", "Only rebuild the report from the saved repeats.", "--report-only")
INPUT = p("input", "enum", "What each session reads: the PDF, its Markdown or both.", "--input",
          choices=("pdf", "md", "mixed"))
ONLY = p("only", "ids", "Question ids, such as 1,2,19.", "--only")
QUESTIONS = p("questions_file", "path", "Another questions file.", "--questions-file")

_RUN = Action(
    name="experiment.run", group="experiments", kind="write", words=("experiment", "run"), locks="library",
    model_task="experiment", long=True, one_of=("items", "collection"),
    params=(NAME, ITEMS, COLLECTION, p("repeats", "int", "Extractions per paper.", "--repeats", minimum=1,
                                       maximum=20, required=True), MODEL, EFFORT, SKILL_DIR, INPUT, WORKERS,
            FIVE_HOUR, WEEKLY),
    line="Repeated extractions into an experiment folder",
    help="Extracts the chosen papers several times each in model sessions, into the experiment's own folder, "
         "for comparing skills or models. Your corpus and notes are not touched. Takes a few minutes per "
         "extraction.")
_API = Action(
    name="experiment.api", group="experiments", kind="write", words=("experiment", "api"), locks="library",
    long=True, network=True, paid="always", one_of=("items", "collection"),
    params=(NAME, ITEMS, COLLECTION, INPUT, SKILL_DIR, MODEL, EFFORT,
            p("usd_total", "float", "Spend at most this many US dollars.", "--usd-total", minimum=0.01,
              maximum=500, required=True),
            p("direct", "bool", "One paper, sent on its own rather than through the Batch API.", "--direct")),
    line="One paid API request per paper",
    help="Sends each chosen paper as one Messages or Batch API request on your API key, into the experiment's "
         "folder, for comparing the API with sessions. Costs money, capped by the total you give; Batch API "
         "results can take up to a day.")
_CONSOLIDATE = Action(
    name="experiment.consolidate", group="experiments", kind="write", words=("experiment", "consolidate"),
    locks="library", model_task="experiment", long=True,
    params=(NAME, REPEATS, REPORT_ONLY, MODEL, EFFORT, SKILL_DIR, FIVE_HOUR, WEEKLY),
    line="Repeated consolidate sessions on one set of inputs",
    help="Runs consolidate several times on the same inputs into the experiment's folder, to see how stable its "
         "decisions are. Nothing is applied to your merges. Each repeat takes an hour or more.")
_SUMMARIES = Action(
    name="experiment.summaries", group="experiments", kind="write", words=("experiment", "summaries"),
    locks="library", model_task="experiment", long=True, paid="route",
    params=(NAME, p("concepts", "text", "The concepts.", "--concepts", many=True), REPEATS, REPORT_ONLY, MODEL,
            EFFORT, SKILL_DIR, ROUTE, USD_ROUTE, FIVE_HOUR, WEEKLY),
    line="Repeated summaries sessions on named concepts",
    help="Writes summaries of the named concepts several times into the experiment's folder, to compare "
         "settings or routes. The hubs are not touched.")
_EQUATIONS = Action(
    name="experiment.equations", group="experiments", kind="write", words=("experiment", "equations"),
    locks="library", model_task="experiment", long=True, paid="route",
    params=(NAME, p("keys", "key", "The papers.", "--keys", many=True), REPEATS, MODEL, EFFORT, SKILL_DIR,
            p("reference", "path", "A reference answers file to score against.", "--reference"), ROUTE, USD_ROUTE,
            FIVE_HOUR, WEEKLY),
    line="Repeated equations sessions on named items",
    help="Transcribes the named papers' empty equations several times into the experiment's folder, to compare "
         "settings or routes. The notes are not touched.")
_EVAL = Action(
    name="ask.eval", group="experiments", kind="write", words=("ask", "eval"), locks="library",
    model_task="ask_eval", long=True,
    params=(NAME, QUESTIONS, SKILL_DIR, ONLY, *session_params()),
    line="Ask the evaluation questions headless",
    help="Asks each evaluation question in its own model session with the ask tools, and saves the answers "
         "under the run's name for grading. Takes a few minutes per question; a name is never overwritten.")
# The PaperQA2 benchmark is parked: no caller may start it until its model can run PaperQA2's agent again.
_PARKED = "its model rejects the forced tool choice PaperQA2's agent needs; the dry run still works"
_BENCH_INDEX = Action(
    name="ask.bench.index", group="experiments", kind="write", words=("ask", "bench", "paperqa", "index"),
    locks="library", long=True, parked=_PARKED, line="Index the PDFs for the PaperQA2 benchmark",
    help="Reads every extracted paper's PDF into the benchmark's local index (no model calls). Takes up to an "
         "hour. The benchmark is parked for now: its model cannot run PaperQA2's agent.")
_BENCH_RUN = Action(
    name="ask.bench.run", group="experiments", kind="write", words=("ask", "bench", "paperqa", "run"),
    long=True, network=True, paid="always", parked=_PARKED,
    params=(NAME, ONLY, MODEL, p("summary_model", "model", "The summary model.", "--summary-model"),
            p("effort", "text", "The effort.", "--effort"),
            p("fallback_model", "model_effort", "MODEL[:EFFORT], or none.", "--fallback-model"), QUESTIONS,
            p("usd_total", "float", "Spend at most this many US dollars.", "--usd-total", minimum=0.01,
              maximum=200, required=True)),
    line="Ask the questions through PaperQA2 on the API",
    help="Asks the evaluation questions through PaperQA2 with Messages API requests on your API key, priced and "
         "capped by the total you give. Parked for now: its model cannot run PaperQA2's agent.")

EXPERIMENTS: List[Action] = [
    _RUN, dry(_RUN),
    _API, dry(_API, keep=("name", "items", "collection", "input", "skill_dir", "model", "effort", "direct")),
    Action(name="experiment.report", group="experiments", kind="write", words=("experiment", "report"),
           params=(NAME,), line="Write the experiment's report",
           help="Writes report.md in the experiment's folder from its saved runs, the experiment's own "
                "embeddings.sqlite beside it, and, when the experiment has more than one input mode or an API arm, "
                "extraction_alternatives.md and spot_check.md. No model calls and no network: the embedding models "
                "are read from this Mac's cache only, and one not in the cache is skipped and the report says "
                "so."),
    # Every arm's dry run keeps the repeats: summaries' and equations' price one request per repeat, and
    # consolidate's counts the sessions it would start, one per repeat.
    _CONSOLIDATE, dry(_CONSOLIDATE, keep=("name", "repeats", "model", "effort", "skill_dir")),
    _SUMMARIES, dry(_SUMMARIES, keep=("name", "concepts", "repeats", "model", "effort", "skill_dir", "route")),
    _EQUATIONS, dry(_EQUATIONS, keep=("name", "keys", "repeats", "model", "effort", "skill_dir", "route")),
    _EVAL, dry(_EVAL),
    Action(name="ask.eval.report", group="experiments", kind="read", words=("ask", "eval", "report"),
           params=(NAME,), line="The checks of one ask eval run",
           help="Prints the automatic checks of one ask evaluation run. Reads only."),
    _BENCH_INDEX, dry(_BENCH_INDEX),
    _BENCH_RUN, dry(_BENCH_RUN, keep=("name", "only", "model", "summary_model", "effort", "fallback_model",
                                      "questions_file")),
    Action(name="ask.bench.report", group="experiments", kind="write", words=("ask", "bench", "paperqa", "report"),
           params=(NAME, p("against", "text", "Ask eval runs to set beside it, comma separated.", "--against")),
           line="Write the benchmark run's report",
           help="Writes report.md for a benchmark run beside the ask eval runs. No model calls."),
    Action(name="ask.bench.blind", group="experiments", kind="write", words=("ask", "bench", "paperqa", "blind"),
           params=(NAME, p("pick", "ids", "Question ids, such as 2,6,9.", "--pick", required=True),
                   p("against", "text", "The ask eval run to pair with.", "--against")),
           line="Answer pairs with the tools hidden, for blind grading",
           help="Writes answer pairs from the benchmark and the ask eval with the tool names hidden, and the key "
                "apart, for grading by eye. No model calls."),
    Action(name="logs.status", group="upkeep", kind="read", words=("logs", "status"), line="The logs' sizes",
           help="Shows how much room each kind of log takes and which can be slimmed. Reads only."),
    Action(name="logs.slim", group="upkeep", kind="read", words=("logs", "slim"),
           line="What slimming the transcripts would save",
           help="Lists the session transcripts that slimming would shorten and the room it would save. It "
                "changes nothing."),
    Action(name="logs.slim.apply", group="upkeep", kind="destructive", words=("logs", "slim"), fixed=("--apply",),
           locks="library", long=True, cli=("logs", "slim"), line="Slim the session transcripts",
           help="Rewrites old session transcripts in place, keeping what the usage readings and checks need and "
                "dropping the bulk. Takes a few minutes.",
           warning="The transcripts are rewritten in place and the dropped parts cannot be brought back. Run the "
                   "preview (Slim logs, dry) first and make sure nothing you still want to read is in them."),
    Action(name="doctor", group="upkeep", kind="read", words=("doctor",), line="Is this install ready",
           help="Checks Python, the packages, config.toml, the claude command, the skills, the folders, Zotero's "
                "local API, stale locks and the logs, one line each. Reads only, apart from a writability "
                "probe (one temporary file made and removed in each folder); takes a few seconds."),
    Action(name="doctor.no_zotero", group="upkeep", kind="read", words=("doctor",), fixed=("--no-zotero",),
           cli=("doctor",), line="Is this install ready, without Zotero",
           help="The same checks as doctor without asking Zotero (its local API and local writes), for when Zotero "
                "is closed; those two show as skipped. The claude sign-in is still checked. Reads only, apart from the "
                "same writability probe."),
]
