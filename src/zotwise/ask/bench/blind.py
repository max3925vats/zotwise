"""`zotwise ask bench paperqa blind --name N --pick 2,6,9,12,14`: answer pairs to read without knowing which
tool wrote which.

For each picked question: the question, then answers A and B, one from each tool in an order drawn at random
per pair. Both are made to look alike: ask-library's Obsidian links and PaperQA2's context citations both become
plain `[n]` markers numbered per answer, each answer ends with one reference list in one style (first author,
year, title), ask-library's trace line and PaperQA2's own reference list are dropped, and any word naming a tool
becomes `[tool]`. `blind/pairs.md` says nothing about which is which; `blind/key.json` does.
"""

import json
import random
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from ...config import Config
from ...console import alert, say
from ..common import Refusal, connect_ro
from ..eval_checks import _MD_LINK, note_path, trace_line
from ..eval_report import _key_of
from ..eval_run import run_dir
from ..eval_set import EvalSetError, load_questions, parse_only
from ..eval_store import QUESTIONS_COPY
from .report import ask_side

ASK, PQA = "ask-library", "paperqa2"
# Words that name a tool, in either answer.
_TOOL_WORDS = re.compile(r"\b(?:ask[- ]library|paper[- ]?qa\d*|skills?|tools?)\b", re.IGNORECASE)
# A PaperQA2 citation: an item key and its pages, alone or several in one parenthesis.
_PQA_CITE = re.compile(r"\b([A-Z0-9]{8}) pages? \d+(?:\s*-\s*\d+)?")
_PQA_GROUP = re.compile(r"\(((?:[A-Z0-9]{8} pages? \d+(?:\s*-\s*\d+)?(?:,\s*|;\s*|\s+and\s+)?)+)\)")
_TRACE = re.compile(r"^(?:\s|<\s*/?\s*(?:sub|small)\s*>|\*|_)*Trace:", re.IGNORECASE)


class Refs:
    """One answer's reference list: a number per cited source, in order of first citation."""

    def __init__(self, describe: Callable[[str], str]) -> None:
        self.describe = describe
        self.order: List[str] = []

    def marker(self, source: str) -> int:
        if source not in self.order:
            self.order.append(source)
        return self.order.index(source) + 1

    def lines(self) -> List[str]:
        return [f"[{n}] {self.describe(s)}" for n, s in enumerate(self.order, 1)]


def describer(cfg: Config) -> Callable[[str], str]:
    """`Surname, Year. Title.` for an item key, from the corpus; anything else (an outside link's label) as given."""
    rows: Dict[str, Tuple[str, Any, str]] = {}
    try:
        conn = connect_ro(cfg.corpus_db_path)
        try:
            firsts = {r["item_key"]: r["last_name"] for r in conn.execute(
                "SELECT item_key, last_name FROM authors WHERE position = (SELECT MIN(position) FROM authors a "
                "WHERE a.item_key = authors.item_key)")}
            for r in conn.execute("SELECT item_key, year, title FROM papers"):
                rows[r["item_key"]] = (firsts.get(r["item_key"]) or "Unknown", r["year"], r["title"] or "")
        finally:
            conn.close()
    except (Refusal, sqlite3.Error):
        pass

    def describe(source: str) -> str:
        if source in rows:
            who, year, title = rows[source]
            return f"{who}, {year or 'n.d.'}. {title}."
        return source.rstrip(".") + "."
    return describe


def hide_tool_words(text: str) -> str:
    """Each word naming a tool as `[tool]`, and a run of them (`ask-library skill`) as one."""
    return re.sub(r"\[tool\](?:\s+\[tool\])+", "[tool]", _TOOL_WORDS.sub("[tool]", text))


def ask_library_text(answer: str, key_of: Dict[str, str], refs: Refs) -> str:
    """Obsidian links to `[n]` (by the note's item key), other links to `[n]` by their label, trace lines
    dropped."""
    def link(m: re.Match) -> str:
        label, url = m.group(1), m.group(2)
        if url.startswith("obsidian://"):
            _vault, path = note_path(url)
            return f"[{refs.marker(key_of.get(path or '', label))}]"
        if url.startswith(("http://", "https://")):
            return f"[{refs.marker(label)}]"
        return m.group(0)
    kept = [line for line in answer.splitlines() if not (trace_line(line) or _TRACE.match(line))]
    return _MD_LINK.sub(link, "\n".join(kept)).strip()


