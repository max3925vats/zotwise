"""The corpus passes A, B and C read.

The corpus is the newest JSON per paper: for each item key, the JSON at the highest
skill version present under <data_dir>/out/. `_superseded/` and `_invalid/` sit inside
a version folder and are never globbed, since only the folder's own *.json are read.
A single version folder is still accepted, for comparison renders.
"""

import logging
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Union

logger = logging.getLogger(__name__)


def parse_version(name: str) -> Optional[Tuple[int, ...]]:
    """`0.5.2` -> (0, 5, 2); None for a folder that is not a skill version."""
    parts = name.split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def version_dirs(out_dir: Path) -> List[Path]:
    """Skill version folders under out_dir, oldest first (numeric, so 0.10.0 sorts after 0.9.0)."""
    if not out_dir.is_dir():
        return []
    found = [(parse_version(p.name), p) for p in out_dir.iterdir() if p.is_dir()]
    return [p for v, p in sorted((v, p) for v, p in found if v is not None)]


def newest_per_key(out_dir: Path) -> List[Path]:
    """One JSON per item key, from the highest version that has it; sorted by item key."""
    chosen: Dict[str, Path] = {}
    for folder in version_dirs(out_dir):
        for path in folder.glob("*.json"):
            # Later (higher) versions overwrite earlier ones in this loop.
            chosen[path.stem] = path
    return [chosen[k] for k in sorted(chosen)]


def corpus_paths(target: Path) -> List[Path]:
    """A folder holding JSONs directly (one version, a comparison render) gives exactly those;
    the out/ folder, which holds only version folders, gives the newest-per-key corpus."""
    own = sorted(target.glob("*.json"), key=lambda p: p.stem)
    return own if own else newest_per_key(target)


Corpus = Union[Path, Sequence[Path]]


def as_paths(corpus: Corpus) -> List[Path]:
    """Passes take a folder (resolved by corpus_paths) or the JSON paths themselves."""
    if isinstance(corpus, Path):
        return [corpus] if corpus.suffix == ".json" else corpus_paths(corpus)
    return sorted(corpus, key=lambda p: p.stem)
