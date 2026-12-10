"""The run's own writes to protected paths, told apart from a session's without timing.

With several sessions at once, the run's parent process writes protected paths (out/, the state store, the run log,
the summaries and equations stores) while other sessions are running. An earlier rule excused a change when the path's
stat matched the run's last recorded write, so a session's write landing inside the run's own write window passed
as the run's. Two checks here replace that guess; neither depends on when things happen (the third, the session's
own tool calls, is `tools.writes_outside`):

- **Content.** Every write the run makes goes through `writing`, which records the sha256 of the bytes the run put
  there (`wrote` for a file whose bytes are known before it lands, such as a JSON moved into out/; otherwise the
  file's content as the window closes). A changed file is the run's own only when its content hash now equals that.
- **data_version.** For a SQLite store the run holds open (`holding`, `holding_lazy`), `PRAGMA data_version` on the
  run's own connection, read at each session's start and end. SQLite changes it only when another connection
  commits, so the run's own writes never move it, whenever they land.

Workers read data_version under the writes lock, and the parent uses a held connection only inside `writing`, so a
connection is never used by two threads at once (held connections are opened with check_same_thread off).
"""

import hashlib
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Tuple

Opener = Callable[[Path], sqlite3.Connection]

_LOCK = threading.RLock()     # re-entrant: one recorded write may wrap another
_CONTENT: Dict[str, Optional[str]] = {}     # absolute path -> sha256 of the run's own content (None: the run removed it)
_WINDOWS: List[Dict[str, Optional[str]]] = []     # the open `writing` windows' explicit records, innermost last
_HELD: Dict[str, Optional[sqlite3.Connection]] = {}     # absolute path -> the run's connection (None: not opened yet)
_OPENERS: Dict[str, Opener] = {}


def _key(path: Path) -> str:
    return str(path.absolute())


def sha256_of(path: Path) -> Optional[str]:
    """The file's sha256, None when it is absent or not a file."""
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None
    return h.hexdigest()


def _stat(path: Path) -> Optional[Tuple[int, int, int]]:
    try:
        st = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return st.st_size, st.st_mtime_ns, st.st_ino


def _files_under(paths: Sequence[Path]) -> Dict[str, Optional[Tuple[int, int, int]]]:
    """Absolute path -> stat of every file given, and of every file under each folder given (hidden ones left out,
    as protected_state does). The stat only finds which files the window touched; what is recorded is content."""
    out: Dict[str, Optional[Tuple[int, int, int]]] = {}
    for top in paths:
        if not top.is_dir():
            out[_key(top)] = _stat(top)
            continue
        for root, dirs, files in os.walk(top):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in files:
                if not name.startswith("."):
                    path = Path(root) / name
                    out[_key(path)] = _stat(path)
    return out


@contextmanager
def writing(*paths: Path) -> Iterator[None]:
    """Wrap a write the run itself makes to protected paths: files, or folders (every file in them is compared before
    and after, so a file moved within or out of one is recorded at both ends). Each file the window changed is
    recorded by content: the hash `wrote` gave for it inside the window, else its content as the window closes.
    Sessions checking their paths wait while it runs, so a check never sees a write that is not recorded yet."""
    with _LOCK:
        before = _files_under(paths)
        named: Dict[str, Optional[str]] = {}
        _WINDOWS.append(named)
        try:
            yield
        finally:
            _WINDOWS.pop()
            after = _files_under(paths)
            for key in set(before) | set(after):
                if key in named:
                    _CONTENT[key] = named[key]
                elif before.get(key) != after.get(key) or key in _CONTENT:
                    _CONTENT[key] = sha256_of(Path(key)) if after.get(key) is not None else None
            if _WINDOWS:
                _WINDOWS[-1].update(named)     # an outer window keeps what an inner one was told


def wrote(path: Path, sha256: Optional[str]) -> None:
    """Record the bytes the run is putting at `path` (None: it removes the file), known before they land: a JSON
    moved into out/ is hashed in the temp folder before the move. Inside a `writing` window this wins over the
    file's content at the window's close; outside one it is recorded at once."""
    with _LOCK:
        if _WINDOWS:
            _WINDOWS[-1][_key(path)] = sha256
        else:
            _CONTENT[_key(path)] = sha256


def own(paths: Dict[str, Path]) -> List[str]:
    """The keys whose file's content now equals the run's own last recorded write. Takes the writes lock, so a write
    in progress finishes (and is recorded) first."""
    with _LOCK:
        mine = []
        for key, path in paths.items():
            k = _key(path)
            if k in _CONTENT and _CONTENT[k] == sha256_of(path):
                mine.append(key)
        return mine


# ---- held SQLite stores --------------------------------------------------------------------------------------------

@contextmanager
def holding(path: Path, conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """The run writes the store at `path` only through `conn` while this is open; sessions compare data_version."""
    with _LOCK:
        _HELD[_key(path)] = conn
    try:
        yield conn
    finally:
        with _LOCK:
            _HELD.pop(_key(path), None)


@contextmanager
def holding_lazy(path: Path, opener: Opener) -> Iterator[None]:
    """As `holding`, with the connection opened at the run's first write (`store`), so a run that stores nothing
    creates no store. Closed at the end."""
    k = _key(path)
    with _LOCK:
        _HELD[k], _OPENERS[k] = None, opener
    try:
        yield
    finally:
        with _LOCK:
            conn = _HELD.pop(k, None)
            _OPENERS.pop(k, None)
        if conn is not None:
            conn.close()


@contextmanager
def store(path: Path, opener: Opener) -> Iterator[sqlite3.Connection]:
    """The run's connection to the store: the held one (opened now if it is held lazily), else one opened here and
    closed afterwards."""
    k = _key(path)
    with _LOCK:
        held = k in _HELD
        if held and _HELD[k] is None:
            _HELD[k] = _OPENERS[k](path)
        conn = _HELD[k] if held else None
    if conn is not None:
        try:
            yield conn
        except BaseException:
            conn.rollback()     # a held connection outlives this write: an unfinished one must not stay open
            raise
        return
    conn = opener(path)
    try:
        yield conn
    finally:
        conn.close()


def data_versions(paths: Dict[str, Path]) -> Dict[str, int]:
    """Key -> data_version on the run's own connection, for each path the run holds open now."""
    out: Dict[str, int] = {}
    with _LOCK:
        for key, path in paths.items():
            conn = _HELD.get(_key(path))
            if conn is not None:
                out[key] = int(conn.execute("PRAGMA data_version").fetchone()[0])
    return out


def is_held(path: Path) -> bool:
    with _LOCK:
        return _key(path) in _HELD


def forget_writes() -> None:
    """Clear the content record (tests, and the start of each run). Held stores are the run's own to release."""
    with _LOCK:
        _CONTENT.clear()
