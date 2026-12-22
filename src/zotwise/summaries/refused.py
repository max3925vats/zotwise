"""Concepts refused on a model.

When a session is refused, every concept of its batch is marked refused on that model in summaries.sqlite. A run
on that model that does not name concepts (plain, or `--all`) leaves them out and lists them as skipped; they
stay due. `--concepts NAME ...` runs a named concept whatever its marks. One stored ok result clears the
concept's marks. So an unattended run never resends a refused batch again and again.
"""

from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

from ..refusal_fallback import Model, next_model
from .due import Due
from .library import Library
from .store import Refused, read_refused

__all__ = ["RETRY_MODEL", "held_back", "marks_in_library", "retry_model", "status_lines"]

# The model status suggests for refused concepts when no refusal fallback model is configured: the older model that
# answered what newer ones refused. Only status's suggested command uses it; nothing runs on it by itself.
RETRY_MODEL = "claude-opus-5"


def retry_model(models: Sequence[Model], refused_on: Set[str]) -> str:
    """The model status suggests for a concept refused on `refused_on`: the first of `models`
    (`summary_refusal_models`, what a run would fall back to on its own) that has not refused it, else the last one;
    RETRY_MODEL with no list."""
    if not models:
        return RETRY_MODEL
    return (next_model(models, skip=lambda m: m[0] in refused_on) or models[-1])[0]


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


def status_lines(marks: Sequence[Refused], models: Sequence[Model] = (),
                 every: Optional[Sequence[Refused]] = None) -> List[str]:
    """`summaries status`: the marked concepts with their model, and for each model the retry commands, one per model
    to retry on (retry_model over `models`, the fallback list). With no list a concept refused on RETRY_MODEL itself
    gets a command with the model left open. `every`: all the store's marks when `marks` is a part of them (the
    weekly note's), so a model that refused a concept in an earlier run is not suggested."""
    if not marks:
        return ["Refused on a model: none"]
    refused_on: Dict[str, Set[str]] = {}
    for m in [*marks, *(every or ())]:
        refused_on.setdefault(m.concept_key, set()).add(m.model)
    by_model: Dict[str, List[Refused]] = {}
    for m in marks:
        by_model.setdefault(m.model, []).append(m)
    lines = [f"Refused on a model: {len({m.concept_key for m in marks})} concepts"]
    for model, ms in sorted(by_model.items()):
        ms = sorted(ms, key=lambda m: m.canonical)
        lines.append(f"  on {model}: {len(ms)}")
        lines += [f"    {m.canonical}  (marked {m.marked_at[:10]})" for m in ms]
        by_retry: Dict[str, List[str]] = {}
        for m in ms:
            by_retry.setdefault(retry_model(models, refused_on[m.concept_key]), []).append(m.canonical)
        for retry, names in by_retry.items():
            if not models and model == retry:
                lines.append(f"  retry with another model: {_retry(names, 'MODEL')}")
            else:
                lines.append(f"  retry: {_retry(names, retry)}")
    return lines
