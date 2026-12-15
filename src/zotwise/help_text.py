"""Each command's --help: one line on what it does and at most two examples, in one place so they read alike.
A command that starts model sessions (or paid Batch API requests) says so in its line."""

from typing import Dict, List, Tuple

MODEL = " (starts model sessions)"

HELP: Dict[str, Tuple[str, List[str]]] = {
    "zotwise": ("render the paper notes and concept hubs; `zotwise COMMAND --help` for each command",
                 ["zotwise all", "zotwise ingest -n"]),
    "zotwise ingest": ("extract the papers due from Zotero into notes" + MODEL,
                        ["zotwise ingest -n", "zotwise ingest -l 5 -c Chromatography"]),
    "zotwise ingest rerun": ("extract chosen papers again" + MODEL,
                              ["zotwise ingest rerun --older-only -n", "zotwise ingest rerun KEY1 KEY2"]),
    "zotwise ingest adopt": ("make chosen experiment runs production extractions",
                              ["zotwise ingest adopt --experiment v1 --arm a K1=2"]),
    "zotwise ingest clear-hold": ("clear a failure hold so the paper is queued again",
                                   ["zotwise ingest clear-hold KEY"]),
    "zotwise ingest release": ("clear a false wrong-PDF hold for the paper's current PDF",
                                ["zotwise ingest release KEY"]),
    "zotwise refs": ("the citation graph: resolve references (network) or see its state",
                      ["zotwise refs status", "zotwise refs resolve -l 100"]),
    "zotwise experiment": ("experiments apart from the corpus; `zotwise experiment ACTION --help`",
                            ["zotwise experiment run -N x -k K1 --repeats 2 -n", "zotwise experiment report -N x"]),
    "zotwise experiment run": ("repeated extractions of chosen papers" + MODEL,
                                ["zotwise experiment run -N x -k K1 K2 --repeats 3 -n"]),
    "zotwise experiment api": ("one Messages or Batch API request per paper (costs money)",
                                ["zotwise experiment api -N x -k K1 -n"]),
    "zotwise experiment report": ("write the experiment's report.md (embeds with the models already in the Hugging Face cache, downloads none)",
                                   ["zotwise experiment report -N x"]),
    "zotwise experiment consolidate": ("repeated consolidate sessions on one set of inputs" + MODEL,
                                        ["zotwise experiment consolidate -N x -n"]),
    "zotwise experiment summaries": ("repeated summaries sessions on named concepts" + MODEL,
                                      ["zotwise experiment summaries -N x --concepts Name -n"]),
    "zotwise experiment equations": ("repeated equations sessions on named items" + MODEL,
                                      ["zotwise experiment equations -N x -k K1 -n"]),
    "zotwise consolidate": ("pass 2: which concept names are the same concept" + MODEL,
                             ["zotwise consolidate -n"]),
    "zotwise merges": ("the pending merges: review, accept, reject, revert",
                        ["zotwise merges review", "zotwise merges accept 3 4"]),
    "zotwise summaries": ("concept summaries and explainers for the hubs" + MODEL,
                           ["zotwise summaries -n", "zotwise summaries -l 20 -r batch_api -U 5"]),
    "zotwise equations fill": ("transcribe null equations from page images" + MODEL,
                                ["zotwise equations fill -n", "zotwise equations fill -k K1 --redo"]),
    "zotwise check": ("integrity checks of the extractions against their PDFs (takes the library lock)",
                       ["zotwise check -n", "zotwise check -k K1 K2"]),
    "zotwise check calibrate": ("scores for the check thresholds; reads the library, writes data/checks/calibration.md and .tsv",
                                ["zotwise check calibrate"]),
    "zotwise mcp": ("the ask tool server over stdio", ["zotwise mcp --print-config"]),
    "zotwise ask": ("the ask evaluation; `zotwise ask eval --help`", ["zotwise ask eval -N v1 -n"]),
    "zotwise ask eval": ("ask the evaluation questions headless" + MODEL,
                          ["zotwise ask eval -N v1 -n", "zotwise ask eval -N v1 --only 1,2"]),
    "zotwise ask eval report": ("the checks of one ask eval run, read only", ["zotwise ask eval report -N v1"]),
    "zotwise map build": ("group the hubs from scratch, name new groups and write the map notes" + MODEL
                          + "; --no-name and -n start none", ["zotwise map build -n", "zotwise map build"]),
    "zotwise map name": ("name groups with the pinned map-concepts skill" + MODEL,
                         ["zotwise map name --try 3", "zotwise map name"]),
    "zotwise doctor": ("check that this install is ready, one line per check; reads only, apart from a writability probe",
                        ["zotwise doctor", "zotwise doctor --no-zotero --json"]),
}


def help_for(prog: str) -> Tuple[str, List[str]]:
    """(the line, the examples) for `prog`, or nothing known."""
    return HELP.get(prog, ("", []))


# The top-level command list: every first word and what it does. A test fails on a first word missing here.
COMMANDS_HELP = [
    ("all", "index, embeddings (downloads the model once), database, notes, hubs and the concept map"), ("index | render | hubs", "one pass alone"),
    ("ingest", "extract papers due" + MODEL), ("refs", "the citation graph"),
    ("consolidate", "concept merges" + MODEL), ("merges", "the pending merges"),
    ("map", "the concept map: groups named by a skill" + MODEL),
    ("summaries", "concept summaries" + MODEL), ("equations", "null equations" + MODEL),
    ("check", "integrity checks"), ("db", "the corpus database"), ("mcp", "the ask tool server"),
    ("ask", "the ask evaluation" + MODEL), ("discovery", "new papers; run and triage" + MODEL),
    ("experiment", "experiments" + MODEL),
    ("related", "embedding comparison"), ("logs", "the logs' sizes, slimming transcripts"),
    ("doctor", "is this install ready"), ("control", "status, actions and jobs for the Claude app and chat"),
    ("config", "show config.toml, change one value, start one"),
    ("zotero inventory", "read Zotero and refresh the library snapshot (takes the library lock)"),
    ("zotero authorize", "ask Zotero for a local API key, so discovery can add ticked papers"),
    ("migrate-keys", "one-time: rename extraction files from stems to Zotero item keys"),
]

# Subcommands a command dispatches before its own parser, so argparse cannot list them itself.
SUBCOMMANDS_HELP: Dict[str, List[Tuple[str, str]]] = {
    "zotwise ask": [
        ("eval", "ask the evaluation questions headless" + MODEL),
        ("eval report", "the checks of one ask eval run, read only"),
        ("bench paperqa", "PaperQA2 beside ask-library: index, run (costs money), report, blind"),
    ],
}
