"""The cold bar (the bar in use until a learned score qualifies): computed once per library vector set, stored per
model version, read back by status, scoring and the cuts report.

The cold model version is `cold-<date>-<hash>`: the hash is of the library vector keys of both kinds, the date
is the day a bar was first computed for that hash, so the version stays put until the library vectors change.

Every new bar stores the two centering means with it; with `centered` on, the bar is a second row computed on
centered vectors, its version the cold one plus `-c<hash of the means>`. The means are computed once per
library vector set, with the cuts on at that moment, and stay with the bar.

A learned bar is a row of kind `learned` whose version is the fit's id. It carries
the centering means of the cold bar its features were computed under and that bar's version (`base_version`),
so `Bar.centered` and `Bar.means` answer for it as for its base. Every reader that means the cold bar reads kind
`cold` only; `active_model` gives the bar in use.
"""

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import AbstractSet, Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from ..config import Config
from ..related import cache
from .cuts import CENTERED
from .features import candidate_text
from .store import NOT_SLIMMED
from .score import BAR_PERCENTILE, cold_version, keys_hash, leave_one_out, mean_of, means_hash, percentile
from .vectors import LibraryVectors, cached_vectors, separator_for

COLD = "cold"
LEARNED = "learned"
# SQL: a `scores` row (aliased `s`) under a cold version, that is any version with no learned bar row.
NOT_LEARNED = "s.model_version NOT IN (SELECT b.model_version FROM bars b WHERE b.kind = 'learned')"
CENTERED_SUFFIX = re.compile(r"-c[0-9a-f]{8}$")   # a centered bar's version ends with the means' hash
MEAN_CANDIDATES = 20_000    # the most recently seen candidates of each kind a centering mean takes in


@dataclass(frozen=True)
class Bar:
    model_version: str
    title_abstract: Optional[float]
    title_only: Optional[float]
    n_title_abstract: int
    n_title_only: int
    computed_at: str
    # The centering means stored with the bar (None on a bar from an older store) and the candidate
    # vectors each took in besides the library's.
    mean_title_abstract: Optional[np.ndarray] = field(default=None, compare=False)
    mean_title_only: Optional[np.ndarray] = field(default=None, compare=False)
    mean_cands_title_abstract: int = 0
    mean_cands_title_only: int = 0
    kind: str = COLD
    # A learned bar: the cold version whose means it carries (its centering follows that version's).
    base_version: Optional[str] = None

    @property
    def learned(self) -> bool:
        return self.kind == LEARNED

    def for_kind(self, title_only: bool) -> Optional[float]:
        return self.title_only if title_only else self.title_abstract

    @property
    def centered(self) -> bool:
        return bool(CENTERED_SUFFIX.search(self.base_version or self.model_version))

    @property
    def means(self) -> Optional[Tuple[Optional[np.ndarray], Optional[np.ndarray]]]:
        """(title and abstract mean, title only mean) for a centered bar; None for a raw one."""
        return (self.mean_title_abstract, self.mean_title_only) if self.centered else None


def current_bar(conn: Optional[sqlite3.Connection], centered: bool = False) -> Optional[Bar]:
    """The newest stored cold bar, raw or centered (status reads it without touching vectors); None before
    any. A learned bar is never returned (`active_model` gives the bar in use)."""
    if conn is None:
        return None
    try:
        rows = conn.execute("SELECT * FROM bars WHERE kind = ? ORDER BY computed_at DESC", (COLD,)).fetchall()
    except sqlite3.OperationalError:
        return None
    for row in rows:
        if bool(CENTERED_SUFFIX.search(row["model_version"])) == centered:
            return _bar(row)
    return None


def _blob(value: Optional[np.ndarray]) -> Optional[bytes]:
    return None if value is None else np.asarray(value, dtype="<f8").tobytes()


def _array(value: Optional[bytes]) -> Optional[np.ndarray]:
    return None if value is None else np.frombuffer(value, dtype="<f8").copy()


