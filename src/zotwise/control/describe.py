"""What each status field counts, in one plain sentence, so a reader (the app's "?" popovers, a chat) never has to
guess a number's meaning from its key. Each sentence also says what the field does not count where a misreading
is likely: a count without a stated cause must not be read as having one.

Keys are "<section>.<field path>"; the snapshot carries the entries of the sections it computed.
"""

from typing import Dict, Iterable

__all__ = ["DESCRIBE", "for_sections"]

DESCRIBE: Dict[str, str] = {
    "locks.library": "Who holds the library lock now (the stores, out/ and the vault's paper and hub folders), or "
                     "null when it is free.",
    "zotwise.version": "The zotwise package version.",
    "zotwise.loaded_commit": "The commit this process loaded when it started (a chat's tool server keeps it until "
                             "the Claude app is restarted); null outside a git checkout.",
    "zotwise.commit": "The repository's commit now; null outside a git checkout.",
    "zotwise.behind": "True when the files under src/ or scripts/ (paths and contents) differ from those this "
                      "process loaded when it started: it runs older code, and restarting it (the Claude app, for "
                      "a chat) loads the new. Edits not yet committed count; a commit that changes only specs or "
                      "docs leaves it false.",
    "zotwise.app_sha256": "The sha256 of app/zotwise.html in the repository now; null when there is none. The app "
                          "compares it with the hash of the page it was published from: only a change to the page "
                          "itself means the app should be republished.",
    "locks.discovery": "Who holds the discovery lock now (discovery.sqlite and the Discovery folder), or null when "
                       "it is free.",
    "locks.legacy": "A lock file left by a run started before the library and discovery locks existed, or null.",
    "jobs": "Control jobs (actions started from the app or `zotwise control start`; a chat dry run runs to its end and "
            "is never a job) still "
            "running. Scheduled runs started by launchd are never listed here; one holding a lock shows under "
            "locks.",
    "last_runs.weekly": "Scheduled ingest (scripts/weekly_run.sh): the newest block of data/weekly_run.log: when it started and ended, its "
                        "outcome and its note. Null when the log has no run yet. state is ended (it has its end "
                        "line; a run stopped by a signal writes 'stopped (SIGTERM)' or the like, and one a step "
                        "broke 'failed (consolidate exited 1)' or the like), running (no end "
                        "line yet and the process its start line names, pid, lives; see waiting: a run waiting for "
                        "usage holds no lock), stopped (no end line and that process is gone, or the Mac booted "
                        "after the run started, so it was killed from outside, for example by a restart: outcome then reads 'stopped (no end line)', "
                        "last_line_at gives its last line's time, and fix is 'scripts/weekly_run.sh --now', since "
                        "nothing resumes it on its own; a run whose end line says a signal stopped it, 'stopped (SIGTERM)' or "
                        "the like, has that fix too), or unknown (a run from before the start line named its "
                        "process, started after the Mac last booted and less than two days old: running, or killed; "
                        "older, or started before the boot, it reads stopped). A run that "
                        "stopped at a step still writes its note, so a stopped run may still have a note. note is "
                        "null when the file the log names is no longer there; note_gone is then true.",
    "last_runs.sunday": "Scheduled discovery: the newest real discovery run recorded in discovery.sqlite. outcome is the feeds' alone "
                        "(written when they finish, which moves the weekly window); parts gives the feeds, the "
                        "triage and the note apart, with parts.text the line to show (for example: feeds ok, "
                        "triage stopped at 72 of 310, no note). With no triage record yet, triage reads 'not "
                        "finished' only while the run holds its lock or waits for usage, and 'stopped' after; "
                        "triaged then counts the verdicts stored so far. note "
                        "is this run's own note, null when it wrote none; log is its run log. A run writes "
                        "its row as it starts, with outcome empty: parts.text reads feeds running while it holds the "
                        "discovery lock, and stopped before the feeds finished once its process is gone. "
                        "outcome partial: <feeds> is a run where those feeds failed and the others finished: a "
                        "good run, which moves the window; its result follows its triage and note, result_why "
                        "names the failed feeds first, and feeds_partial lists them (empty otherwise). Only "
                        "failed: <feeds>, every feed failing, is an error.",
    "last_runs.auto_run": "The first and last lines of the batched run that started last, from data/auto_run.log.",
    "last_runs.result": "On weekly, sunday and auto_run: how the run ended, the one word screens colour by. "
                        "running; finished (it ended normally, including a run that had nothing to do: 'nothing "
                        "extracted', 'nothing due', triage skipped); stopped (it ended partway and nothing broke: a "
                        "usage cap, a lock another run held, a signal or a stop by hand, a run with no end line whose "
                        "process is gone, a discovery run whose triage stopped, a consolidate the session refused partway: "
                        "'consolidate refused partway'); error (something broke: exit 1, 2 or "
                        "4, a weekly 'end: failed (<step> exited N)' when a step broke, discovery feeds that failed). "
                        "A weekly run from before that end line, whose 'end: stopped' step ended on exit 1, 2 or 4, "
                        "reads error too. Read from the run's end lines, exit "
                        "codes and outcome parts, never from words in the outcome text.",
    "last_runs.result_why": "A short reason for result, for example 'weekly usage cap', 'stopped by SIGTERM', "
                            "'nothing extracted', 'exit 2', the step a weekly run stopped at with its reason, or "
                            "the step that broke with its exit code ('consolidate exited 1').",
    "jobs.result": "On each control job: running, finished (exit 0), stopped (exit 3, a usage cap; exit 5, a lock "
                   "another run held; a signal; or no exit code: it ended before its wrapper could write one) or "
                   "error (exit 1, 2, 4 or any other code). result_why gives its outcome words: 'stopped at a "
                   "usage cap' (exit 3), 'stopped: another run holds the lock' (exit 5), 'stopped by SIGTERM' (a "
                   "signal), 'ended without an exit code', or 'exit N'.",
    "last_runs.waiting": "Scheduled runs waiting for the 5-hour usage window now (run: weekly run for Scheduled ingest, discovery run "
                         "for Scheduled discovery, or auto run for a Batched run started on its own), read from the run's own log: its waiting "
                         "line, since, until and its message. kind is usage, or lock when the weekly run waits at "
                         "its start for another run's library lock, or an auto run waits for a lock another run took "
                         "during its usage wait (until is then the end of its 2-hour lock wait). A wait followed by "
                         "the run's end line, begun before the Mac last booted, or whose waiting process (named on "
                         "its waiting line) is gone, is over and not listed. A run that waits holds no lock, so it "
                         "shows under no lock and no job; it is not idle and goes on by itself: a usage wait at "
                         "until, a lock wait as soon as the lock is free, giving up at until. kind weekly_run is a "
                         "backlog, backfill or trial-arm triage giving way to a weekly run in progress: it is running, "
                         "not stopped and not waiting for usage, it has no until, and it goes on when that run ends.",
    "usage.state": "current: a subscription usage reading at least one of whose windows resets in the future. "
                   "stale: every window of the newest reading has passed its reset time, so it says nothing about "
                   "usage now. none: no session log holds a reading. Only a current reading gives percentages.",
    "usage.status": "The status field of that reading as the service sent it (allowed, allowed_warning, "
                    "rejected), or none; it describes the moment of the reading, so it is stale with it.",
    "usage.rejected": "True only when the reading is a rejection whose window has not reset yet; rejected_until "
                      "says when it lifts.",
    "usage.rejected_until": "When the rejection in the reading lifts (its reset time), or null when the reading is "
                            "not a current rejection.",
    "usage.five_hour.resets": "When the 5-hour window resets, from a current reading; null otherwise.",
    "usage.weekly.resets": "When the weekly window resets, from a current reading; null otherwise.",
    "usage.five_hour.pct": "Percent of the 5-hour subscription window used, from a current reading; null when the "
                           "window has reset since the reading (a new window the reading cannot speak for: "
                           "reset_since_reading is true), or the reading is stale or missing (never 0 for an "
                           "unknown).",
    "usage.weekly.pct": "Percent of the weekly subscription window used, from a current reading; null when the "
                        "window has reset since the reading (reset_since_reading is true), or the reading is stale "
                        "or missing (never 0 for an unknown).",
    "usage.five_hour.reset_since_reading": "True when the reading had this window and its reset time has passed "
                                           "since: the window started anew after the reading.",
    "usage.weekly.reset_since_reading": "True when the reading had this window and its reset time has passed "
                                        "since: the window started anew after the reading.",
    "usage.from_log": "The log the reading came from: its kind (production or experiment), its source (what "
                      "wrote it: map, summaries, extraction and so on), when it was written and its age in hours. "
                      "An experiment log counts only while it is newer than every other log outside "
                      "experiments/, for this status and every cap check alike.",
    "usage.over": "For each task, the windows whose reading is at or over that task's cap, so no new session of "
                  "that task starts until the window resets (at the caps in config.toml; a run's own -H or -W can "
                  "go past them).",
    "usage.caps": "The usage caps in force for each task (percent of each window at which no new session starts) "
                  "and where each value comes from (built-in, [usage] or the task's own table).",
    "corpus.papers.on_hold_by_kind": "on_hold split by reason: failures, refusals, wrong_pdf (the PDF looks like "
                                     "another paper) and shared_pdf (the same PDF on another item).",
    "corpus.papers.extracted": "Papers the ingest counts as extracted: a valid JSON from a kept extraction at the "
                               "current skill version, or a valid JSON at another skill version. The same set "
                               "keeps extracted papers out of on_hold.",
    "corpus.papers.inventory_age_hours": "How old the Zotero snapshot (inventory.json) that waiting is read from "
                                         "is, in hours; null when there is none.",
    "corpus.papers.inventory_version": "The Zotero library version the snapshot (inventory.json) was taken at; "
                                       "null with no snapshot. `zotero inventory --if-changed`, which the app runs "
                                       "before each refresh, retakes it only when Zotero's version differs.",
    "corpus.papers.weekly_max_papers": "[weekly_run] max_papers: the most papers the next weekly run extracts of "
                                       "those waiting; the rest wait for the run after.",
    "corpus.papers.state_age_hours": "How old the state database that on_hold and the refusals are read from is, "
                                     "in hours; null when there is none.",
    "corpus.papers.waiting": "Papers the next ingest would queue, by the queue's own rule on the last saved Zotero "
                             "inventory; null when there is no inventory yet.",
    "corpus.papers.on_hold": "Papers not extracted that are held now, for any reason (by_kind splits them). "
                             "Extracted papers are never counted, even if an old hold flag is still set on them.",
    "corpus.papers.refused_waiting": "Papers a model refused at the current skill version that are not extracted "
                                     "now. Held ones among them are also in on_hold; unheld ones are queued again, "
                                     "so they are also in waiting.",
    "corpus.papers.refused_then_extracted": "Papers a model refused at the current skill version that count as "
                                            "extracted now (at any skill version, by any model and any route). "
                                            "It does not say which came first, nor which route.",
    "corpus.papers.ever_refused": "Every paper with a refusal count at the current skill version: "
                                  "refused_waiting plus refused_then_extracted.",
    "corpus.papers.extracted_with_other_model": "Papers whose newest extraction requested a model other than the "
                                                "configured one (configured_model). It does not say why: a hand "
                                                "run with --model, an older config, an experiment adopted, or the "
                                                "refusal fallback when one is configured.",
    "corpus.papers.configured_model": "The extraction model set in config.toml (`model`).",
    "corpus.papers.extracted_with_other_model_and_refused_before": "How many of extracted_with_other_model were "
                                                                   "also refused by some model before. An overlap, "
                                                                   "not a cause.",
    "corpus.papers.extracted_by_model": "Extracted papers per model the newest kept extraction requested, most "
                                        "first. A paper whose extraction was never recorded is not in it.",
    "corpus.papers.refused_then_extracted_elsewhere": "Papers one model refused at the current skill version and "
                                                      "another extracted, other than the configured one. A paper "
                                                      "extracted on the model that refused it is not counted, and "
                                                      "the refusal fallback list plays no part.",
    "corpus.papers.refusal_fallback": "The models the refusal fallback sends refused papers to "
                                      "(extract_refusal_models); empty means the fallback is off.",
    "corpus.database.built": "When data/corpus.sqlite was last written.",
    "corpus.render.last": "When the configured vault was last rendered successfully, as every render step records "
                          "it (the plain all, render and hubs, and the corpus render of ingest, summaries and the "
                          "weekly run); null before the first recorded one. A failed render does not count.",
    "corpus.render.by": "Which step did that render (all, render, hubs, or corpus render for ingest, summaries "
                        "and the weekly run).",
    "concepts.summaries_due": "Concept hubs whose summary is missing or out of date, not counting hubs held as "
                              "refused on the summary model (summaries_refused; summaries status lists them).",
    "concepts.summaries_refused": "Hubs whose summary is due but held back as refused on the summary model, or "
                                  "sent straight to the refusal fallback.",
    "concepts.equations_due": "Equations an equations fill would transcribe now.",
    "concepts.null_equations": "Equations an extraction left empty in the JSONs, whatever became of them: due, "
                               "with a stored answer, held as refused, or without a page or PDF.",
    "concepts.equations_stored": "Of null_equations, those with a stored answer from an equations fill.",
    "concepts.equations_no_page_or_pdf": "Of null_equations, those a fill cannot reach: no page given, or no PDF "
                                         "found.",
    "concepts.merges_pending": "Concept merge proposals waiting for review.",
    "map.exists": "Whether data/concept_map.yaml exists; the other map counts are absent without it.",
    "map.areas": "Top-level areas in the concept map.",
    "map.groups": "Middle-level groups in the concept map, named or not.",
    "map.named": "Groups with a name and an area (from the naming skill or written by you).",
    "map.user": "Groups you renamed or moved, which zotwise never changes.",
    "map.hubs_placed": "Concept hubs (with enough papers for a main hub) that sit in at least one group. Smaller "
                       "hubs are placed at render time and not counted here.",
    "map.by_meaning": "Of the hubs placed, those the second pass placed by meaning (their papers' cached Related "
                      "vectors close to a group's, at map_place_min_similarity or above), not by shared papers.",
    "map.unplaced": "Main hubs no group holds: new hubs whose best group held too little of their shared papers "
                    "(map_place_min_share) and that no group was close enough to in meaning "
                    "(map_place_min_similarity), listed on Map.md to file by hand.",
    "map.proposal": "A regroup proposal is waiting for Accept or Reject; nothing in the map changes until then.",
    "map.proposal_text": "The waiting regroup proposal as written to data/concept_map_proposal.md: the groups "
                         "that would appear, split, merge or retire and the hubs that would move.",
    "discovery.candidates": "Every candidate paper in discovery.sqlite, triaged or not.",
    "discovery.waiting_for_triage": "The weekly triage queue itself, the number discovery status prints: "
                                    "candidates above the bar in use (or weekly Scholar Alert items) outside the "
                                    "library, not cut, not held out of weekly triage, not in a pending batch, "
                                    "with no verdict and not failed twice, sighted by a weekly run. Null when it "
                                    "cannot be told (no store, no bar, no triage tables).",
    "discovery.explore_runs": "Each explore run (`zotwise discovery explore`): its target, papers pulled, above "
                              "the bar, triaged, read, still to triage and its note. still to triage counts what "
                              "explore triage would take now: above the bar and not yet triaged, less papers in the "
                              "library, cut, in a batch still out or failed twice under the current prompt, so "
                              "above the bar minus triaged can be larger.",
    "discovery.held_out_of_weekly": "Papers an old look-back pulled in, held out of weekly triage and the weekly "
                                    "note; since the migrate they belong to an explore run (held_explore_run), "
                                    "which triages them. A later weekly sighting releases one.",
    "discovery.held_above_bar": "Of held_out_of_weekly, those above the bar in use.",
    "discovery.held_explore_run": "The explore run the held papers belong to, or null before the migrate.",
    "discovery.explore_only": "Candidates outside the library seen only by explore runs, less those a cut that "
                              "is on removes: each explore run triages its own, and they are never in the weekly "
                              "queue.",
    "discovery.backlog_only": "Candidates outside the library seen only by Scholar Alert backlog or backfill runs "
                              "(an explore sighting beside it allowed), less those a cut that is on removes: their "
                              "own triage reaches them, never the weekly queue.",
    "discovery.lookback_to_triage": "Papers the held papers' explore run (the look-back, held_explore_run) "
                                    "still has to triage, by that run's own count (its to_triage in "
                                    "explore_runs); 0 when no explore run holds them. One of three triage piles "
                                    "with waiting_for_triage and backlog_to_triage, which never share a paper and "
                                    "are never added up.",
    "discovery.backlog_to_triage": "Backlog and backfill papers waiting for their triage, by the queue backlog "
                                   "and backfill triage take from, over every alert date and month: above the bar "
                                   "in use, outside the library, not triaged, not failed twice, not a seen record, "
                                   "less cut papers, open backlog batches and pending Batch API batches. One of "
                                   "three triage piles with waiting_for_triage and lookback_to_triage, which never "
                                   "share a paper and are never added up. A backlog window triages only down to "
                                   "its stop point, so not all of these will be judged. Null when it cannot be "
                                   "told (no bar, no pinned triage skill).",
    "discovery.store": "The store and where its papers came from: total (as candidates); weekly, outside the "
                       "library with a weekly sighting, not held and not cut; backlog_only (as that field); "
                       "lookback, the held pile (held_out_of_weekly); slimmed, seen records (old papers below the "
                       "bar and never triaged, kept with identifiers, title and dates only). Library papers, "
                       "explore-only, cut and unsighted papers make up the rest.",
    "discovery.store_file_mb": "The size of discovery.sqlite in MB, from SQLite's page count; null with no store.",
    "discovery.free_inside_mb": "Space freed inside discovery.sqlite (by the tidy or deletes) that `discovery "
                                "compact` would give back to the disk, in MB; null with no store.",
    "discovery.no_identifier": "Candidates outside the library with no DOI, arXiv, PubMed or PMC ID, or ISBN: what "
                               "the no_identifier cut removes (whether or not it is on).",
    "discovery.ticked_added": "Papers ticked in Discovery notes (weekly, explore, backlog and backfill) and added to Zotero "
                               "so far.",
    "discovery.ticked_already": "Papers ticked in Discovery notes that were in Zotero already, so not added.",
    "discovery.ticked_left": "Ticked lines the last run that added ticked papers left alone: their paper could not be "
                              "found, their hidden tag is gone, or a mark was typed by hand. Its log names them; null "
                              "before a run has counted.",
    "discovery.reference_papers": "Library papers in the discovery_reference_collections, which discovery ignores; "
                                  "null when none are named or the Zotero snapshot cannot say.",
    "discovery.collected_through": "Each dated feed that is configured: name, as a person reads it; day, the day it is fetched through "
                                   "(null before its first run), behind_days, how far that is behind the day of "
                                   "the newest real run or nightly collect, and late, true past 7 days. A feed "
                                   "that fails keeps its day and is asked from it next run, so a late feed is one "
                                   "that keeps failing.",
    "discovery.add_collection": "The Zotero collection ticked papers go to (discovery_add_collection); empty is off.",
    "holds.holds": "Papers not extracted that are held now, each with its kind, reason, the action that "
                   "clears it and its title from the Zotero inventory (null when the inventory lacks it).",
    "holds.refusals_ever": "Every refusal count at the current skill version, one row per paper and model. "
                           "extracted_since says the paper was extracted afterwards; held_now says it is held and "
                           "still waiting. A row with extracted_since true is history, not a hold. title as in holds.",
    "merges.pending": "Concept merge proposals of medium or low confidence waiting for review; accept or reject "
                      "each by its id.",
    "merges.runs": "Consolidate runs with merges applied (high confidence goes in without review), newest first, "
                   "with how many each applied; a revert takes a run's merges back out.",
    "schedules.weekly": "Scheduled ingest's launchd agent: installed or not, the day and time config.toml gives "
                        "(when, source config), the time it was installed with (installed_when, read from its "
                        "plist), and the next run from that time (null when not installed, or when the installed time "
                        "cannot be read). fix names the install command when it is not installed or its time "
                        "differs from the config or cannot be read.",
    "schedules.sunday": "Scheduled discovery's launchd agent, the same fields: when is [discovery_run]'s day and "
                        "time, with source config, or weekly run when both keys are empty and follow the weekly "
                        "run (two days before it, at 06:00).",
    "schedules.collect": "Nightly discovery collect's launchd agent (a collect-only run): the same fields, when a daily HH:MM "
                         "(discovery_collect_time); on is discovery_collect_nightly; last is the last night's "
                         "result (last, an ISO time; code; failures, the failed nights in a row; partial, the feeds "
                         "that failed on a night whose other feeds finished, a good night that does not count as a "
                         "failure; state, finished or error by the exit code; result_why, the failed feeds of a "
                         "partial night or the exit code of a failed one; result, the run's last line), null "
                         "before the first night. It fetches, stores and scores, with no model.",
    "notes.weekly": "The note the last Scheduled ingest wrote, as its own block of data/weekly_run.log names it; null "
                    "when that run wrote none (still running, or killed before its report). A run stopped at a "
                    "step still writes one. Never just the newest file in the folder.",
    "notes.weekly_state": "written, the last run's note is no longer in the vault (the log names a file that "
                          "is gone), the last run wrote no note, or no weekly run yet.",
    "notes.sunday": "The note the last Scheduled discovery wrote, from its own record (counts.note.file); null when that "
                    "run wrote none (stopped at a cap or in triage, or still running). Never just the newest file "
                    "in the folder, which can be a trial note or an older run's.",
    "notes.sunday_state": "written, the last run wrote no note, or no discovery run yet.",
    "runs_history.top": "The scheduled runs, each with its last run and its next start: Scheduled ingest (the "
                        "weekly run), Scheduled discovery (the discovery run) and Nightly discovery collect. "
                        "installed false means the schedule is not installed and next is null; last is null before "
                        "the first run.",
    "runs_history.groups": "Every other run, newest first, in groups by kind: batched (each scripts/auto_run.sh "
                           "run, naming the command it batched), consolidate, summaries (summaries and equations), "
                           "triage, checks_map (checks and the concept map) and other. Read from each command's run "
                           "log in data/logs/runs/, the run records, data/auto_run.log and the control jobs. Left "
                           "out: dry runs, read-only commands and lab experiments (experiment, ask eval).",
    "runs_history.rows": "Each run: name, started, ended, a short outcome, result and result_why (as on last_runs; "
                         "a typed command keeps no exit code, so its result comes from its run log's last lines and "
                         "its run record), log, started_by (typed, app, batched, scheduled_ingest or "
                         "scheduled_discovery) with started_in naming the runner, and job when the app started it. "
                         "A consolidate run carries run_id and revert: applies while its merges are still in the "
                         "merges file, reverted once every merge it applied has been taken back out.",
    "runs_history.bounds": "The read caps: the newest max_runs runs of each group within max_days days; "
                           "left_out_by_cap counts the runs within the days past that number, over every group.",
    "runs_history.last": "The most recent zotwise command that took the library or the discovery lock, wherever it "
                         "was started, from the lock history (logs/lock_history/, this month's file or last month's): "
                         "name is its History name (the scheduled or batched run that started it, when one did), "
                         "command the lock holder's words, started when it took the lock, ended when it let go (null "
                         "while it holds it), result, result_why and outcome as History reads its run log (the "
                         "runner's own result when a runner started it), and log. Experiments and ask eval count; dry "
                         "runs and the app's background snapshot check (holder `zotero inventory --if-changed`) do "
                         "not, so the run before shows; a typed `zotero inventory` does. A take with no run log keeps the holder's words as name and a null result. "
                         "Null with no take on file.",
}


def for_sections(names: Iterable[str]) -> Dict[str, str]:
    """The entries for the named sections only."""
    wanted = set(names)
    return {k: v for k, v in DESCRIBE.items() if k.split(".", 1)[0] in wanted}
