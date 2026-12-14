"""What every triage batch of a run shares: the bar, the candidates a cut removes, the
hubs, the skill and its prompt hash, and the few-shot pools. Built once per run, then records per batch, each
with its examples and hub options; a batch's hubs.tsv is the union of its records' options.
"""

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import AbstractSet, Any, Dict, List, Optional, Sequence, Set

from ...config import Config
from ...experiment.plan import skill_hash
from ..bars import Bar, active_model, bar_by_version, current_bar
from ..cuts import alerts_feed_on, CENTERED, excluded, lacking_identifier
from ..features import sighting_feeds
from .examples import Examples, Extra, load_examples
from .inputs import Hub, batch_hubs, hubs_tsv, load_hubs, paper_hubs, prompt_hash, record, two_verdicts
from .store import ensure_tables, in_pending
from .subscription import skill_missing, skill_version


class TriageError(Exception):
    """Triage cannot start: no bar yet, no hub summaries, the skill not pinned."""


@dataclass(frozen=True)
class Interests:
    """An interests file a trial arm judges against in place of the hubs: its name, text and content hash."""

    name: str
    text: str
    sha256: str
    path: Path

    def changed(self) -> bool:
        """The file on disk no longer has the content this run started with (or is gone)."""
        try:
            now = self.path.read_bytes()
        except OSError:
            return True
        return hashlib.sha256(now).hexdigest() != self.sha256


@dataclass
class Context:
    cfg: Config
    conn: sqlite3.Connection
    bar: Bar
    skip: Set[int]
    hubs: List[Hub]
    skill_dir: Path
    skill_text: str
    skill_version: str
    phash: str
    examples: Examples
    interests: Optional[Interests] = None       # set: no hubs.tsv and no hub options are sent

    def records(self, rows: Sequence[sqlite3.Row]) -> List[Dict[str, Any]]:
        ids = [int(r["cand_id"]) for r in rows]
        feeds = sighting_feeds(self.conn, ids)
        got = self.examples.for_rows(rows)
        # A skill that gives read or not also reads the no-identifier flag; older ones are sent what they knew.
        # The flag uses the no-identifier cut's own test, so a paper with an arXiv, PubMed or PMC ID, an ISBN
        # or an identifying alert link is never judged as having none.
        bare = lacking_identifier(self.conn, ids, library=True) if two_verdicts(self.skill_version) else set()
        out = []
        for r in rows:
            examples, options = got[int(r["cand_id"])]
            out.append(record(r, feeds.get(int(r["cand_id"]), set()), examples,
                              None if self.interests is not None else options, int(r["cand_id"]) in bare))
        return out

    def hubs_text(self, records: Sequence[Dict[str, Any]]) -> Optional[str]:
        """The batch's hubs.tsv: the union of its records' hub options; None when judged against interests."""
        if self.interests is not None:
            return None
        return hubs_tsv(batch_hubs(self.hubs, records))

    @property
    def interests_text(self) -> Optional[str]:
        return None if self.interests is None else self.interests.text

    def options_for(self, cand_ids: Sequence[int]) -> Dict[int, AbstractSet[str]]:
        """Hub options of stored candidates, worked out again (to check a resumed batch's replies)."""
        if not cand_ids:
            return {}
        rows = self.conn.execute(f"SELECT * FROM candidates WHERE cand_id IN ({', '.join('?' * len(cand_ids))})",
                                 list(cand_ids)).fetchall()
        got = self.examples.for_rows(rows)
        return {int(r["cand_id"]): frozenset(got[int(r["cand_id"])][1]) for r in rows}

    @staticmethod
    def options(records: Sequence[Dict[str, Any]]) -> Dict[int, AbstractSet[str]]:
        """cand_id -> the hub names that candidate may give."""
        return {int(r["cand_id"]): frozenset(r.get("hub_options", ())) for r in records}


def load_context(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], skill_dir: Path,
                 purpose: str = "triage", learned: bool = False, version: Optional[str] = None,
                 extra: Optional[Extra] = None, interests: Optional[Interests] = None) -> Context:
    """Raises TriageError when triage cannot start. `learned`: the weekly triage, which follows the score in use
    (a learned one when one is); backlog, backfill and the trial keep the cold bar."""
    missing = skill_missing(skill_dir)
    if missing:
        raise TriageError(missing)
    ensure_tables(conn)
    # `version`: the version the weekly run's scoring followed (its counts), so triage orders by the same scores.
    bar = bar_by_version(conn, version) if version else None
    if bar is None:
        bar = active_model(conn, cfg) if learned else current_bar(conn, CENTERED in cfg.discovery_cuts)
    if bar is None:
        raise TriageError("no bar yet: run `zotwise discovery score` first")
    hubs = load_hubs(cfg)
    if not hubs:
        raise TriageError(f"no hub summaries in {cfg.summaries_path}: triage names hubs from them")
    removal = excluded(conn, cfg.data_dir, set(cfg.discovery_cuts), frozenset(cfg.topic_exclude), alerts_feed_on(cfg))
    skip = set(removal.union(cfg.discovery_cuts)) | in_pending(conn, purpose)
    shash, version_ = skill_hash(skill_dir), skill_version(skill_dir)
    return Context(cfg, conn, bar, skip, hubs, skill_dir, (skill_dir / "SKILL.md").read_text(encoding="utf-8"),
                   version_, prompt_hash(shash, version_),
                   load_examples(cfg, conn, items, bar, paper_hubs(hubs), extra), interests)