def paperqa_text(answer: str, refs: Refs) -> str:
    """PaperQA2's `(KEY pages a-b, KEY2 pages c-d)` citations to `[1, 2]`; its reference list is not part of
    the answer text, so nothing else is dropped."""
    def group(m: re.Match) -> str:
        nums: List[int] = []
        for key in _PQA_CITE.findall(m.group(1)):
            n = refs.marker(key)
            if n not in nums:
                nums.append(n)
        return "[" + ", ".join(map(str, nums)) + "]"
    text = _PQA_GROUP.sub(group, answer)
    return _PQA_CITE.sub(lambda m: f"[{refs.marker(m.group(1))}]", text).strip()


def _pqa_answer(folder: Path, rec: Dict[str, Any]) -> Optional[str]:
    graded = rec.get("graded_file")
    if not graded:
        return None
    try:
        return str(json.loads((folder / (graded[:-3] + ".json")).read_text(encoding="utf-8")).get("answer") or "")
    except (OSError, ValueError):
        return None


def build_pairs(cfg: Config, name: str, pick: Sequence[int], against: Sequence[str],
                rng: random.Random) -> Tuple[str, Dict[str, Any]]:
    """The text of pairs.md and the key.

    Raises:
        EvalSetError: A picked question has no answer from one of the tools, or the run has no questions file.
    """
    folder = run_dir(cfg, name)
    run = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    questions = {q.id: q for q in load_questions(folder / QUESTIONS_COPY)}
    records = {r["id"]: r for r in run.get("questions", [])}
    ask, _built = ask_side(cfg, against)
    key_of, _ = _key_of(cfg)
    describe = describer(cfg)
    lines = ["# Blind answer pairs", "",
             "Each question has two answers, A and B, written by two different systems over the same papers. "
             "Under each pair, write which answer you prefer and why.", ""]
    key: Dict[str, Any] = {"run": name, "against": list(against), "pairs": {}}
    for qid in pick:
        q, rec, other = questions.get(qid), records.get(qid), ask.get(qid)
        pqa = _pqa_answer(folder, rec) if rec else None
        ask_file = run_dir(cfg, other.run) / f"{qid}.md" if other else None
        if q is None or rec is None or not pqa or other is None or other.outcome != "ok" or ask_file is None \
                or not ask_file.exists():
            raise EvalSetError(f"question {qid}: both tools need an answer to make a pair")
        texts: Dict[str, Tuple[str, List[str]]] = {}
        r1 = Refs(describe)
        texts[ASK] = (ask_library_text(ask_file.read_text(encoding="utf-8"), key_of, r1), r1.lines())
        r2 = Refs(describe)
        texts[PQA] = (paperqa_text(pqa, r2), r2.lines())
        order = [ASK, PQA]
        rng.shuffle(order)
        key["pairs"][str(qid)] = {"A": order[0], "B": order[1], "paperqa_file": rec.get("graded_file"),
                                  "ask_library_run": other.run}
        lines += [f"## Question {qid}", "", q.question.strip(), ""]
        for label, tool in zip("AB", order):
            body, refs = texts[tool]
            lines += [f"### Answer {label}", "", hide_tool_words(body), "", "References", ""]
            lines += [hide_tool_words(x) for x in refs] or ["(none)"]
            lines.append("")
        lines += ["### Preference and why", "", "", "---", ""]
    return "\n".join(lines), key


def blind_command(cfg: Config, name: str, pick: str, against: str, out: TextIO,
                  rng: Optional[random.Random] = None) -> int:
    folder = run_dir(cfg, name)
    if (folder / "blind" / "pairs.md").exists():
        alert(f"{folder / 'blind' / 'pairs.md'} exists and may hold written preferences: it is never "
              "overwritten", out)
        return 1
    try:
        ids = parse_only(pick) or []
        text, key = build_pairs(cfg, name, ids, [n for n in against.replace(" ", "").split(",") if n],
                                rng or random.SystemRandom())
    except FileNotFoundError:
        alert(f"{folder} has no run.json: no PaperQA2 run named {name}", out)
        return 1
    except EvalSetError as exc:
        alert(str(exc), out)
        return 1
    blind = folder / "blind"
    blind.mkdir(exist_ok=True)
    (blind / "pairs.md").write_text(text, encoding="utf-8")
    (blind / "key.json").write_text(json.dumps(key, indent=2) + "\n", encoding="utf-8")
    say(f"Blind pairs for {', '.join(map(str, ids))}: {blind / 'pairs.md'} (read this); the key is "
        f"{blind / 'key.json'} (do not open it until the preferences are written)", out)
    return 0
