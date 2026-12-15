"""Library vectors from title and abstract, and from the title alone, for scoring candidates against.

Candidates have a title and usually an abstract, not an extraction, so the library gets vectors made the
same way: title, the tokenizer's separator token, abstract (SPECTER2's training input), and the title on
its own. The abstract is Zotero's `abstractNote` (the inventory's `abstract`), else the one
`discovery library-abstracts` stored from OpenAlex in the candidates store's `library_abstracts`, else none.
Nothing here calls the network. Vectors go in the related works' embedding cache, keyed by the sha256 of the text, so
these and the extraction profiles never collide and the cache schema is unchanged.
"""

import logging
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from ..config import Config
from ..related import cache
from ..related.embeddings import CANDIDATES, EmbedderFactory, cache_revision, load_embedder
from ..related.step import EmbedStats, embed_profiles
from .reference import learning
from .store import BUSY_TIMEOUT_S, normalize_doi, store_path

logger = logging.getLogger(__name__)

ZOTERO, OPENALEX = "zotero", "openalex"
DEFAULT_SEPARATOR = "[SEP]"


def rebuild_abstract(inverted: Optional[Mapping[str, Sequence[int]]]) -> Optional[str]:
    """OpenAlex's inverted index (word -> positions) back to the text, words in position order."""
    if not inverted:
        return None
    placed: List[Tuple[int, str]] = [(pos, word) for word, positions in inverted.items() for pos in positions or []]
    text = " ".join(word for _, word in sorted(placed))
    return text or None


def openalex_abstracts(data_dir: Path, items: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    """Item key -> the OpenAlex abstract stored for its DOI in `library_abstracts`. Read-only, never creates."""
    path = store_path(data_dir)
    if not path.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_S)
        try:
            by_doi = dict(conn.execute("SELECT doi, abstract FROM library_abstracts WHERE abstract IS NOT NULL"))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        # A store from before the table existed has nothing to give; anything else is worth a line.
        if "no such table" not in str(exc):
            logger.warning("discovery: candidates store unreadable for library abstracts: %s", exc)
        return {}
    out: Dict[str, str] = {}
    for item in items:
        doi = normalize_doi(item.get("doi"))
        if doi and by_doi.get(doi):
            out[item["item_key"]] = by_doi[doi]
    return out


def separator_for(model: Optional[str]) -> str:
    """The configured model's separator token, without loading the model."""
    known = CANDIDATES.get(model or "")
    return known.separator if known else DEFAULT_SEPARATOR


@dataclass(frozen=True)
class PaperText:
    item_key: str
    title: str
    title_only: str                       # the title alone
    title_abstract: Optional[str]         # title, separator, abstract; None without an abstract
    abstract_source: Optional[str]        # zotero, openalex, or None


def paper_texts(items: Sequence[Dict[str, Any]], oa_abstracts: Mapping[str, str], separator: str) -> List[PaperText]:
    """One PaperText per library item with a title, in item key order."""
    out = []
    for item in sorted(items, key=lambda i: i["item_key"]):
        title = (item.get("title") or "").strip()
        if not title:
            continue
        abstract, source = (item.get("abstract") or "").strip(), ZOTERO
        if not abstract:
            abstract, source = (oa_abstracts.get(item["item_key"]) or "").strip(), OPENALEX
        if not abstract:
            out.append(PaperText(item["item_key"], title, title, None, None))
        else:
            out.append(PaperText(item["item_key"], title, title, text_of(title, abstract, separator), source))
    return out


def library_texts(cfg: Config, items: Sequence[Dict[str, Any]]) -> List[PaperText]:
    """The library papers discovery scores against: every item but the Reference ones (reference.py), so they
    stay out of the library vectors, the bar's calibration and the triage examples. A change to that set changes
    the vector keys, so the cold version, and the next run scores again."""
    kept = learning(items)
    return paper_texts(kept, openalex_abstracts(cfg.data_dir, kept), separator_for(cfg.embedding_model))


def _profiles(texts: Sequence[PaperText]) -> Dict[str, str]:
    profiles = {f"{t.item_key}|t": t.title_only for t in texts}
    profiles.update({f"{t.item_key}|ta": t.title_abstract for t in texts if t.title_abstract})
    return profiles


def text_of(title: str, abstract: Optional[str], separator: str) -> str:
    """Title, separator, abstract; the title alone without an abstract. Library papers and candidates alike."""
    # No spaces around the separator: the SPECTER2 model card's `title + sep_token + abstract`.
    return f"{title}{separator}{abstract}" if abstract else title


def checked_factory(cfg: Config, factory: Optional[EmbedderFactory] = None) -> EmbedderFactory:
    """The embedder factory, checking that the loaded tokenizer's separator is the one texts were built with
    (they would otherwise be keyed under the wrong text).

    Raises:
        ValueError: No model configured (at once), or a separator mismatch (when the model loads).
    """
    if not cfg.embedding_model or not cfg.embedding_revision:
        raise ValueError("embedding_model and embedding_revision must be set in config.toml")
    separator = separator_for(cfg.embedding_model)
    base = factory or load_embedder

    def checked(model: str, revision: str, token: Optional[str]):
        embedder = base(model, revision, token)
        got = getattr(embedder, "separator", separator)
        if got != separator:
            raise ValueError(f"{model}: tokenizer separator {got!r}, expected {separator!r}")
        return embedder

    return checked