def _bar(row: sqlite3.Row) -> Bar:
    keys = row.keys()
    extra: Dict[str, Any] = {}
    if "mean_title_abstract" in keys:   # an older store, opened read-only, has none
        extra = dict(mean_title_abstract=_array(row["mean_title_abstract"]),
                     mean_title_only=_array(row["mean_title_only"]),
                     mean_cands_title_abstract=int(row["mean_cands_title_abstract"] or 0),
                     mean_cands_title_only=int(row["mean_cands_title_only"] or 0))
    if "base_version" in keys:
        extra.update(kind=row["kind"] or COLD, base_version=row["base_version"])
    return Bar(row["model_version"], row["bar_title_abstract"], row["bar_title_only"], int(row["n_title_abstract"]),
               int(row["n_title_only"]), row["computed_at"], **extra)


# The vectors of stored candidates a centering mean takes in: (title and abstract rows, title only rows).
CandidateVectors = Callable[[], Tuple[np.ndarray, np.ndarray]]


def candidate_vectors(cfg: Config, conn: sqlite3.Connection, skip: AbstractSet[int],
                      limit: int = MEAN_CANDIDATES) -> Tuple[np.ndarray, np.ndarray]:
    """The cached vectors of stored candidates not in the library and not in `skip`, most recently seen
    first, at most `limit` of each kind. Embeds nothing: a candidate not embedded yet is left out."""
    separator = separator_for(cfg.embedding_model)
    # Never a seen record: its text is a title alone, and the mean is of the papers the run still judges.
    rows = conn.execute("SELECT cand_id, title, abstract, title_only FROM candidates c WHERE in_library = 0 "
                        f"AND {NOT_SLIMMED} ORDER BY last_seen DESC, cand_id DESC").fetchall()
    texts = [(bool(r["title_only"]), candidate_text(r, separator)) for r in rows if int(r["cand_id"]) not in skip]
    vectors = cached_vectors(cfg, [t for _, t in texts if t])
    kinds: Dict[bool, List[np.ndarray]] = {False: [], True: []}
    for title_only, text in texts:
        vec = vectors.get(cache.profile_sha(text)) if text else None
        if vec is not None and len(kinds[title_only]) < limit:
            kinds[title_only].append(vec)
    return tuple(np.vstack(kinds[k]) if kinds[k] else np.zeros((0, 0)) for k in (False, True))  # type: ignore


def compute_bar(lib: LibraryVectors, version: str, now: datetime, cands: Tuple[np.ndarray, np.ndarray],
                centered: bool) -> Bar:
    """A cold bar over the library vectors, with the means of library plus candidate vectors of each kind.
    `centered`: the leave-one-out similarities are of centered vectors and the version gains the means' hash."""
    mean_ta, mean_t = mean_of(lib.title_abstract, cands[0]), mean_of(lib.title_only, cands[1])
    if centered:
        version = f"{version}-c{means_hash(mean_ta, mean_t)}"
    return Bar(version,
               percentile(leave_one_out(lib.title_abstract, mean=mean_ta if centered else None), BAR_PERCENTILE),
               percentile(leave_one_out(lib.title_only, mean=mean_t if centered else None), BAR_PERCENTILE),
               len(lib.title_abstract_keys), len(lib.title_only_keys), now.isoformat(), mean_ta, mean_t,
               int(cands[0].shape[0]) if cands[0].size else 0, int(cands[1].shape[0]) if cands[1].size else 0)


def stored_bar(conn: sqlite3.Connection, digest: str, centered: bool) -> Optional[Bar]:
    """The stored cold bar for this library key hash: the raw one (`cold-<date>-<hash>`) or the centered one
    (`cold-<date>-<hash>-c<means>`)."""
    pattern = f"cold-%-{digest}-c%" if centered else f"cold-%-{digest}"
    row = conn.execute("SELECT * FROM bars WHERE kind = ? AND model_version LIKE ? ORDER BY computed_at DESC LIMIT 1",
                       (COLD, pattern)).fetchone()
    return None if row is None else _bar(row)


