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
    "locks.discovery": "Who holds the discovery lock now (discovery.sqlite and the Discovery folder), or null when "
                       "it is free.",
    "locks.legacy": "A lock file left by a run started before the library and discovery locks existed, or null.",
    "jobs": "Control jobs (actions started from the app, a chat dry run or `zotwise control start`) still "
            "running. Scheduled runs started by launchd are not listed here unless they took a lock.",
    "last_runs.weekly": "The newest block of data/weekly_run.log: when the weekly run started and ended, its "
                        "outcome and its note. Null when the log has no run yet.",
    "last_runs.sunday": "The newest discovery run recorded in discovery.sqlite, with its outcome and counts. "
                        "An empty outcome means it is still running or was stopped.",
    "last_runs.auto_run": "The first and last lines of the newest block of data/auto_run.log.",
    "usage.state": "current: a subscription usage reading whose window resets in the future. stale: the newest "
                   "reading has passed its reset time or has none, so it says nothing about usage now. none: no "
                   "session log holds a reading. Only a current reading gives percentages.",
    "usage.status": "The status field of that reading as the service sent it (allowed, allowed_warning, "
                    "rejected), or none; it describes the moment of the reading, so it is stale with it.",
    "usage.rejected": "True only when the reading is a rejection whose window has not reset yet.",
    "usage.five_hour.resets": "When the 5-hour window resets, from a current reading; null otherwise.",
    "usage.weekly.resets": "When the weekly window resets, from a current reading; null otherwise.",
    "usage.five_hour.pct": "Percent of the 5-hour subscription window used, from a current reading; null when the "
                           "reading is stale or there is none (never 0 for an unknown).",
    "usage.weekly.pct": "Percent of the weekly subscription window used, from a current reading; null when the "
                        "reading is stale or there is none (never 0 for an unknown).",
    "usage.from_log": "The session log the reading came from, its kind (a production or an experiment log) and "
                      "when it was written. An experiment log counts only when it is newer than every production "
                      "session log.",
    "usage.caps": "The usage caps in force for each task (percent of each window at which no new session starts) "
                  "and where each value comes from (built-in, [usage] or the task's own table).",
    "corpus.papers.on_hold_by_kind": "on_hold split by reason: failures, refusals, wrong_pdf (the PDF looks like "
                                     "another paper) and shared_pdf (the same PDF on another item).",
    "corpus.papers.extracted": "Papers with a kept extraction JSON at any skill version.",
    "corpus.papers.waiting": "Papers the next ingest would queue, by the queue's own rule on the last saved Zotero "
                             "inventory; null when there is no inventory yet.",
    "corpus.papers.on_hold": "Papers not extracted that are held now, for any reason (by_kind splits them). "
                             "Extracted papers are never counted, even if an old hold flag is still set on them.",
    "corpus.papers.refused_waiting": "Papers a model refused at the current skill version that have not been "
                                     "extracted since. Held ones among them are also in on_hold.",
    "corpus.papers.refused_then_extracted": "Papers a model refused at the current skill version that were "
                                            "extracted afterwards, by any model and any route. It does not say "
                                            "which route.",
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
    "corpus.papers.refusal_fallback": "The models the refusal fallback sends refused papers to "
                                      "(extract_refusal_models); empty means the fallback is off.",
    "corpus.database.built": "When data/corpus.sqlite was last written.",
    "corpus.render.last": "When the last `zotwise all` or render run log was written.",
    "concepts.summaries_due": "Concept hubs whose summary is missing or out of date.",
    "concepts.equations_due": "Equations an equations fill would transcribe now.",
    "concepts.null_equations": "Equations an extraction left empty, due or not.",
    "concepts.merges_pending": "Concept merge proposals waiting for review.",
    "map.exists": "Whether data/concept_map.yaml exists; the other map counts are absent without it.",
    "map.areas": "Top-level areas in the concept map.",
    "map.groups": "Middle-level groups in the concept map, named or not.",
    "map.named": "Groups with a name and an area (from the naming skill or written by you).",
    "map.user": "Groups you renamed or moved, which zotwise never changes.",
    "map.hubs_placed": "Concept hubs (with enough papers for a main hub) that sit in at least one group. Smaller "
                       "hubs are placed at render time and not counted here.",
    "map.unplaced": "Main hubs no group holds: new hubs whose best group held too little of their shared papers "
                    "(map_place_min_share), listed on Map.md to file by hand.",
    "map.proposal": "A regroup proposal is waiting for Accept or Reject; nothing in the map changes until then.",
    "map.proposal_text": "The waiting regroup proposal as written to data/concept_map_proposal.md: the groups "
                         "that would appear, split, merge or retire and the hubs that would move.",
    "discovery.candidates": "Every candidate paper in discovery.sqlite, triaged or not.",
    "discovery.waiting_for_triage_about": "Candidates scored above the bar, outside the library, with no triage "
                                          "verdict yet; about, since the run also applies its window and limits.",
    "discovery.explore_runs": "Each explore run (`zotwise discovery explore`): its target, papers pulled, above "
                              "the bar, triaged, read, still to triage (above the bar, not yet triaged) and its "
                              "note.",
    "discovery.held_for_explore": "Papers an old look-back pulled in, held out of weekly triage and notes until a "
                                  "later weekly sighting releases them.",
    "discovery.no_identifier": "Candidates outside the library with no DOI, arXiv, PubMed or PMC ID, or ISBN: what "
                               "the no_identifier cut removes (whether or not it is on).",
    "discovery.ticked_added": "Papers ticked in Discovery notes and added to Zotero so far.",
    "discovery.ticked_already": "Papers ticked in Discovery notes that were in Zotero already, so not added.",
    "discovery.reference_papers": "Library papers in the discovery_reference_collections, which discovery ignores; "
                                  "null when none are named or the Zotero snapshot cannot say.",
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
    "schedules.weekly": "The weekly run's launchd agent: installed or not, the day and time config.toml gives "
                        "(when, source config), the time it was installed with (installed_when, read from its "
                        "plist), and the next run from that time (null when not installed). fix names the install "
                        "command when it is not installed or its time differs from the config.",
    "schedules.sunday": "The discovery run's launchd agent, the same fields: when is [discovery_run]'s day and "
                        "time, with source config, or weekly run when both keys are empty and follow the weekly "
                        "run (two days before it, at 06:00).",
    "schedules.collect": "The nightly collect-only run's launchd agent: the same fields, when a daily HH:MM "
                         "(discovery_collect_time); on is discovery_collect_nightly; last is the last night's "
                         "result (last, an ISO time; code; failures, the failed nights in a row; result, the run's "
                         "last line), null before the first night. It fetches, stores and scores, with no model.",
    "notes.weekly": "The newest note in the vault's runs folder.",
    "notes.sunday": "The newest note in the vault's discovery folder.",
}


def for_sections(names: Iterable[str]) -> Dict[str, str]:
    """The entries for the named sections only."""
    wanted = set(names)
    return {k: v for k, v in DESCRIBE.items() if k.split(".", 1)[0] in wanted}
