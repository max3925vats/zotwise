"""Concepts refused on a model.

When a session is refused, every concept of its batch is marked refused on that model in summaries.sqlite. A run
on that model that does not name concepts (plain, or `--all`) leaves them out and lists them as skipped; they
stay due. `--concepts NAME ...` runs a named concept whatever its marks. One stored ok result clears the
concept's marks. So an unattended run never resends a refused batch again and again.
"""

from pathlib import Path
from typing import Dict, List, Sequence, Tuple

from .due import Due
from .library import Library
from .store import Refused, read_refused

__all__ = ["RETRY_MODEL", "held_back", "marks_in_library", "status_lines"]

# The model a refused batch is retried on by hand (runs use claude-opus-5-5; a refused batch is retried on
# claude-opus-5). Only status's suggested command uses it; nothing runs on it by itself.
RETRY_MODEL = "claude-opus-5"


def marks_in_library(path: Path, lib: Library, moves: Dict[str, str]) -> List[Refused]:
    """The store's marks, each under the key its concept has now (a rename moves it), and only those whose
    concept is still in the library."""
    out = []
    for m in read_refused(path):
        key = moves.get(m.concept_key, m.concept_key)
        if key in lib.concepts:
            out.append(Refused(key, m.model, lib.concepts[key].canonical, m.run_id, m.marked_at))
    return out


def held_back(due: Sequence[Due], marks: Sequence[Refused], model: str,
              named: bool) -> Tuple[List[Due], List[Due]]:
    """(due to run, due but skipped as refused on `model`). Concepts named with --concepts are never held."""
    if named:
        return list(due), []
    marked = {m.concept_key for m in marks if m.model == model}
    return [d for d in due if d.concept.key not in marked], [d for d in due if d.concept.key in marked]


def _quoted(name: str) -> str:
    """A name in double quotes for zsh or bash: the characters special inside them are escaped."""
    for ch in ("\\", '"', "$", "`"):
        name = name.replace(ch, "\\" + ch)
    return f'"{name}"'


def _retry(names: Sequence[str], model: str) -> str:
    return f"uv run zotwise summaries --concepts {' '.join(_quoted(n) for n in names)} --model {model}"


def status_lines(marks: Sequence[Refused]) -> List[str]:
    """`summaries status`: the marked concepts with their model, and for each model a retry command, on
    RETRY_MODEL unless that is the model they were refused on."""
    if not marks:
        return ["Refused on a model: none"]
    by_model: Dict[str, List[Refused]] = {}
    for m in marks:
        by_model.setdefault(m.model, []).append(m)
    lines = [f"Refused on a model: {len({m.concept_key for m in marks})} concepts"]
    for model, ms in sorted(by_model.items()):
        lines.append(f"  on {model}: {len(ms)}")
        lines += [f"    {m.canonical}  (marked {m.marked_at[:10]})" for m in sorted(ms, key=lambda m: m.canonical)]
        names = [m.canonical for m in sorted(ms, key=lambda m: m.canonical)]
        if model == RETRY_MODEL:
            lines.append(f"  retry with another model: {_retry(names, 'MODEL')}")
        else:
            lines.append(f"  retry: {_retry(names, RETRY_MODEL)}")
    return lines
