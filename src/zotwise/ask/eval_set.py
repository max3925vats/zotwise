"""The ask evaluation set: a questions file such as `ask_eval_v1.yaml`, read and checked.

It is never written here. Each question is sent exactly as written; `follows` names the
question whose conversation a follow-up continues, `must_cite` groups of item keys (one key from every group must
be cited), `should_cite` keys that earn credit, `premise: partial` and `design_only` how the report lists it.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

_KEY = re.compile(r"^[A-Z0-9]{8}$")


class EvalSetError(Exception):
    """The questions file is missing, unreadable or malformed, or `--only` names a question it lacks."""


@dataclass(frozen=True)
class Question:
    id: int
    type: str
    question: str
    follows: Optional[int] = None
    must_cite: Tuple[Tuple[str, ...], ...] = ()
    should_cite: Tuple[str, ...] = ()
    premise: Optional[str] = None
    design_only: bool = False


def _keys(value: Any, where: str) -> Tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(k, str) and _KEY.match(k) for k in value):
        raise EvalSetError(f"{where}: must be a list of Zotero item keys")
    return tuple(value)


def _question(raw: Any, n: int) -> Question:
    if not isinstance(raw, dict):
        raise EvalSetError(f"question {n}: not a mapping")
    qid, text = raw.get("id"), raw.get("question")
    if not isinstance(qid, int) or isinstance(qid, bool):
        raise EvalSetError(f"question {n}: id must be a number")
    if not isinstance(text, str) or not text.strip():
        raise EvalSetError(f"question {qid}: question text missing")
    groups = raw.get("must_cite") or []
    if not isinstance(groups, list):
        raise EvalSetError(f"question {qid}: must_cite must be a list of groups")
    follows = raw.get("follows")
    if follows is not None and (not isinstance(follows, int) or isinstance(follows, bool)):
        raise EvalSetError(f"question {qid}: follows must be a question id")
    return Question(id=qid, type=str(raw.get("type") or ""), question=text, follows=follows,
                    must_cite=tuple(_keys(g, f"question {qid} must_cite") for g in groups),
                    should_cite=_keys(raw.get("should_cite"), f"question {qid} should_cite"),
                    premise=raw.get("premise") if isinstance(raw.get("premise"), str) else None,
                    design_only=bool(raw.get("design_only")))


def load_questions(path: Path) -> List[Question]:
    """The questions in file order.

    Raises:
        EvalSetError: When the file cannot be read, ids repeat, or a follow-up names an unknown or later question.
    """
    try:
        raw = YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise EvalSetError(f"{path} not found") from None
    except (OSError, UnicodeDecodeError, YAMLError) as exc:
        raise EvalSetError(f"{path} unreadable: {exc}") from None
    items = raw.get("questions") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not items:
        raise EvalSetError(f"{path}: no `questions` list")
    out = [_question(q, n) for n, q in enumerate(items, 1)]
    seen: Dict[int, int] = {}
    for i, q in enumerate(out):
        if q.id in seen:
            raise EvalSetError(f"{path}: question id {q.id} appears twice")
        if q.follows is not None and q.follows not in seen:
            raise EvalSetError(f"{path}: question {q.id} follows {q.follows}, which is not an earlier question")
        seen[q.id] = i
    return out


def parse_only(text: Optional[str]) -> Optional[List[int]]:
    """`--only 1,2,19` as ids; None when not given."""
    if text is None:
        return None
    try:
        ids = [int(p) for p in text.replace(" ", "").split(",") if p]
    except ValueError:
        raise EvalSetError(f"--only {text!r}: give question ids separated by commas, such as 1,2,19") from None
    if not ids:
        raise EvalSetError("--only names no question")
    return ids


def select(questions: Sequence[Question], only: Optional[Sequence[int]]) -> Tuple[List[Question], List[int]]:
    """The questions to run, in file order, and the ids added because a chosen follow-up needs them (a follow-up
    resumes its first question's session, so that question runs again in this run).

    Raises:
        EvalSetError: When `only` names an id the file lacks.
    """
    if only is None:
        return list(questions), []
    by_id = {q.id: q for q in questions}
    missing = [i for i in only if i not in by_id]
    if missing:
        raise EvalSetError(f"--only: no question {', '.join(map(str, missing))} in the questions file")
    chosen = set(only)
    added: List[int] = []
    for i in list(only):
        q = by_id[i]
        while q.follows is not None:
            if q.follows not in chosen:
                chosen.add(q.follows)
                added.append(q.follows)
            q = by_id[q.follows]
    return [q for q in questions if q.id in chosen], sorted(added)


def run_order(questions: Sequence[Question]) -> Tuple[List[Question], Dict[int, List[Question]]]:
    """The questions that start fresh sessions, in file order, and each question's follow-ups (run only after it
    ends well, in its folder)."""
    firsts = [q for q in questions if q.follows is None]
    after: Dict[int, List[Question]] = {}
    for q in questions:
        if q.follows is not None:
            after.setdefault(q.follows, []).append(q)
    return firsts, after
