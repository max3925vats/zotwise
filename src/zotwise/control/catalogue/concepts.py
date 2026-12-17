"""Concepts: consolidate and the merges it proposes, summaries and explainers, and the equations fill."""

from typing import List

from ..model import Action, Group, dry, p
from .common import EFFORT, FIVE_HOUR, MODEL, NO_FALLBACK, ROUTE, USD, WEEKLY, limit, session_params

GROUPS = [
    Group("concepts", "Concepts",
          "The concept layer of the hubs: which concept names are the same concept (consolidate and the merges "
          "it proposes), the cited summary and background explainer on each hub, and equations the extraction "
          "left empty. The model steps start sessions on your subscription; reviewing merges does not. With a "
          "step's Batch API fallback switched on in Settings (summaries, equations), what a usage limit leaves goes "
          "to the Batch API, which costs money."),
]

_CONSOLIDATE = Action(
    name="consolidate", group="concepts", kind="destructive", words=("consolidate",), locks="library",
    model_task="consolidate", long=True,
    params=(MODEL, EFFORT, FIVE_HOUR, WEEKLY, NO_FALLBACK),
    line="Pass 2: decide which concept names are the same concept",
    help="Gives the whole concept vocabulary to a model in several sessions, which decide which names are the "
         "same concept or a kind of another. Its confident decisions are applied to the merges file and the hubs "
         "change at the next render; the rest wait in the review list. Usually takes an hour or more.",
    warning="The applied merges change which hubs exist and what they list once the hubs are rendered. Check "
            "that no merges are waiting in the review list first. A whole run can be taken back out with Revert "
            "merges and the run's id, which the run prints.")
_SUMMARIES = Action(
    name="summaries", group="concepts", kind="write", words=("summaries",), locks="library",
    model_task="summaries", long=True, paid="route", fallback_key="summary_fallback",
    params=(limit("max_concepts", "concepts"),
            p("concepts", "text", "Make these concepts' summaries due (only these).", "--concepts", many=True),
            p("explainers", "bool", "With concepts or all: make their explainers due too.", "--explainers"),
            p("all", "bool", "Every qualifying concept's summary.", "--all"),
            *session_params(), ROUTE, USD, NO_FALLBACK,
            p("split_refused", "bool", "Retry a refused batch in halves on the same model.", "--split-refused"),
            p("no_render", "bool", "Skip the re-render at the end of this run.", "--no-render")),
    line="Concept summaries and explainers for the hubs",
    help="Writes a cited summary of what your papers say about each due concept, and a labelled background "
         "explainer, in model sessions, then re-renders the hubs. A concept is due when its papers changed. A "
         "batch of 40 concepts takes about an hour; older summaries are kept in the store.")
_EQUATIONS = Action(
    name="equations.fill", group="concepts", kind="write", words=("equations", "fill"), locks="library",
    model_task="equations", long=True, paid="route", fallback_key="equations_fallback",
    params=(limit("max_equations", "equations"),
            p("keys", "key", "Only these papers.", "--keys", many=True),
            p("redo", "bool", "With keys: transcribe their stored answers again.", "--redo"),
            *session_params(), ROUTE, USD, NO_FALLBACK,
            p("no_render", "bool", "Skip the re-render at the end of this run.", "--no-render")),
    line="Transcribe the empty equations from page images",
    help="Equations an extraction left empty are transcribed into LaTeX from an image of their PDF page, in "
         "model sessions, and the notes are re-rendered. Takes a minute or two per paper. The extraction "
         "records are never changed; the answers live in their own store.")

_MAP_BUILD = Action(
    name="map.build", group="concepts", kind="destructive", words=("map", "build"), locks="library",
    model_task="map", long=True,
    params=(p("no_name", "bool", "Save the groups without naming them (no model).", "--no-name"),
            MODEL, EFFORT, FIVE_HOUR, WEEKLY, NO_FALLBACK),
    line="Build the concept map from scratch",
    help="Groups the concept hubs by the papers they share, keeps every group you renamed, moved, pinned or "
         "excluded, names the new groups in one model session (the map-concepts skill) and writes the map notes. "
         "Takes a few minutes.",
    warning="Machine groups are regrouped at once, without a proposal: groups that no longer hold together are "
            "retired and new ones appear, and a retired group's map note is deleted, or moved to _orphaned when "
            "you edited it. Your own groups, pins and exclusions are kept. Propose regroup shows the changes "
            "first.")
_MAP_PLACE = Action(
    name="map.place", group="concepts", kind="write", words=("map", "place"), locks="library",
    line="Place new hubs in the concept map",
    help="Puts every new hub into the group it shares most papers with, without a model, leaves the uncertain "
         "ones unplaced (listed on Map.md) and re-renders the map notes. Every render does this too. Takes "
         "seconds.")

_MAP_NAME = Action(
    name="map.name", group="concepts", kind="write", words=("map", "name"), locks="library",
    model_task="map", long=True,
    params=(p("machine", "bool", "Name every machine group again (after a new skill version).",
              "--machine"),
            p("try_n", "int", "Name only the first N groups into a check file; the map is not changed.",
              "--try", minimum=1),
            MODEL, EFFORT, FIVE_HOUR, WEEKLY, NO_FALLBACK),
    line="Name the concept map's groups",
    help="Names the groups that have no name yet (or, with machine, every group you have not decided) in "
         "one model session of the map-concepts skill, and re-renders the map notes. Groups you renamed or "
         "moved are never sent.")

