"""The embedding cache, <data_dir>/embeddings/embeddings.sqlite.

Keyed by model, revision and the sha256 of the profile text. Rows for another model or revision are
kept, never deleted, so switching back costs nothing. Vectors are float32 bytes. The one delete is the discovery
tidy's: the vector of a candidate it shrinks to a seen record, whose text is gone so the vector is never asked for.
"""

import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

import numpy as np

SCHEMA = """
CREATE TABLE IF NOT EXISTS vectors (
    model TEXT,
    revision TEXT,
    profile_sha256 TEXT,
    dim INTEGER,
    vector BLOB,                  -- float32, little-endian
    embedded_at TEXT,
    PRIMARY KEY (model, revision, profile_sha256)
);
"""


def profile_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def open_cache(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn


def open_readonly(path: Path) -> Optional[sqlite3.Connection]:
    """None when no cache exists yet; never creates one."""
    if not path.exists():
        return None
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def cached_shas(conn: Optional[sqlite3.Connection], model: str, revision: str) -> set:
    if conn is None:
        return set()
    rows = conn.execute("SELECT profile_sha256 FROM vectors WHERE model = ? AND revision = ?", (model, revision))
    return {r[0] for r in rows}


def put(conn: sqlite3.Connection, model: str, revision: str, sha: str, vector: List[float]) -> None:
    arr = np.asarray(vector, dtype="<f4")
    conn.execute("INSERT OR REPLACE INTO vectors VALUES (?, ?, ?, ?, ?, ?)",
                 (model, revision, sha, int(arr.shape[0]), arr.tobytes(),
                  datetime.now(timezone.utc).isoformat(timespec="seconds")))


def get_many(conn: Optional[sqlite3.Connection], model: str, revision: str,
             shas: Iterable[str]) -> Dict[str, np.ndarray]:
    """sha -> vector for those cached; missing ones are simply absent."""
    if conn is None:
        return {}
    wanted = set(shas)
    out: Dict[str, np.ndarray] = {}
    for sha, blob in conn.execute("SELECT profile_sha256, vector FROM vectors WHERE model = ? AND revision = ?",
                                  (model, revision)):
        if sha in wanted:
            out[sha] = np.frombuffer(blob, dtype="<f4").astype(np.float64)
    return out


def vector_key(model: str, revision: str, text: str) -> tuple:
    """The cache's key for a text's vector: (model, revision, sha256 of the text). `revision` is the cache
    revision (embeddings.cache_revision), the one `put` was given, so a caller finds the row a writer stored."""
    return model, revision, profile_sha(text)


def stored_bytes(conn: Optional[sqlite3.Connection], model: str, revision: str, shas: Sequence[str]) -> Dict[str, int]:
    """sha -> the bytes its stored vector takes (the blob and its key), for those cached; read only."""
    if conn is None or not shas:
        return {}
    out: Dict[str, int] = {}
    for start in range(0, len(shas), 500):
        chunk = list(shas[start:start + 500])
        rows = conn.execute(f"SELECT profile_sha256, LENGTH(vector) + LENGTH(profile_sha256) + LENGTH(model) "
                            f"+ LENGTH(revision) FROM vectors WHERE model = ? AND revision = ? AND profile_sha256 "
                            f"IN ({', '.join('?' * len(chunk))})", (model, revision, *chunk))
        out.update({str(r[0]): int(r[1] or 0) for r in rows})
    return out


def delete(conn: sqlite3.Connection, model: str, revision: str, shas: Sequence[str]) -> int:
    """Deletes these texts' vectors under the model and revision; returns how many rows went. The caller
    commits. Only the tidy calls it, for papers whose text is dropped, so their vectors are never read again."""
    gone = 0
    for start in range(0, len(shas), 500):
        chunk = list(shas[start:start + 500])
        gone += conn.execute(f"DELETE FROM vectors WHERE model = ? AND revision = ? AND profile_sha256 IN "
                             f"({', '.join('?' * len(chunk))})", (model, revision, *chunk)).rowcount
    return gone
