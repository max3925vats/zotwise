"""The scripts: unattended batches (auto_run.sh, and auto_backlog.sh through it), the weekly run, the Sunday
discovery run and the alert rematch pass."""

from typing import List, Tuple

from ..model import Action, Group, dry, p
from ..params import Param
from .common import EFFORT, FIVE_HOUR, MODEL, ROUTE, WEEKLY

GROUPS = [
    Group("scheduled", "Scheduled and unattended runs",
          "The runs that look after themselves: the scheduled ingest and the scheduled discovery, "
          "each started by a macOS schedule, and the batched run, which repeats one kind of model work in batches "
          "within your usage caps until nothing is left. Each has a check that only says what it would do."),
]

AUTO = "scripts/auto_run.sh"
TOTAL_HELP = "Stop after this many {what} in all (required; at most the [control] {cap})."
# The script's own -U/--usd-total: the spend across every batch of the auto run, any amount; the script gives each
# batch what is left, at most api_usd_cap_per_run.
USD_WHOLE = p("usd_total", "float", "Batch API only: spend at most this many US dollars across the whole batched run "
              "(any amount; each batch gets what is left, at most api_usd_cap_per_run).", "--usd-total",
              minimum=0.01)


def _script_params(cap: str, what: str) -> Tuple[Param, ...]:
    return (p("total", "int", TOTAL_HELP.format(what=what, cap=cap), "--total", minimum=1, cap=cap),
            p("batch", "int", f"{what.capitalize()} per batch.", "--batch", minimum=1, maximum=200),
            p("max_wait", "float", "Stop instead of waiting longer than this many hours for a reset.",
              "--max-wait", minimum=0, maximum=24), FIVE_HOUR, WEEKLY, USD_WHOLE)


def _auto(name: str, tail: Tuple[str, ...], cap: str, what: str, task: str, line: str, help: str,
          extra: Tuple[Param, ...] = (), tail_extra: Tuple[Param, ...] = ()) -> List[Action]:
    act = Action(name=f"auto_run.{name}", group="scheduled", kind="write", program=AUTO, tail=("--", *tail),
                 params=(*_script_params(cap, what), *extra), tail_params=(*tail_extra, MODEL, EFFORT, ROUTE),
                 locks="library", model_task=task, long=True, paid="route", line=line, help=help)
    # The check keeps the dollar numbers: on the Batch API route it refuses to plan without them, as the run does.
    check = dry(act, flag="--check", keep=("batch", "total", *(q.name for q in (*extra, *tail_extra)), "route",
                                           "usd_total"),
                note="This is the check: it prints the caps, the usage now and what would run, and runs nothing.")
    return [act, check]


_EXTRACTED = p("extracted_with", "model", "The model whose extractions are redone.", "--extracted-with",
               required=True)
_COLLECTION = p("collection", "text", "Only items in this Zotero collection.", "--collection")
_GROUPS = (p("groups", "path", "One run per concept group in this file.", "--groups"),
           p("start", "int", "With groups: begin at this group.", "--start", minimum=1, maximum=10000))

