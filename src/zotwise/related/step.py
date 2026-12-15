"""The ingest embedding step: embed every paper profile missing from the cache for the configured model.

Skipped while no model is configured. The model is loaded only when something is missing, so a run
with every profile cached makes no download and loads nothing.
"""

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from ..console import tracked
from ..config import Config
from ..render.zotero_meta import Snapshot
from . import cache
from .embeddings import EmbedderFactory, cache_revision, load_embedder
from .profile import corpus_profiles

logger = logging.getLogger(__name__)
SKIPPED = "skipped (no embedding_model configured)"
COMMIT_EVERY = 50   # a failure late in a long embed keeps what was done (RD-4)


@dataclass
class EmbedStats:
    model: str
    revision: str
    profiles: int = 0
    cached: int = 0
    embedded: int = 0
    seconds: float = 0.0
    cut: int = 0             # profiles embedded this run that were longer than the model's input limit
    cut_tokens: int = 0      # tokens cut from them, in all

    def line(self) -> str:
        cut = f", {self.cut} cut at the model's input limit ({self.cut_tokens} tokens dropped)" if self.cut else ""
        return (f"{self.model}@{self.revision[:8]}: {self.profiles} profiles, {self.cached} cached, "
                f"{self.embedded} embedded in {self.seconds}s{cut}")


def embed_profiles(profiles: Dict[str, str], model: str, revision: str, cache_path: Path,
                   token: Optional[str], factory: EmbedderFactory = load_embedder) -> EmbedStats:
    """Embed each profile whose (model, cache revision, sha256) is not cached yet. Identical profiles embed
    once. Vectors are committed every COMMIT_EVERY, so a failure keeps what came before it."""
    stats = EmbedStats(model, revision, profiles=len(profiles))
    key_revision = cache_revision(model, revision)
    conn = cache.open_cache(cache_path)
    try:
        have = cache.cached_shas(conn, model, key_revision)
        missing = {cache.profile_sha(t): t for t in profiles.values() if cache.profile_sha(t) not in have}
        stats.cached = sum(1 for t in profiles.values() if cache.profile_sha(t) in have)
        if not missing:
            return stats
        embedder = factory(model, revision, token)
        limit = getattr(embedder, "max_tokens", None)
        start = time.monotonic()
        for sha, text in tracked(sorted(missing.items()), "profiles"):
            if limit is not None:
                # Embedder (the Protocol) leaves tokens() out; any embedder with max_tokens has it.
                over = getattr(embedder, "tokens")(text) - limit
                if over > 0:
                    stats.cut += 1
                    stats.cut_tokens += over
            cache.put(conn, model, key_revision, sha, embedder.embed(text))
            stats.embedded += 1
            if stats.embedded % COMMIT_EVERY == 0:
                conn.commit()
        conn.commit()
        stats.seconds = round(time.monotonic() - start, 1)
    finally:
        conn.close()
    return stats


def missing_count(cfg: Config, paths: Sequence[Path], snapshot: Snapshot) -> int:
    """For a dry run: profiles a real run would embed. Read-only."""
    if not cfg.embedding_model or not cfg.embedding_revision:
        return 0
    conn = cache.open_readonly(cfg.embeddings_path)
    try:
        have = cache.cached_shas(conn, cfg.embedding_model, cache_revision(cfg.embedding_model, cfg.embedding_revision))
    finally:
        if conn is not None:
            conn.close()
    return len({cache.profile_sha(t) for t in corpus_profiles(paths, snapshot).values()} - have)


def failed(lines: List[str]) -> bool:
    return any(line.startswith("FAILED") for line in lines)


def run_step(cfg: Config, paths: Sequence[Path], snapshot: Snapshot,
             factory: Optional[EmbedderFactory] = None) -> List[str]:
    """The embedding step for an ingest run, and the same step inside `zotwise all`; returns
    the report lines. A failure is logged and the run goes on. `factory` None is the real loader."""
    factory = factory or load_embedder
    if not cfg.embedding_model:
        return [SKIPPED]
    if not cfg.embedding_revision:
        return ["skipped (embedding_model is set but embedding_revision is empty; the revision is pinned)"]
    try:
        stats = embed_profiles(corpus_profiles(paths, snapshot), cfg.embedding_model, cfg.embedding_revision,
                               cfg.embeddings_path, cfg.hf_token, factory)
    except Exception as exc:  # a download or model failure must not cost the run its render
        # The message says what failed (a path, a status). A download library could echo the token it was
        # given, so it is cut out before anything is logged.
        message = str(exc).replace(cfg.hf_token, "[token]") if cfg.hf_token else str(exc)
        logger.error("embeddings step failed, render continues with what is cached: %s: %s",
                     type(exc).__name__, message)
        return [f"FAILED: {type(exc).__name__}"]
    return [stats.line()]
