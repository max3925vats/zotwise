"""The one module that touches an embedding model, so switching models is a config change and a re-embed.

Everything else asks an Embedder for vectors. The heavy libraries (torch, transformers, adapters,
sentence-transformers) are imported inside the loaders, so importing this module costs nothing and
tests, which use a fake Embedder, never load them.

Model files come from Hugging Face once, by `snapshot_download` at a pinned commit, and are then
loaded from that local folder, so no library makes a network call of its own. The download sends
`hf_token` when config.toml sets one, and no token otherwise, never a stored Hugging Face login; the
token is passed straight through, never printed or logged. A cached snapshot missing any pinned file
(an interrupted download) is fetched again.
"""

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Protocol, Tuple

from ..console import adopt_library_loggers

logger = logging.getLogger(__name__)

# Telemetry would be a network call that is not the model download, the only one allowed.
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

MAX_TOKENS = 512    # both candidates are BERT-base encoders with a 512-token window


@dataclass(frozen=True)
class Candidate:
    """A model zotwise knows how to run, with the files it needs from each repo.

    `adapter_revision` is pinned here because config.toml has one `embedding_revision`, the base model's.
    `separator` is the tokenizer's separator token, known without loading the model so discovery's
    candidate texts (title, separator, abstract) can be checked against the cache; a loaded
    embedder reports its own tokenizer's, and the two must agree.
    """

    model: str
    revision: str
    files: Tuple[str, ...]
    adapter: Optional[str] = None
    adapter_revision: Optional[str] = None
    adapter_files: Tuple[str, ...] = ()
    separator: str = "[SEP]"


# The candidate models. Revisions are pinned commits of the repos' main branches.
SPECTER2 = Candidate(
    model="allenai/specter2_base", revision="3447645e1def9117997203454fa4495937bfbd83",
    files=("config.json", "pytorch_model.bin", "special_tokens_map.json", "tokenizer.json",
           "tokenizer_config.json", "vocab.txt"),
    adapter="allenai/specter2", adapter_revision="2081559630a80fc5851d8f798a05ba81e9468089",
    adapter_files=("adapter_config.json", "pytorch_adapter.bin"))
BGE_BASE = Candidate(
    model="BAAI/bge-base-en-v1.5", revision="a5beb1e3e68b9ab74eb54cfd186867f64f240e1a",
    # safetensors only: the repo also carries a .bin copy and an ONNX export, neither needed.
    files=("config.json", "model.safetensors", "modules.json", "1_Pooling/config.json",
           "config_sentence_transformers.json", "sentence_bert_config.json", "special_tokens_map.json",
           "tokenizer.json", "tokenizer_config.json", "vocab.txt"))
CANDIDATES: Dict[str, Candidate] = {c.model: c for c in (SPECTER2, BGE_BASE)}


class Embedder(Protocol):
    """One text in, one vector out. Same model, revision and text give the same vector. A real embedder
    also has `max_tokens` and `tokens(text)`, so a profile cut at the input limit can be counted;
    an embedder without them counts nothing as cut. A real embedder also has
    `separator`, its tokenizer's separator token."""

    model: str
    revision: str

    def embed(self, text: str) -> List[float]: ...


# (model, revision, hf_token) -> Embedder. Production uses load_embedder; tests pass a fake.
EmbedderFactory = Callable[[str, str, Optional[str]], Embedder]


@dataclass(frozen=True)
class Download:
    """What fetching one model cost: bytes on disk for the pinned files, wall time, and whether it was cached."""

    bytes: int
    seconds: float
    cached: bool


def cache_revision(model: str, revision: str) -> str:
    """The revision the embedding cache is keyed by: the configured one, plus the adapter's pinned revision
    for a model that has one, so a new adapter never reads old vectors."""
    known = CANDIDATES.get(model)
    return f"{revision}+{known.adapter_revision}" if known and known.adapter_revision else revision


def candidate_for(model: str, revision: str) -> Candidate:
    """The known candidate for a configured model, at the configured revision.

    Raises:
        ValueError: For a model zotwise has no loader for.
    """
    known = CANDIDATES.get(model)
    if known is None:
        raise ValueError(f"no loader for embedding model {model!r}; known: {', '.join(CANDIDATES)}")
    if revision == known.revision:
        return known
    return Candidate(known.model, revision, known.files, known.adapter, known.adapter_revision, known.adapter_files,
                     known.separator)


def _complete(folder: Path, files: Tuple[str, ...]) -> bool:
    # Snapshot entries are symlinks into the blob store; exists() follows them, so a dangling link is missing.
    return all((folder / f).exists() for f in files)


class NotCached(OSError):
    """A cache-only load found the model missing from the Hugging Face cache, or only partly there."""