SCRIPTS: List[Action] = [
    *_auto("ingest", ("ingest",), "max_papers", "papers", "ingest", "Extract the papers due, in batches",
           "Runs ingest again and again in batches, waiting out the 5-hour usage window and stopping at the "
           "weekly cap, until nothing is due or the total is reached. Can run for many hours; each batch is an "
           "ordinary ingest.", tail_extra=(_COLLECTION,)),
    *_auto("rerun_older", ("ingest", "rerun", "--older-only"), "max_papers", "papers", "ingest",
           "Rerun the papers made with an older skill, in batches",
           "Extracts again, batch after batch within the usage caps, every paper whose newest extraction was made "
           "with an older skill. Older records are kept. Can run for many hours."),
    *_auto("rerun_model", ("ingest", "rerun"), "max_papers", "papers", "ingest",
           "Rerun the papers made with one model, in batches",
           "Extracts again, batch after batch within the usage caps, every paper whose newest extraction was made "
           "with the named model. Older records are kept.", tail_extra=(_EXTRACTED,)),
    *_auto("summaries", ("summaries",), "max_concepts", "concepts", "summaries",
           "Write the due concept summaries, in batches",
           "Runs summaries batch after batch within the usage caps until no concept is due or the total is "
           "reached, re-rendering the hubs after each. Can run for many hours.", extra=_GROUPS),
    *_auto("equations", ("equations", "fill"), "max_equations", "equations", "equations",
           "Transcribe the empty equations, in batches",
           "Runs the equations fill batch after batch within the usage caps until none is due or the total is "
           "reached. Can run for many hours."),
]
for _src in ("backlog", "backfill"):
    SCRIPTS += _auto(f"{_src}_triage", ("discovery", _src, "triage"), "max_candidates", "candidates", "triage",
                     f"Triage the {_src}, batch after batch",
                     f"Triages the {_src} one ranked batch after another until it is done or a stop rule fires "
                     f"(the usage caps on the subscription, the spend on the Batch API). Gives way to a "
                     f"scheduled ingest in progress, however it was started: it finishes the batch under way, starts "
                     f"no other until that run has ended, then goes on by itself. Can run for days.",
                     tail_extra=(p("fallback", "enum", "At a usage limit, go on through the Batch API (costs "
                                   "money; app only).", "--fallback", choices=("batch_api",)),
                                 p("usd_cap", "float", "Batch API: spend at most this per batch (its own cap; "
                                   "it may be higher than api_usd_cap_per_run).", "--usd-cap", minimum=0.01,
                                   maximum=500, prefill="api_usd_cap_per_run"),
                                 p("date_from", "month_or_date", "The first date.", "--from"),
                                 p("date_to", "month_or_date", "The last date.", "--to")))

_WEEKLY = "scripts/weekly_run.sh"
_SUNDAY = "scripts/discovery_run.sh"
_SCHEDULE_WARNING = ("This changes your Mac's launchd schedule for {what}. Uninstalling stops the scheduled runs "
                     "until it is installed again; installing again undoes it.")