def ensure_bar(conn: sqlite3.Connection, lib: LibraryVectors, now: datetime, centered: bool = False,
               cands: Optional[CandidateVectors] = None) -> Tuple[Bar, bool]:
    """(the bar for these library vectors, whether it was computed now). Reused when a stored cold bar of
    the same kind (raw or centered) has the same key hash. `cands` gives the candidate vectors the means
    take in; called only when a bar is computed."""
    digest = keys_hash(lib.title_abstract_shas, lib.title_only_shas)
    raw = stored_bar(conn, digest, False)
    computed = False
    if raw is None:
        got = cands() if cands is not None else (np.zeros((0, 0)), np.zeros((0, 0)))
        raw = compute_bar(lib, cold_version(now.date(), digest), now, got, False)
        _insert(conn, raw)
        computed = True
    if not centered:
        return raw, computed
    found = stored_bar(conn, digest, True)
    if found is not None:
        return found, computed
    got = cands() if cands is not None else (np.zeros((0, 0)), np.zeros((0, 0)))
    # Same date as the raw bar: the date says when this library vector set was first scored.
    bar = compute_bar(lib, raw.model_version, now, got, True)
    _insert(conn, bar)
    return bar, True


def _insert(conn: sqlite3.Connection, bar: Bar) -> None:
    conn.execute("INSERT OR REPLACE INTO bars (model_version, kind, bar_title_abstract, bar_title_only, "
                 "n_title_abstract, n_title_only, computed_at, mean_title_abstract, mean_title_only, "
                 "mean_cands_title_abstract, mean_cands_title_only) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (bar.model_version, COLD, bar.title_abstract, bar.title_only, bar.n_title_abstract,
                  bar.n_title_only, bar.computed_at, _blob(bar.mean_title_abstract), _blob(bar.mean_title_only),
                  bar.mean_cands_title_abstract, bar.mean_cands_title_only))
    conn.commit()


def insert_learned(conn: sqlite3.Connection, fit_id: str, threshold: float, base: Bar, now: datetime) -> Bar:
    """Stores the learned bar of a fit: one threshold for both kinds, the base's means and counts."""
    bar = Bar(fit_id, threshold, threshold, base.n_title_abstract, base.n_title_only, now.isoformat(),
              base.mean_title_abstract, base.mean_title_only, base.mean_cands_title_abstract,
              base.mean_cands_title_only, LEARNED, base.model_version)
    conn.execute("INSERT OR REPLACE INTO bars (model_version, kind, bar_title_abstract, bar_title_only, "
                 "n_title_abstract, n_title_only, computed_at, mean_title_abstract, mean_title_only, "
                 "mean_cands_title_abstract, mean_cands_title_only, base_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                 (bar.model_version, LEARNED, threshold, threshold, bar.n_title_abstract, bar.n_title_only,
                  bar.computed_at, _blob(bar.mean_title_abstract), _blob(bar.mean_title_only),
                  bar.mean_cands_title_abstract, bar.mean_cands_title_only, bar.base_version))
    conn.commit()
    return bar


def learned_in_use(conn: Optional[sqlite3.Connection], cfg: Config) -> Optional[Bar]:
    """The learned bar in use: the fit with the newest `active_from` whose model is the configured one, or None
    (none in use, `discovery_learned = "off"`, or a store from before the fits table)."""
    if conn is None or cfg.discovery_learned == "off":
        return None
    try:
        row = conn.execute("SELECT b.* FROM fits f JOIN bars b ON b.model_version = f.fit_id WHERE "
                           "f.active_from IS NOT NULL AND f.model_kind = ? AND b.kind = ? "
                           "ORDER BY f.active_from DESC, f.fitted_at DESC LIMIT 1",
                           (cfg.discovery_learned_model, LEARNED)).fetchone()
    except sqlite3.OperationalError:
        return None
    return None if row is None else _bar(row)


def active_model(conn: Optional[sqlite3.Connection], cfg: Config) -> Optional[Bar]:
    """The bar in use: the learned one when one is in use, else the newest cold bar of the kind the cuts say
    (centered when the `centered` cut is on); None before any bar."""
    return learned_in_use(conn, cfg) or current_bar(conn, CENTERED in cfg.discovery_cuts)


def bar_by_version(conn: Optional[sqlite3.Connection], version: str) -> Optional[Bar]:
    """The stored bar of this version, cold or learned; None when there is none."""
    if conn is None:
        return None
    row = conn.execute("SELECT * FROM bars WHERE model_version = ?", (version,)).fetchone()
    return None if row is None else _bar(row)
