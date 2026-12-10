"""What a model session may not change.

The runner records these paths before and after every session (extraction, experiment, consolidate, summaries)
and fails the session's item when any of them changed. The rest of data/ (logs, the reference and embedding
caches, experiments, temp folders) is left out: other zotwise processes, such as the `ask` server, write
there legitimately while a session runs, and the session's own tool list already confines its writes.
"""

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Sequence, Tuple

from ..lock import LIBRARY, held_during
from .own_writes import data_versions, forget_writes, own, writing, wrote

__all__ = ["CHANGED", "DATA_FILES", "DATA_FOLDERS", "Verdict", "Watch", "another_wrote", "changes", "data_paths",
           "forget_writes", "own_writes", "protected_paths", "protected_state", "shown", "writing", "wrote"]

if TYPE_CHECKING:
    from ..config import Config

# Under data_dir. Folders are watched with everything inside them; the rest are single files.
DATA_FOLDERS = ("out", "index", "zotero")
DATA_FILES = ("state.sqlite", "corpus.sqlite", "summaries.sqlite", "equation_fills.sqlite", "concepts_merges.yaml",
              "merges_review.yaml", "merges_rejected.yaml", "merges_reverted.yaml", "run_log.jsonl", "pdf_manifest.json")

State = Dict[str, Tuple[int, int, int]]


def data_paths(data_dir: Path) -> Tuple[Path, ...]:
    """The protected paths under data/."""
    return tuple(data_dir / n for n in DATA_FOLDERS) + tuple(data_dir / n for n in DATA_FILES)


def protected_paths(cfg: "Config") -> Tuple[Path, ...]:
    """The whole protected list: data/'s, then the vault folders zotwise writes."""
    layout = cfg.layout
    vault = [cfg.vault_root / d for d in (layout.paper_dir, layout.hub_dir, layout.sparse_dir, cfg.answers_dir)]
    return data_paths(cfg.data_dir) + tuple(vault)


def _stat(path: Path) -> Tuple[int, int, int]:
    st = path.stat()
    return st.st_size, st.st_mtime_ns, st.st_ino


def protected_state(paths: Sequence[Path]) -> State:
    """Every file under the given paths with size, modification time and inode, keyed by the path from the
    protected folder's own name (`out/0.5.2/K.json`, `Concepts/x.md`, `state.sqlite`), short enough to report.

    Hidden files and folders (names starting with ".") are left out at every depth: macOS Finder writes
    .DS_Store when a folder is browsed, and one stopped a run.
    A path that does not exist yet is simply absent, so creating it shows as a change."""
    state: State = {}
    for top in paths:
        if top.name.startswith("."):
            continue
        if top.is_file():
            try:
                state[top.name] = _stat(top)
            except FileNotFoundError:
                pass
            continue
        for root, dirs, files in os.walk(top):
            # Pruning in place stops os.walk descending into hidden folders.
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in files:
                if name.startswith("."):
                    continue
                path = Path(root) / name
                try:
                    state[f"{top.name}/{path.relative_to(top).as_posix()}"] = _stat(path)
                except FileNotFoundError:
                    continue
    return state


def changes(before: State, after: State) -> List[str]:
    """The paths added, removed or rewritten between two states, sorted."""
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


def shown(changed: Sequence[str]) -> str:
    """The first five changed paths, for a failure reason."""
    return ", ".join(changed[:5]) + (" ..." if len(changed) > 5 else "")


# The start of every failure reason this check writes; the summaries run stops on it.
CHANGED = "a protected path changed during the session"


# ---- parallel writers ---------------------------------------------------------------------------------------------
#
# With several sessions at once, the run's own parent process writes protected paths while other sessions are running.
# A session's change is no change when it is the run's own, told apart without timing (`own_writes`): a store the run
# holds open by data_version on its own connection (its stat is not compared at all), any other file by its content
# hash against the bytes the run wrote. A change while another live process held the library lock (read from the lock
# history) is a warning naming that holder: a triage session under the discovery lock is not failed because ingest
# wrote out/ meanwhile. A change while the library lock was free, or held only by this process, is a failure.
#
# The stat walk still finds what changed for every path. No path is excused by its stat any longer: a change the run
# did not record by content or data_version, such as one to corpus.sqlite, zotero/ or the vault folders (which the
# run never writes while sessions run), always counts.


def _key_paths(state_keys: Sequence[str], tops: Sequence[Path]) -> Dict[str, Path]:
    """Each key back to its absolute path (the inverse of protected_state's naming)."""
    by_name = {t.name: t for t in tops}
    out: Dict[str, Path] = {}
    for key in state_keys:
        head, _, rest = key.partition("/")
        top = by_name.get(head)
        if top is not None:
            out[key] = top / rest if rest else top
    return out


def own_writes(changed: Sequence[str], tops: Sequence[Path]) -> List[str]:
    """The changed keys whose file's content now equals the run's own last recorded write."""
    return own(_key_paths(changed, tops))


def _store_keys(tops: Sequence[Path]) -> Dict[str, Path]:
    """The single-file tops (the SQLite stores among them), by key."""
    return {t.name: t for t in tops if t.name in DATA_FILES}


@dataclass
class Verdict:
    """What a session window saw: the changes that fail it, and a warning for those excused by another holder."""

    changed: List[str] = field(default_factory=list)
    warning: Optional[str] = None


def another_wrote(name: str) -> str:
    """The changed entry for a store another connection committed to."""
    return f"another process wrote {name}"


@dataclass
class Watch:
    """One session's window over the protected paths. `data_dir` is where the lock history is (None: no history).
    `versions` is data_version, at the start, of each store the run held open then."""

    paths: Tuple[Path, ...]
    data_dir: Optional[Path]
    before: State
    started: float
    versions: Dict[str, int] = field(default_factory=dict)

    @classmethod
    def start(cls, paths: Sequence[Path], data_dir: Optional[Path] = None) -> "Watch":
        tops = tuple(paths)
        if data_dir is None and tops and tops[0].name == DATA_FOLDERS[0]:
            data_dir = tops[0].parent       # protected_paths and data_paths start with data/out
        versions = data_versions(_store_keys(tops))
        return cls(tops, data_dir, protected_state(tops), time.time(), versions)

    def finish(self) -> Verdict:
        now = data_versions({k: p for k, p in _store_keys(self.paths).items() if k in self.versions})
        # A store held open across the whole window is judged by data_version alone: its stat moves with the run's
        # own commits. One held for part of the window only (opened at the run's first write) falls to content.
        foreign = sorted(k for k, v in self.versions.items() if now.get(k, v) != v)
        changed = [k for k in changes(self.before, protected_state(self.paths))
                   if not (k in self.versions and k in now)]
        if changed:
            mine = set(own_writes(changed, self.paths))
            changed = [k for k in changed if k not in mine]
        changed = [another_wrote(k) for k in foreign] + changed
        if not changed:
            return Verdict()
        holder = held_during(self.data_dir, LIBRARY, self.started, time.time()) if self.data_dir else None
        if holder is not None:
            return Verdict(warning=f"protected paths changed while {holder} held the library lock: {shown(changed)}")
        return Verdict(changed=changed)
