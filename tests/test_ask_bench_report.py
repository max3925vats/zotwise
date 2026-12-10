"""The PaperQA2 benchmark's report and blind pairs, over a fake PaperQA2 run and two small ask-library runs."""

import io
import json
import random
import sqlite3
from datetime import date

import pytest

from ask_eval_fakes import Script, cite_of
from ask_fakes import A, B, C
from bench_fakes import QUESTIONS, FakeRunner, library, session
from zotwise.ask.bench.blind import blind_command, paperqa_text, Refs
from zotwise.ask.bench.report import report_command
from zotwise.ask.bench.run import Options, run_bench
from zotwise.ask.eval_run import run_dir

M55, M5 = "claude-opus-5-5", "claude-opus-5"
ASK_BUILT = "2026-11-28T02:53:49+00:00"


def _pqa_script(q, m):
    if q.startswith("Q-one"):
        return session(m, answer="It binds (AAAA1111 pages 1-2).", contexts=[(A, "1-2", True), (B, "3-4", False)])
    if q.startswith("Q-two"):
        return session(m, answer="It grew (BBBB2222 pages 3-4, AAAA1111 pages 5-6).",
                       contexts=[(B, "3-4", True), (A, "5-6", True), (C, "1-1", False)])
    if q.startswith("Q-thirteen"):
        return session(m, refuse="answer")
    return session(m, answer="Something (CCCC3333 pages 2-2).", contexts=[(C, "2-2", True)])


def _ask_run(cfg, name, answers):
    """An ask eval run folder: `answers` maps a question id to (outcome, item key cited or None, cost)."""
    folder = run_dir(cfg, name)
    folder.mkdir(parents=True)
    (folder / "questions.yaml").write_text("version: 1\nquestions:\n" + QUESTIONS)
    records = []
    for qid, (outcome, key, cost) in answers.items():
        records.append({"id": qid, "outcome": outcome, "usage": {"total_cost_usd": cost}})
        if outcome != "ok":
            continue
        c = cite_of(cfg, key)
        text = f"The ask-library skill found that it binds {c}.\n\n*Trace: read 1 note with the paper tool.*"
        stream = Script(f"s{qid}").skill().tool("paper", {"item_key": key}, {"cite": c}).answer(text)
        (folder / f"{qid}.jsonl").write_text(stream.text())
        (folder / f"{qid}.md").write_text(text + "\n")
    (folder / "run.json").write_text(json.dumps({"name": name, "corpus_built_at": ASK_BUILT,
                                                 "questions": records}))


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    cfg = library(tmp_path, monkeypatch)
    rec_path = cfg.data_dir / "ask_eval" / "paperqa" / "index.json"
    rec = json.loads(rec_path.read_text())
    rec_path.write_text(json.dumps({**rec, "item_keys": [A, B], "left_out": [{"item_key": C, "reason": "x"}]}))
    conn = sqlite3.connect(cfg.corpus_db_path)
    conn.execute("UPDATE papers SET extracted_at = '2026-11-29T10:00:00Z' WHERE item_key = ?", (A,))
    conn.commit()
    conn.close()
    code = run_bench(cfg, Options(name="pqa-r", only="1,2,13"), io.StringIO(), run=FakeRunner(_pqa_script),
                     key=lambda: "k", today=lambda: date(2026, 11, 30))
    assert code == 0
    _ask_run(cfg, "askA", {1: ("ok", A, 0.9), 2: ("refused", None, 0.1), 13: ("refused", None, 0.2)})
    _ask_run(cfg, "askB", {2: ("ok", C, 1.1), 13: ("ok", B, 1.3)})
    return cfg


def test_report_checks_each_question_and_sets_ask_library_beside_it(cfg):
    out = io.StringIO()
    assert report_command(cfg, "pqa-r", "askA,askB", out) == 0
    text = (run_dir(cfg, "pqa-r") / "report.md").read_text()
    rows = {line.split("|")[1].strip(): line for line in text.splitlines() if line.startswith("| ")}
    q1 = [line for line in text.splitlines() if line.startswith("| 1 | value | ok |")][0]
    assert "| AAAA1111 | 1/1 |" in q1 and q1.rstrip().endswith("| 0 | n/a |")
    q2 = [line for line in text.splitlines() if line.startswith("| 2 | lineage | ok |")][0]
    assert "BBBB2222, AAAA1111 | 1/1 | 1/1 |" in q2          # must-cite group met through B; should-cite A found
    side2 = [line for line in text.splitlines() if line.startswith("| 2 | ok | 1/1 |")][0]
    assert "ok (askB) | 1/1 | CCCC3333 | $1.10 subscription |" in side2
    assert "refused on both" in rows["13"]
    assert ("Extracted after ask-library's corpus was built (ask-library could not cite them): 1 (AAAA1111); "
            "must-cite keys among them: AAAA1111") in text
    assert "Left out of the PaperQA2 index (PaperQA2 could not cite them): 1 (CCCC3333)" in text
    assert "- Refused on both: 1" in text and "- Left out: 17, 18" in text and "pass count out of 3" in text
    assert "Report: " in out.getvalue()


def test_blind_pairs_hide_the_tools_and_record_the_order(cfg):
    out = io.StringIO()
    assert blind_command(cfg, "pqa-r", "1,2", "askA,askB", out, rng=random.Random(7)) == 0
    folder = run_dir(cfg, "pqa-r") / "blind"
    pairs = (folder / "pairs.md").read_text()
    key = json.loads((folder / "key.json").read_text())
    expected = []
    rng = random.Random(7)
    for _ in (1, 2):
        order = ["ask-library", "paperqa2"]
        rng.shuffle(order)
        expected.append(order)
    assert [[key["pairs"][q]["A"], key["pairs"][q]["B"]] for q in ("1", "2")] == expected
    lowered = pairs.lower()
    for leak in ("obsidian://", "pages", "trace:", "ask-library", "paperqa", "paper-qa", "skill", " tool ",
                 "aaaa1111", "](", "references\n\n1. ("):
        assert leak not in lowered, leak
    assert "The [tool] found that it binds [1]." in pairs and "[tool] [tool]" not in pairs and "Smith, 2019. Ligand patches on invented surfaces." in pairs
    assert "Answer A" in pairs and "Answer B" in pairs and "Preference and why" in pairs
    assert blind_command(cfg, "pqa-r", "1,2", "askA,askB", io.StringIO()) == 1    # never overwritten


def test_blind_needs_an_answer_from_both_tools(cfg):
    out = io.StringIO()
    assert blind_command(cfg, "pqa-r", "13", "askA,askB", out) == 1
    assert "both tools need an answer" in out.getvalue()


def test_paperqa_citations_become_numbered_markers():
    refs = Refs(lambda s: s)
    text = paperqa_text("A (AAAA1111 pages 1-2, BBBB2222 pages 3-4) and B (AAAA1111 pages 7-8). C BBBB2222 page 9.",
                        refs)
    assert text == "A [1, 2] and B [1]. C [2]."
    assert refs.order == ["AAAA1111", "BBBB2222"]
