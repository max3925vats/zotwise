"""`zotwise discovery cuts`: what each cut removes, or would.

For every cut, on or off, from the stored candidates (not in the library): how many it removes (on) or would
remove (off), how many per feed, and the 20 highest scoring of them with score, title, venue and work type.
The score is the candidate's newest stored cold score. For `centered` the removed set is the candidates above the
current raw bar that fall below the centered bar, both computed here (or read, when stored), over the
candidates the other cuts that are on keep; its list shows `a` raw and centered. `notices` adds a line per
reason (notice, paratext, type).

No network, no model load, nothing written: the store and the embedding cache are opened read-only.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Set

import numpy as np

from ..config import DISCOVERY_CUTS, Config
from ..console import verbose_now
from ..related import cache
from .cuts import alerts_feed_on, BY_STORED, CENTERED, LANGUAGE, NO_IDENTIFIER, NOTICES, PRIMARY_TOPIC, Removal, \
    removal_sets
from .notpaper import REASONS
from .bars import NOT_LEARNED, Bar, candidate_vectors, compute_bar, stored_bar
from .features import a_scores, candidate_text
from .score import cold_version, keys_hash
from .store import IDENTIFIERS_FROM, state_value
from .vectors import cached_vectors, library_matrices, separator_for

TOP = 20
TITLE_WIDTH = 90


@dataclass
class CenteredEffect:
    removed: Set[int] = field(default_factory=set)
    a_raw: Dict[int, float] = field(default_factory=dict)
    a_centered: Dict[int, float] = field(default_factory=dict)
    above_raw: int = 0
    raw: Optional[Bar] = None
    centered: Optional[Bar] = None
    note: Optional[str] = None


def centered_effect(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], skip: Set[int],
                    now: datetime) -> CenteredEffect:
    """Candidates (not in the library, not in `skip`, embedded) at or above the raw bar of their kind whose
    centered `a` is below the centered bar. Stored bars for the current library vectors are used when there
    are any; otherwise they are computed here and not stored."""
    out = CenteredEffect()
    if not cfg.embedding_model or not cfg.embedding_revision:
        out.note = "needs embedding_model and embedding_revision in config.toml"
        return out
    lib = library_matrices(cfg, items)
    if not lib.title_abstract_keys and not lib.title_only_keys:
        out.note = "no library vectors cached; run `zotwise discovery vectors`"
        return out
    digest = keys_hash(lib.title_abstract_shas, lib.title_only_shas)
    version = cold_version(now.date(), digest)
    empty = (np.zeros((0, 0)), np.zeros((0, 0)))
    out.raw = stored_bar(conn, digest, False) or compute_bar(lib, version, now, empty, False)
    out.centered = stored_bar(conn, digest, True) or compute_bar(lib, out.raw.model_version, now,
                                                                 candidate_vectors(cfg, conn, skip), True)
    separator = separator_for(cfg.embedding_model)
    rows = [r for r in conn.execute("SELECT cand_id, title, abstract, title_only FROM candidates "
                                    "WHERE in_library = 0 ORDER BY cand_id") if int(r["cand_id"]) not in skip]
    texts = [(int(r["cand_id"]), bool(r["title_only"]), candidate_text(r, separator)) for r in rows]
    vectors = cached_vectors(cfg, [t for _, _, t in texts if t])
    have = [(c, k, vectors[cache.profile_sha(t)]) for c, k, t in texts if t and cache.profile_sha(t) in vectors]
    if not have:
        return out
    vecs = np.vstack([v for _, _, v in have])
    kinds = np.array([k for _, k, _ in have])
    raw, cen = a_scores(vecs, kinds, lib), a_scores(vecs, kinds, lib, out.centered.means)
    for (cand_id, title_only, _), a_r, a_c in zip(have, raw, cen):
        bar_raw, bar_cen = out.raw.for_kind(title_only), out.centered.for_kind(title_only)
        if bar_raw is None or a_r < bar_raw:
            continue
        out.above_raw += 1
        if bar_cen is not None and a_c < bar_cen:
            out.removed.add(cand_id)
            out.a_raw[cand_id], out.a_centered[cand_id] = float(a_r), float(a_c)
    return out


def _latest_scores(conn: sqlite3.Connection) -> Dict[int, float]:
    """Each candidate's newest stored cold score: the cuts judge the cold score, and a learned probability is
    never ranked beside a cosine."""
    out: Dict[int, float] = {}
    for cand_id, score in conn.execute("SELECT cand_id, score FROM scores s WHERE " + NOT_LEARNED +
                                       " ORDER BY scored_at, model_version"):
        out[int(cand_id)] = float(score)
    return out


def _by_feed(conn: sqlite3.Connection, ids: Set[int]) -> str:
    counts: Dict[str, Set[int]] = {}
    for cand_id, feed in conn.execute("SELECT cand_id, feed FROM sightings"):
        if int(cand_id) in ids:
            counts.setdefault(feed, set()).add(int(cand_id))
    return ", ".join(f"{f} {len(counts[f])}" for f in sorted(counts)) or "none"


def _short(text: Optional[str], width: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= width else text[:width - 3] + "..."


def _top(conn: sqlite3.Connection, ids: Set[int], score: Dict[int, float],
         cells: Optional[Dict[int, str]] = None) -> List[str]:
    """The TOP highest scoring of `ids`, each as one line; unscored ones last."""
    ranked = sorted(ids, key=lambda c: (c not in score, -score.get(c, 0.0), c))[:TOP]
    info = {int(r[0]): r for r in conn.execute(
        f"SELECT cand_id, title, venue, work_type FROM candidates WHERE cand_id IN ({', '.join('?' * len(ranked))})",
        ranked)} if ranked else {}
    lines = []
    for c in ranked:
        r = info[c]
        lead = (cells or {}).get(c) or ("     -" if c not in score else f"{score[c]:.4f}")
        lines.append(f"    {lead}  {_short(r[1], TITLE_WIDTH)} | {r[2] or '-'} | {r[3] or '-'}")
    return lines


def _section(conn: sqlite3.Connection, name: str, on: bool, ids: Set[int], score: Dict[int, float],
             head: str, cells: Optional[Dict[int, str]] = None, score_label: str = "score") -> List[str]:
    verb = "removes" if on else "would remove"
    lines = [f"{name}: {'on' if on else 'off'}, {verb} {len(ids)}{head}"]
    if ids:
        lines.append(f"  by feed: {_by_feed(conn, ids)}")
        # The titles it would remove are what to look at before turning a cut on; behind --verbose.
        if verbose_now():
            lines.append(f"  the {min(TOP, len(ids))} highest scoring ({score_label}, title | venue | work type):")
            lines.extend(_top(conn, ids, score, cells))
    return lines


def _before_identifiers(conn: sqlite3.Connection, ids: Set[int]) -> int:
    """How many of `ids` were first seen before the store kept identifiers other than the DOI."""
    since = state_value(conn, IDENTIFIERS_FROM)
    if not ids:
        return 0
    if since is None:
        return len(ids)
    rows = conn.execute("SELECT cand_id FROM candidates WHERE julianday(first_seen) < julianday(?)", (since,))
    return sum(1 for r in rows if int(r[0]) in ids)


def _no_language(conn: sqlite3.Connection) -> int:
    """Candidates not in the library with no language stored, which the language cut keeps. In a store from
    before the column existed (opened read-only) every candidate has none."""
    if "language" not in {r[1] for r in conn.execute("PRAGMA table_info(candidates)")}:
        return int(conn.execute("SELECT COUNT(*) FROM candidates WHERE in_library = 0").fetchone()[0])
    return int(conn.execute("SELECT COUNT(*) FROM candidates WHERE in_library = 0 AND "
                            "(language IS NULL OR language = '')").fetchone()[0])


def _reason_lines(removal: Removal) -> List[str]:
    """One line per reason the notices cut removes for, so what each part of it takes out is seen."""
    counts = {r: 0 for r in REASONS}
    for reason in removal.reasons.values():
        counts[reason] += 1
    return [f"  {reason}: {counts[reason]}" for reason in REASONS]


def _fmt(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.4f}"


def cuts_lines(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], now: datetime) -> List[str]:
    on = set(cfg.discovery_cuts)
    outside = int(conn.execute("SELECT COUNT(*) FROM candidates WHERE in_library = 0").fetchone()[0])
    removal = removal_sets(conn, cfg.data_dir, set(BY_STORED), frozenset(cfg.topic_exclude), alerts_feed_on(cfg))
    score = _latest_scores(conn)
    lines = ["Cuts on: " + (", ".join(n for n in DISCOVERY_CUTS if n in on) or "none"),
             f"Candidates not in the library: {outside}"]
    lines.extend(removal.notes)
    for name in BY_STORED:
        head = ""
        if name == PRIMARY_TOPIC and removal.unknown_primary:
            head = (f"; {len(removal.unknown_primary)} candidates seen only by the topic feed have no primary topic "
                    "stored yet (unknown, not removed)")
        if name == NO_IDENTIFIER:
            older = _before_identifiers(conn, removal.removed.get(name, set()))
            if older:
                head = (f"; {older} of them were first seen before identifiers other than the DOI were kept "
                        "(a later sighting may bring one)")
        if name == LANGUAGE:
            missing = _no_language(conn)
            if missing:
                head = f"; {missing} candidates have no language stored (kept)"
        lines.extend(_section(conn, name, name in on, removal.removed.get(name, set()), score, head))
        if name == NOTICES:
            lines.extend(_reason_lines(removal))
    skip = removal.union(on & set(BY_STORED))
    effect = centered_effect(cfg, conn, items, skip, now)
    if effect.note:
        lines.append(f"{CENTERED}: {'on' if CENTERED in on else 'off'}, not computed: {effect.note}")
        return lines
    assert effect.raw is not None and effect.centered is not None
    head = (f" of the {effect.above_raw} above the raw bar (title and abstract {_fmt(effect.raw.title_abstract)}, "
            f"title only {_fmt(effect.raw.title_only)}) that fall below the centered bar (title and abstract "
            f"{_fmt(effect.centered.title_abstract)}, title only {_fmt(effect.centered.title_only)}); over the "
            f"candidates the cuts that are on keep")
    cells = {c: f"{effect.a_raw[c]:.4f} -> {effect.a_centered[c]:.4f}" for c in effect.removed}
    lines.extend(_section(conn, CENTERED, CENTERED in on, effect.removed, effect.a_raw, head, cells,
                          "a raw -> centered"))
    return lines
