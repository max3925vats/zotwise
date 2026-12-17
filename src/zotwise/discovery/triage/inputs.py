"""What a triage batch reads: `hubs.tsv`, `candidates.jsonl`, and which candidates
are due.

Hubs (the library has about 875 hubs, too many to send whole): a hub is a concept with a
current library summary. Each candidate gets `hub_options`: the hubs of the 20 library papers
nearest to it (examples.py), most shared first, at most 15. A batch's `hubs.tsv` is the union of its
candidates' options, one line each: the concept's name, a tab, the summary's `in_library` text with its
citations taken out; most library papers first. No header line: the skill reads every line as a hub. A hub's
papers are the concept's papers in the last render (concepts.yaml through summaries.library), or, when that
cannot be read, the papers its summary was written from.

Due: candidates above the current bar (not in the library, not removed by a cut that is on), with no triage row
under any prompt hash, not failed twice under the current one, and not in a Message Batch still being collected. A
verdict stands once given: a new skill version changes the prompt hash, and counting only the current hash would make
every paper ever triaged due again.
Highest score first. Weekly Scholar Alert items skip the bar: a candidate below it
with a `scholar_alert` sighting from a run of kind `run` (or a collect-only run, or a dry run from before the
cutover; never a backlog run)
is due too, under the same cuts and library rule. Only weekly candidates are ever due: one with no sighting from a
run other than a backlog or backfill run (store.WEEKLY_SIGHTING) is left to `discovery backlog triage`. A dry run
started after the store's cutover never makes a paper due (store.DUE_SIGHTING); one from before it still does, and
a collect-only run's sighting always does. A
paper held for explore (lookback.py) is never due.

An alert snippet is no abstract: such a candidate goes as title only, the snippet labelled as partial.

The prompt hash covers what the model is told apart from the per-candidate data: the skill's content (its hash,
so its version), the runner's framing (RUNNER_VERSION, the Batch API system preamble) and the output schema. The
hub list is left out on purpose: it changes whenever a summary is refreshed, and putting it in would make every
candidate ever triaged due again.
"""

import hashlib
import json
import random
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import AbstractSet, Any, Dict, List, Optional, Sequence, Tuple

from ...config import Config
from ...summaries.library import LibraryError, load_library
from ...summaries.store import SUMMARY, read_current
from ..store import ALERT_SNIPPET, DUE_RUN, DUE_SIGHTING, NOT_HELD, NOT_SLIMMED, WEEKLY_SIGHTING

RUNNER_VERSION = "triage-runner-3"
CANDIDATES_FILE, HUBS_FILE, OUTPUT_FILE = "candidates.jsonl", "hubs.tsv", "verdicts.jsonl"
CHARS_PER_TOKEN = 4
CITATION = re.compile(r"\s*\[@[^\]]*\]")
VERDICTS = ("close", "adjacent", "not")
# From paper-triage 0.3.0 on, two verdicts: would he read it or not.
READ_VERDICTS = ("read", "not")
INTERESTS_FILE = "interests.md"


def _version(text: str) -> Tuple[int, ...]:
    try:
        return tuple(int(x) for x in text.split("."))
    except ValueError:
        return (0,)


def two_verdicts(skill_version: str) -> bool:
    """The skill gives read or not (0.3.0 and later) rather than close, adjacent or not."""
    return _version(skill_version) >= (0, 3, 0)


def verdicts_for(skill_version: str) -> Tuple[str, ...]:
    return READ_VERDICTS if two_verdicts(skill_version) else VERDICTS