def embed_texts(cfg: Config, texts: Dict[str, str], factory: Optional[EmbedderFactory] = None) -> EmbedStats:
    """Embed whichever of the texts are not cached yet (key -> text; the key is only for counting)."""
    checked = checked_factory(cfg, factory)
    assert cfg.embedding_model and cfg.embedding_revision
    return embed_profiles(texts, cfg.embedding_model, cfg.embedding_revision, cfg.embeddings_path, cfg.hf_token,
                          checked)


def cached_vectors(cfg: Config, texts: Iterable[str]) -> Dict[str, np.ndarray]:
    """sha256 of text -> cached vector for the configured model; read-only, embeds nothing."""
    if not cfg.embedding_model or not cfg.embedding_revision:
        return {}
    conn = cache.open_readonly(cfg.embeddings_path)
    try:
        return cache.get_many(conn, cfg.embedding_model, cache_revision(cfg.embedding_model, cfg.embedding_revision),
                              [cache.profile_sha(t) for t in texts])
    finally:
        if conn is not None:
            conn.close()


def embed_library(cfg: Config, items: Sequence[Dict[str, Any]],
                  factory: Optional[EmbedderFactory] = None) -> EmbedStats:
    """Embed every title-abstract and title-only text not cached yet, through the related embedder.

    Raises:
        ValueError: No model configured, or the loaded tokenizer's separator differs from the one the
            texts were built with.
    """
    checked_factory(cfg, factory)   # the model check comes before the texts are built
    return embed_texts(cfg, _profiles(library_texts(cfg, items)), factory)


@dataclass
class LibraryVectors:
    """Row i of each matrix is the paper at index i of its key list; papers not embedded yet are left out."""

    title_abstract_keys: List[str] = field(default_factory=list)
    title_abstract: np.ndarray = field(default_factory=lambda: np.zeros((0, 0)))
    title_only_keys: List[str] = field(default_factory=list)
    title_only: np.ndarray = field(default_factory=lambda: np.zeros((0, 0)))
    # The cache keys (sha256 of each text) of the rows above, in the same order; the model version hashes them.
    title_abstract_shas: List[str] = field(default_factory=list)
    title_only_shas: List[str] = field(default_factory=list)


def _matrix(texts: Sequence[Tuple[str, str]],
            vectors: Mapping[str, np.ndarray]) -> Tuple[List[str], np.ndarray, List[str]]:
    keys, rows, shas = [], [], []
    for key, text in texts:
        sha = cache.profile_sha(text)
        vec = vectors.get(sha)
        if vec is not None:
            keys.append(key)
            rows.append(vec)
            shas.append(sha)
    return keys, (np.vstack(rows) if rows else np.zeros((0, 0))), shas


def library_matrices(cfg: Config, items: Sequence[Dict[str, Any]]) -> LibraryVectors:
    """The library's cached vectors of both kinds, for scoring candidates. Read-only; embeds nothing."""
    if not cfg.embedding_model or not cfg.embedding_revision:
        return LibraryVectors()
    texts = library_texts(cfg, items)
    conn = cache.open_readonly(cfg.embeddings_path)
    try:
        shas = [cache.profile_sha(t.title_only) for t in texts]
        shas += [cache.profile_sha(t.title_abstract) for t in texts if t.title_abstract]
        vectors = cache.get_many(conn, cfg.embedding_model,
                                 cache_revision(cfg.embedding_model, cfg.embedding_revision), shas)
    finally:
        if conn is not None:
            conn.close()
    ta_keys, ta, ta_shas = _matrix([(t.item_key, t.title_abstract) for t in texts if t.title_abstract], vectors)
    t_keys, t, t_shas = _matrix([(t.item_key, t.title_only) for t in texts], vectors)
    return LibraryVectors(ta_keys, ta, t_keys, t, ta_shas, t_shas)


def library_shas(cfg: Config, texts: Sequence[PaperText]) -> Optional[Tuple[List[str], List[str]]]:
    """(title and abstract, title only) cache keys of the library texts already embedded, the keys the next
    scoring's library vectors carry (`library_matrices`), read without loading a vector; None while
    embedding_model or embedding_revision is not set."""
    if not cfg.embedding_model or not cfg.embedding_revision:
        return None
    conn = cache.open_readonly(cfg.embeddings_path)
    try:
        have = cache.cached_shas(conn, cfg.embedding_model, cache_revision(cfg.embedding_model, cfg.embedding_revision))
    finally:
        if conn is not None:
            conn.close()
    ta = [cache.profile_sha(t.title_abstract) for t in texts if t.title_abstract]
    t = [cache.profile_sha(t.title_only) for t in texts]
    return [s for s in ta if s in have], [s for s in t if s in have]


def vector_counts(cfg: Config, texts: Sequence[PaperText]) -> Optional[Dict[str, int]]:
    """How many texts of each kind are cached for the configured model; None while embedding_model or
    embedding_revision is not set."""
    if not cfg.embedding_model or not cfg.embedding_revision:
        return None
    conn = cache.open_readonly(cfg.embeddings_path)
    try:
        have = cache.cached_shas(conn, cfg.embedding_model, cache_revision(cfg.embedding_model, cfg.embedding_revision))
    finally:
        if conn is not None:
            conn.close()
    return {"title_abstract": sum(1 for t in texts if t.title_abstract and cache.profile_sha(t.title_abstract) in have),
            "title_only": sum(1 for t in texts if cache.profile_sha(t.title_only) in have)}
