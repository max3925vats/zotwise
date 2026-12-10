"""A fake embedding module: no model, no download, no network. Letter counts as the vector, so similar
texts get similar vectors and the same text always gets the same vector."""

import string
from typing import List, Optional, Tuple

from zotwise.related.embeddings import Candidate, Download

FAKE_MODEL, FAKE_REVISION = "fake/letters", "0" * 40


class FakeEmbedder:
    def __init__(self, model: str = FAKE_MODEL, revision: str = FAKE_REVISION):
        self.model, self.revision = model, revision
        self.separator = "[SEP]"
        self.calls: List[str] = []

    def embed(self, text: str) -> List[float]:
        self.calls.append(text)
        low = text.lower()
        return [float(low.count(c)) for c in string.ascii_lowercase]


class FakeFactory:
    """Stands in for load_embedder; records every load so tests can see when a model was loaded."""

    def __init__(self) -> None:
        self.loads: List[Tuple[str, str, Optional[str]]] = []
        self.embedder = FakeEmbedder()

    def __call__(self, model: str, revision: str, token: Optional[str]) -> FakeEmbedder:
        self.loads.append((model, revision, token))
        self.embedder.model, self.embedder.revision = model, revision
        return self.embedder


def fake_loader(c: Candidate, token: Optional[str]) -> Tuple[FakeEmbedder, Download, float]:
    """Stands in for load_candidate in `related compare`."""
    return FakeEmbedder(c.model, c.revision), Download(1_000_000, 0.0, True), 0.0