def output_schema(verdicts: Sequence[str] = VERDICTS) -> Dict[str, Any]:
    """One output object, as the skill defines it; the Batch API route fixes the reply to it."""
    return {
        "type": "object",
        "properties": {
            "cand_id": {"type": "integer"},
            "verdict": {"type": "string", "enum": list(verdicts)},
            "reason": {"type": "string"},
            "hubs": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["cand_id", "verdict", "reason", "hubs"],
        "additionalProperties": False,
    }


OUTPUT_SCHEMA: Dict[str, Any] = output_schema()
# The Batch API route has no files and no tools: this opens each request's user message.
API_PREAMBLE = ("You are running the paper-triage skill in the system prompt through the API, one candidate per "
                "request. There are no files and no tools: this message gives one line of candidates.jsonl, then "
                "the lines of hubs.tsv for that candidate's hub_options. Apply the skill's rules to that one "
                "candidate and reply with its one output object only.")


def prompt_hash(skill_hash: str, skill_version: str = "") -> str:
    """`skill_version` picks the output schema (its verdicts); left out, the three-verdict one."""
    schema = output_schema(verdicts_for(skill_version)) if skill_version else OUTPUT_SCHEMA
    parts = [RUNNER_VERSION, skill_hash, API_PREAMBLE, json.dumps(schema, sort_keys=True)]
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]


def _one_line(text: str) -> str:
    return " ".join(CITATION.sub("", text or "").split())


@dataclass(frozen=True)
class Hub:
    name: str
    text: str                      # the summary's in_library sentence(s), citations taken out
    papers: Tuple[str, ...]        # library item keys that carry it


def _render_papers(cfg: Config) -> Optional[Dict[str, Tuple[str, ...]]]:
    """Concept key -> its papers in the last render; None when the render cannot be read."""
    try:
        lib = load_library(cfg)
    except LibraryError:
        return None
    return {k: tuple(c.papers) for k, c in lib.concepts.items()}


def load_hubs(cfg: Config) -> List[Hub]:
    """Every concept with a current summary, most papers first. Reads the summaries store read-only."""
    current = read_current(cfg.summaries_path)
    members = _render_papers(cfg) if current.rows else None
    hubs = []
    for key, parts in current.rows.items():
        s = parts.get(SUMMARY)
        if s is None or not s.canonical.strip():
            continue
        papers = members.get(key, tuple(s.papers)) if members is not None else tuple(s.papers)
        hubs.append(Hub(" ".join(s.canonical.split()), _one_line(s.in_library), papers))
    return sorted(hubs, key=lambda h: (-len(h.papers), h.name.lower()))


def paper_hubs(hubs: Sequence[Hub]) -> Dict[str, List[str]]:
    """Library item key -> the names of the hubs it carries."""
    out: Dict[str, List[str]] = {}
    for h in hubs:
        for key in h.papers:
            out.setdefault(key, []).append(h.name)
    return out


def hubs_tsv(hubs: Sequence[Hub]) -> str:
    return "".join(f"{h.name}\t{h.text}\n" for h in hubs)


def batch_hubs(all_hubs: Sequence[Hub], records: Sequence[Dict[str, Any]]) -> List[Hub]:
    """The union of the records' hub options, in the library's order (most papers first)."""
    wanted = {name for r in records for name in r.get("hub_options", [])}
    return [h for h in all_hubs if h.name in wanted]


def api_message(record: Dict[str, Any], all_hubs: Sequence[Hub]) -> str:
    """The Batch API user message: the fixed preamble, the candidate's line, then the hubs.tsv lines of its options.
    The preamble is here, not in the system prompt, so the cached system prompt is the skill text alone."""
    return (f"{API_PREAMBLE}\n\ncandidates.jsonl line:\n{json.dumps(record, ensure_ascii=False)}\n\nhubs.tsv lines for its "
            f"hub_options:\n{hubs_tsv(batch_hubs(all_hubs, [record]))}")