CONCEPTS: List[Action] = [
    _MAP_BUILD,
    dry(_MAP_BUILD, keep=("no_name",),
        note="This is the dry run: it groups the hubs and prints the counts, writes nothing and starts no model."),
    _MAP_NAME,
    dry(_MAP_NAME, keep=("machine", "try_n", "model", "effort"),
        note="This is the dry run: it lists the groups a naming run would send, writes nothing and starts no "
             "model."),
    _MAP_PLACE,
    dry(_MAP_PLACE),
    Action(name="map.regroup", group="concepts", kind="write", words=("map", "regroup"), locks="library",
           line="Propose a regroup of the concept map",
           help="Groups the hubs again from scratch and writes a proposal (data/concept_map_proposal.md) listing "
                "the groups that would appear, split, merge or retire and the hubs that would move. Nothing in "
                "the map changes until the proposal is accepted. Takes seconds."),
    Action(name="map.regroup.accept", group="concepts", kind="destructive", words=("map", "regroup"),
           fixed=("--accept",), cli=("map", "regroup"), locks="library",
           line="Accept the regroup proposal",
           help="Folds the waiting proposal into the map as it stands now (edits you made since still win) and "
                "re-renders the map notes. New groups have no name until Name the concept map's groups runs.",
           warning="Machine groups change as the proposal lists: some retire, some appear, hubs move between "
                   "groups, and their map notes are renamed, moved to _orphaned or deleted. Your own groups, pins "
                   "and exclusions are kept. Read the proposal first; there is no undo but another regroup."),
    Action(name="map.regroup.reject", group="concepts", kind="write", words=("map", "regroup"),
           fixed=("--reject",), cli=("map", "regroup"), locks="library",
           line="Reject the regroup proposal",
           help="Drops the waiting proposal; the map is unchanged. Takes seconds."),
    Action(name="map.status", group="concepts", kind="read", words=("map", "status"),
           line="The concept map's counts",
           help="Areas, groups (named, and decided by you), hubs placed and unplaced, and whether a regroup "
                "proposal waits. Reads only."),
    _CONSOLIDATE,
    dry(_CONSOLIDATE, keep=("model", "effort"),
        note="This is the dry run: it builds the inputs and prints their size, and writes nothing."),
    Action(name="merges.review", group="concepts", kind="read", words=("merges", "review"),
           line="The pending merges",
           help="Lists the merges consolidate proposed but did not apply, each with an id, the names and the "
                "model's reason. Reads only."),
    Action(name="merges.accept", group="concepts", kind="destructive", words=("merges", "accept"), locks="library",
           params=(p("ids", "merge_id", "The pending entries' ids, from the review list.", required=True,
                     many=True),),
           line="Accept pending merges by id",
           help="Moves the chosen pending merges into the merges file, so the hubs merge those names at the next "
                "render. Takes seconds.",
           warning="The named concepts become one hub (or one a kind of the other) at the next render, and links "
                   "to the old hub names change. Read the entries in the review list first. To undo, revert the "
                   "run they came from."),
    Action(name="merges.reject", group="concepts", kind="destructive", words=("merges", "reject"), locks="library",
           params=(p("ids", "merge_id", "The pending entries' ids, from the review list.", required=True,
                     many=True),),
           line="Reject pending merges by id",
           help="Records that the chosen pending merges are wrong, so they leave the review list and are not "
                "proposed again. Takes seconds.",
           warning="A rejected merge is not proposed again by later consolidate runs. Check the ids against the "
                   "review list first. Reverting the run the entries came from takes the rejection out again."),
    Action(name="merges.revert", group="concepts", kind="destructive", words=("merges", "revert"),
           locks="library",
           params=(p("run_id", "run_id", "The consolidate run's id, such as 20261201T120000Z.", required=True),),
           line="Take one consolidate run's merges back out",
           help="Removes every merge one consolidate run applied, and its pending entries, so the hubs go back to "
                "how they were before it at the next render. Takes seconds.",
           warning="Every merge that run applied is removed, including any you accepted from it. Hubs split "
                   "again at the next render. The run's proposals stay in its log, so its entries can be "
                   "reviewed again, but a revert has no undo of its own."),
    _SUMMARIES,
    dry(_SUMMARIES, keep=("limit", "concepts", "explainers", "all", "route")),
    Action(name="summaries.status", group="concepts", kind="read", words=("summaries", "status"),
           line="Concepts qualifying, stored and due",
           help="Counts the concepts that qualify for a summary, how many are stored and how many are due and "
                "why. Reads only."),
    _EQUATIONS,
    dry(_EQUATIONS, keep=("limit", "keys", "route")),
    Action(name="equations.status", group="concepts", kind="read", words=("equations", "status"),
           line="Equations filled and due",
           help="Counts the empty equations, how many have a transcription and how many are due. Reads only."),
]