SCRIPTS += [
    # Its start checks the usage caps of its first step, ingest, as the scheduled run does before it begins;
    # each later step checks its own task's caps inside the script.
    Action(name="weekly_run.now", group="scheduled", kind="write", program=_WEEKLY, fixed=("--now",),
           locks="both", long=True, network=True, model_task="ingest", paid="config", line="Scheduled ingest, now",
           help="Runs the scheduled ingest once now: preconditions, the papers ticked in the Discovery notes added to "
                "Zotero (the one write to Zotero), ingest, consolidate, summaries and equations when "
                "due (model sessions within your usage caps; refused at a cap), the checks, the render (and one before "
                "the summaries when merges were applied), then a note in the vault and a notification. This is what "
                "the Tuesday schedule runs; it usually takes several hours."),
    Action(name="weekly_run.dry_run", group="scheduled", kind="read", program=_WEEKLY, fixed=("--dry-run",),
           long=True, line="What the scheduled ingest would do",
           help="Prints what each step of the scheduled ingest would do, running nothing and writing nothing. It only "
                "checks whether Zotero answers and never opens it; the real run opens it. Takes a minute or two."),
    Action(name="weekly_run.install", group="scheduled", kind="write", program=_WEEKLY, fixed=("--install",),
           line="Install the weekly schedule",
           help="Writes and loads the macOS launchd agent that starts the scheduled ingest, at the day and time in the "
                "[weekly_run] table of config.toml. Installing again replaces it.",
           warning=_SCHEDULE_WARNING.format(what="the scheduled ingest")),
    Action(name="weekly_run.uninstall", group="scheduled", kind="write", program=_WEEKLY, fixed=("--uninstall",),
           line="Remove the weekly schedule",
           help="Unloads the launchd agent of the scheduled ingest and removes its file, so no scheduled ingest starts by "
                "itself. Install it again to bring the schedule back.", warning=_SCHEDULE_WARNING.format(what="the scheduled ingest")),
    Action(name="discovery_run.now", group="scheduled", kind="write", program=_SUNDAY, locks="both", long=True,
           network=True, model_task="triage", cap_at_start=False, paid="config", line="Scheduled discovery, now",
           help="Runs the scheduled discovery once now: preconditions, zotwise discovery run (the papers ticked in the "
                "Discovery notes added to Zotero, the one write to Zotero; feeds, scoring, triage in model "
                "sessions, the note), then a notification. A start at a usage cap is not refused: "
                "fetching and scoring still run, and triage stops at the cap and names it (only the scheduled run "
                "waits); the fetched papers are stored, and Judge the due "
                "candidates then Write note finish it later. When triage_fallback is on (off by "
                "default), a real usage-limit rejection (not a usage cap) sends the rest to the Batch API, within "
                "api_usd_cap_per_run, when you let it use the Batch API. Takes about an hour."),
    Action(name="discovery_run.dry_run", group="scheduled", kind="read", program=_SUNDAY, fixed=("--dry-run",),
           network=True, line="Check: the scheduled discovery's preconditions and its check",
           help="Checks the preconditions, saying whether Zotero answers; it opens nothing. Then runs the "
                "discovery check, which sends one small request to each service and writes nothing."),
    Action(name="discovery_run.collect_only", group="scheduled", kind="write", program=_SUNDAY,
           fixed=("--collect-only",), locks="both", long=True, network=True,
           line="Collect only, now: the preconditions, then fetch and score",
           help="Checks the preconditions, then fetches, stores and scores as the scheduled discovery does, without "
                "triage or a note. The weekly window stays where it is."),
    Action(name="discovery_run.install", group="scheduled", kind="write", program=_SUNDAY, fixed=("--install",),
           line="Install the discovery schedule",
           help="Writes and loads the launchd agent that starts the scheduled discovery at the day and time in the "
                "[discovery_run] table of config.toml; empty keys follow the scheduled ingest (two days before it, at "
                "06:00). Installing again replaces it, and is needed after either changes.",
           warning=_SCHEDULE_WARNING.format(what="the scheduled discovery")),
    Action(name="discovery_run.uninstall", group="scheduled", kind="write", program=_SUNDAY,
           fixed=("--uninstall",), line="Remove the discovery schedule",
           help="Unloads the launchd agent of the scheduled discovery and removes its file. Install it again to bring the schedule back.",
           warning=_SCHEDULE_WARNING.format(what="the scheduled discovery")),
    Action(name="discovery_run.install_nightly", group="scheduled", kind="write", program=_SUNDAY,
           fixed=("--install-nightly",), line="Install the nightly discovery collect",
           help="Writes and loads the launchd agent that fetches, stores and scores every night at "
                "discovery_collect_time, with no model and no note; the scheduled discovery triages what the nights "
                "collected. Refused while discovery_collect_nightly is false, and needed again after changing the "
                "time.",
           warning=_SCHEDULE_WARNING.format(what="the nightly discovery collect")),
    Action(name="discovery_run.uninstall_nightly", group="scheduled", kind="write", program=_SUNDAY,
           fixed=("--uninstall-nightly",), line="Remove the nightly discovery collect",
           help="Unloads the launchd agent of the nightly discovery collect and removes its file. The scheduled discovery "
                "then fetches the whole week itself.",
           warning=_SCHEDULE_WARNING.format(what="the nightly discovery collect")),
    Action(name="rematch_run.now", group="scheduled", kind="write", program="scripts/rematch_run.sh",
           locks="discovery", long=True, network=True,
           params=(p("days", "int", "Give up after this many days.", "--days", minimum=1, maximum=30),
                   p("wait_minutes", "int", "Minutes between a stopped pass and the next.", "--wait-minutes",
                     minimum=1, maximum=1440)),
           line="The alert rematch pass, until it completes",
           help="Runs the alert rematch again and again until every listing is resolved into the rematch cache, "
                "keeping the Mac awake. Uses the network and can take days. It writes only the rematch cache; when "
                "the pass completes, zotwise writes data/discovery/rematch_report.md and "
                "data/discovery/alert_resolve_review.xlsx. Apply afterwards with the rematch apply action "
                "(zotwise discovery alerts rematch --apply)."),
    Action(name="rematch_run.check", group="scheduled", kind="read", program="scripts/rematch_run.sh",
           fixed=("--check",), line="How far the rematch pass is and what would run",
           help="Prints how far the rematch pass is and what the script would run. It runs nothing."),
]