def token_estimate(text: str) -> int:
    return (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def _name(author: Dict[str, Any]) -> Optional[str]:
    name = " ".join(p for p in (author.get("given"), author.get("family")) if p) or author.get("name")
    return name or None


def record(row: sqlite3.Row, feeds: AbstractSet[str], examples: List[Dict[str, Any]],
           hub_options: Optional[Sequence[str]] = (), mark_no_identifier: bool = False) -> Dict[str, Any]:
    """One `candidates.jsonl` object, with the fields the skill names. `hub_options` None leaves the field out
    (a run judged against an interests file has no hubs); `mark_no_identifier` adds `no_identifier: true`: the
    caller sets it for a candidate with no identifier at all, by the no-identifier cut's test."""
    authors = json.loads(row["authors"] or "[]")
    title_only = bool(row["title_only"])
    abstract = None if title_only else row["abstract"]
    if title_only and row["abstract_source"] == ALERT_SNIPPET and row["abstract"]:
        abstract = f'Title only. Scholar alert snippet (partial): "{row["abstract"]}"'
    return {"cand_id": int(row["cand_id"]), "title": row["title"],
            "abstract": abstract, "title_only": title_only,
            "venue": row["venue"], "year": row["year"],
            "first_author": _name(authors[0]) if authors else None,
            "last_author": _name(authors[-1]) if len(authors) > 1 else None,
            "feeds": sorted(feeds), "cites": int(row["library_cites"] or 0),
            **({"no_identifier": True} if mark_no_identifier else {}),
            **({} if hub_options is None else {"hub_options": list(hub_options)}),
            "examples": examples}


# The id a candidate is sent under is a random 6-digit alias, unique
# within its batch, so a swapped or off-by-one id in a reply names no other candidate and is dropped.
ALIAS_LOW, ALIAS_HIGH = 100_000, 999_999


def aliases(seed: str, cand_ids: Sequence[int]) -> Dict[int, int]:
    """cand_id -> alias, drawn from a generator seeded by the batch's id, so the same batch gets the same aliases
    again (a retry reuses them)."""
    rng = random.Random(hashlib.sha256(seed.encode("utf-8")).hexdigest())
    return dict(zip(cand_ids, rng.sample(range(ALIAS_LOW, ALIAS_HIGH + 1), len(cand_ids))))


def aliased(records: Sequence[Dict[str, Any]], alias_of: Dict[int, int]) -> List[Dict[str, Any]]:
    """Copies of `records` with `cand_id` replaced by its alias; the records themselves are not changed."""
    return [{**r, "cand_id": alias_of[int(r["cand_id"])]} for r in records]


def candidates_jsonl(records: Sequence[Dict[str, Any]]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def write_inputs(folder: Path, records: Sequence[Dict[str, Any]], hubs: Optional[str],
                 interests: Optional[str] = None) -> None:
    """`hubs` None writes no hubs.tsv; `interests` writes interests.md (a run judged against an interests file)."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / CANDIDATES_FILE).write_text(candidates_jsonl(records), encoding="utf-8")
    if hubs is not None:
        (folder / HUBS_FILE).write_text(hubs, encoding="utf-8")
    if interests is not None:
        (folder / INTERESTS_FILE).write_text(interests, encoding="utf-8")


def due_rows(conn: sqlite3.Connection, model_version: str, phash: str, skip: AbstractSet[int]) -> List[sqlite3.Row]:
    """Due candidates, highest score first (module docstring)."""
    rows = conn.execute(
        "SELECT c.*, s.score, s.above_bar FROM candidates c JOIN scores s USING (cand_id) WHERE s.model_version = ? "
        f"AND c.in_library = 0 AND {NOT_SLIMMED} AND (s.above_bar = 1 OR EXISTS (SELECT 1 FROM sightings g JOIN runs r USING (run_id) "
        f"WHERE g.cand_id = c.cand_id AND g.feed = 'scholar_alert' AND {DUE_RUN})) "
        f"AND {WEEKLY_SIGHTING} AND {DUE_SIGHTING} AND {NOT_HELD} "
        "AND NOT EXISTS (SELECT 1 FROM triage t WHERE t.cand_id = c.cand_id) "
        "AND NOT EXISTS (SELECT 1 FROM triage_failures f WHERE f.cand_id = c.cand_id AND f.prompt_hash = ? "
        "AND f.fails >= 2) ORDER BY s.score DESC, c.cand_id", (model_version, phash)).fetchall()
    return [r for r in rows if int(r["cand_id"]) not in skip]