def _fetch(repo: str, revision: str, files: Tuple[str, ...], token: Optional[str],
           local_only: bool = False) -> Tuple[Path, bool]:
    """The snapshot folder and whether it was cached. With `local_only` nothing is downloaded: a model not
    completely in the cache raises NotCached."""
    import huggingface_hub
    from huggingface_hub.errors import LocalEntryNotFoundError
    adopt_library_loggers()
    # token=False sends no token at all: only `hf_token` from config authenticates, never the login stored by
    # `huggingface-cli login`.
    auth = token if token else False
    try:
        # A cached snapshot needs no network at all, when every pinned file is really there.
        folder = Path(huggingface_hub.snapshot_download(repo, revision=revision, allow_patterns=list(files),
                                                        local_files_only=True, token=auth))
        if _complete(folder, files):
            return folder, True
        if local_only:
            raise NotCached(f"{repo}@{revision[:8]}: cached snapshot incomplete")
        logger.warning("embedding model %s@%s: cached snapshot incomplete, downloading again", repo, revision[:8])
    except LocalEntryNotFoundError:
        if local_only:
            raise NotCached(f"{repo}@{revision[:8]}: not in the Hugging Face cache") from None
    folder = Path(huggingface_hub.snapshot_download(repo, revision=revision, allow_patterns=list(files), token=auth))
    if not _complete(folder, files):
        raise OSError(f"{repo}@{revision[:8]}: download incomplete, {len(files)} pinned files expected")
    return folder, False


def _size(folder: Path, files: Tuple[str, ...]) -> int:
    # Snapshot entries are symlinks into the blob store; stat follows them to the real file.
    return sum((folder / f).stat().st_size for f in files if (folder / f).exists())


def download(c: Candidate, token: Optional[str],
             local_only: bool = False) -> Tuple[Path, Optional[Path], Download]:
    """Fetch the pinned files (base, then adapter) into the Hugging Face cache, or find them there (only find,
    raising NotCached, with `local_only`)."""
    start = time.monotonic()
    base, base_cached = _fetch(c.model, c.revision, c.files, token, local_only)
    adapter, adapter_cached = None, True
    if c.adapter:
        adapter, adapter_cached = _fetch(c.adapter, c.adapter_revision or "", c.adapter_files, token, local_only)
    size = _size(base, c.files) + (_size(adapter, c.adapter_files) if adapter else 0)
    return base, adapter, Download(size, round(time.monotonic() - start, 1), base_cached and adapter_cached)


class _Specter2:
    """SPECTER2 base with the proximity adapter, per its model card: [CLS] of the last hidden state."""

    def __init__(self, c: Candidate, base: Path, adapter: Path):
        import torch
        from adapters import AutoAdapterModel
        from transformers import AutoTokenizer
        self.model, self.revision = c.model, c.revision
        self._torch = torch
        self._tok = AutoTokenizer.from_pretrained(base)
        self._net = AutoAdapterModel.from_pretrained(base)
        self._net.load_adapter(str(adapter), load_as="proximity", set_active=True)
        self._net.eval()
        self.max_tokens = MAX_TOKENS
        self.separator = str(self._tok.sep_token)

    def tokens(self, text: str) -> int:
        return len(self._tok(text)["input_ids"])

    def embed(self, text: str) -> List[float]:
        # One text per call: no padding, so a vector never depends on what else was in a batch.
        inputs = self._tok(text, truncation=True, max_length=MAX_TOKENS, return_tensors="pt",
                           return_token_type_ids=False)
        with self._torch.no_grad():
            out = self._net(**inputs)
        return out.last_hidden_state[0, 0, :].tolist()


class _SentenceTransformer:
    """bge-base through sentence-transformers, per its model card; normalized, no query instruction
    (the instruction is for short queries against passages, and profiles are compared to profiles)."""

    def __init__(self, c: Candidate, base: Path):
        from sentence_transformers import SentenceTransformer
        self.model, self.revision = c.model, c.revision
        self._net = SentenceTransformer(str(base), device="cpu")
        self._net.max_seq_length = MAX_TOKENS
        self.max_tokens = MAX_TOKENS
        # The model's own tokenizer's separator, not an assumed "[SEP]".
        self.separator = str(self._net.tokenizer.sep_token)

    def tokens(self, text: str) -> int:
        return len(self._net.tokenizer(text)["input_ids"])

    def embed(self, text: str) -> List[float]:
        return self._net.encode([text], batch_size=1, normalize_embeddings=True,
                                show_progress_bar=False)[0].tolist()


def load_candidate(c: Candidate, token: Optional[str],
                   local_only: bool = False) -> Tuple[Embedder, Download, float]:
    """Download if needed (never with `local_only`: a model not cached raises NotCached), then load on the CPU
    (deterministic across runs, fast enough at library scale).
    Returns the embedder, what the download cost, and the load time in seconds."""
    base, adapter, got = download(c, token, local_only)
    logger.info("embedding model %s@%s: %s, %.0f MB", c.model, c.revision[:8],
                "cached" if got.cached else f"downloaded in {got.seconds}s", got.bytes / 1e6)
    start = time.monotonic()
    embedder: Embedder = _Specter2(c, base, adapter) if c.adapter and adapter else _SentenceTransformer(c, base)
    # transformers and huggingface_hub set up their own terminal loggers on import; their warnings go to the log.
    adopt_library_loggers()
    return embedder, got, round(time.monotonic() - start, 1)


def load_embedder(model: str, revision: str, token: Optional[str]) -> Embedder:
    return load_candidate(candidate_for(model, revision), token)[0]

