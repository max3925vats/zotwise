"""A filled equation renders the normal block and the
provenance line, never the unlisted symbols; medium and low confidence extend it; other statuses keep the
null stub; the render fingerprint covers the store; the corpus database takes the fill with its source and
confidence. No test runs claude."""

import json
import sqlite3
from pathlib import Path

from zotwise.db.rows import _equations as db_equations
from zotwise.equations.store import Current, Fill, Provenance, connect, write_fill
from zotwise.ingest.render_step import fingerprint_for
from zotwise.render.head import _equations

from summaries_fakes import library

AT = "2026-11-01T10:00:00Z"
RECORD = {"source": {"extracted_at": AT}, "key_equations": [
    {"label": "(7)", "expression": None, "defines": "the kinetic rate",
     "symbols": [{"symbol": "k_{kin}", "meaning": "kinetic constant"}],
     "evidence_location": "p. 3; PDF p. 3; 2. Model"},
    {"label": "(8)", "expression": "a = b", "defines": "a", "symbols": [], "evidence_location": "PDF p. 3"}]}
EXPR = "k_{kin}\\frac{dq}{dt} = k_{eq}\\left(1 - \\frac{q}{q_{max}}\\right)^m c_p"


def _fill(status: str = "transcribed", confidence="high", note=None, extracted_at: str = AT, position: int = 1,
          expression=EXPR, unlisted=("c_p",)) -> Fill:
    return Fill("K1", position, extracted_at, status, "2026-11-22T08:00:00+00:00", "Eq. 7", 3, 150,
                expression if status == "transcribed" else None, confidence if status == "transcribed" else None,
                tuple(unlisted), note)


def _block(fill) -> str:
    current = Current({("K1", fill.position): fill})
    return _equations(RECORD, "K1", current.for_item("K1", AT)) or ""


def test_high_confidence_renders_the_normal_block_with_provenance():
    text = _block(_fill())
    assert ("### Eq. 7\n\n$$" + EXPR + "$$\n^eq-7\n\n**Defines:** the kinetic rate\n\n"
            "- $k_{kin}$: kinetic constant\n\n"
            "*Transcribed from the page image (PDF p. 3) by a later pass, 2026-11-22.*\n\n"
            "*p. 3; PDF p. 3; 2. Model*") in text
    assert "Expression not extracted" not in text and "not defined in the record" not in text


def test_medium_and_low_extend_the_provenance_line():
    assert ("*Transcribed from the page image (PDF p. 3) by a later pass, 2026-11-22. Uncertain: the subscript "
            "of q may be max or m.*") in _block(_fill(confidence="medium", note="the subscript of q may be max or m."))
    assert ("by a later pass, 2026-11-22. Low confidence, check against the PDF: where the bracket closes is "
            "guessed.*") in _block(_fill(confidence="low", note="where the bracket closes is guessed."))


def test_a_multiline_expression():
    text = _block(_fill(unlisted=(), expression="\\begin{aligned} a &= b \\\\\n c &= d \\end{aligned}"))
    assert "$$\\begin{aligned} a &= b \\\\ c &= d \\end{aligned}$$\n^eq-7" in text
    assert "not defined in the record" not in text


def test_other_statuses_a_stale_row_and_no_row_keep_the_stub():
    stub = _equations(RECORD, "K1", None) or ""
    assert "**Eq. 7.** Expression not extracted. Defines: the kinetic rate\n^eq-7" in stub
    for fill in (_fill("ambiguous", note="unclear"), _fill(extracted_at="2026-01-01T00:00:00Z")):
        assert _block(fill) == stub
    # An expression the extraction wrote always wins over a fill at that position.
    assert "$$a = b$$" in _block(_fill(position=2))


def test_corpus_rows_take_the_fill_with_source_and_confidence():
    rows = db_equations("K1", RECORD, Current({("K1", 1): _fill(confidence="medium", note="n")}))
    assert [(r[1], r[3], r[7], r[8]) for r in rows] == [(1, EXPR, "page_image", "medium"), (2, "a = b", "paper", None)]
    rows = db_equations("K1", RECORD, Current())
    assert [(r[3], r[7], r[8]) for r in rows] == [(None, None, None), ("a = b", "paper", None)]


def test_end_to_end_note_database_and_fingerprint(tmp_path: Path):
    from zotwise.summaries.report import render_after
    cfg, _, _ = library(tmp_path, ("K1",))
    path = next(cfg.out_dir.rglob("K1.json"))
    record = json.loads(path.read_text())
    record["key_equations"][0]["expression"] = None
    record["key_equations"][0]["evidence_location"] = "p. 2; PDF p. 2; Theory"
    path.write_text(json.dumps(record))
    at = record["source"]["extracted_at"]
    before = fingerprint_for(cfg, {"items": []}, None)
    conn = connect(cfg.equations_path)
    write_fill(conn, Fill("K1", 1, at, "transcribed", "", "Eq. 1", 2, 150, "x^2 + y", "high", ("y",), None),
               Provenance("r", "m", "high", "h"), when="2026-11-22T09:00:00+00:00")
    conn.commit()
    conn.close()
    assert fingerprint_for(cfg, {"items": []}, None) != before
    assert not render_after(cfg).get("failed")
    note = next(p for p in (cfg.vault_root / cfg.layout.paper_dir).rglob("*.md") if "zotero_key: K1" in p.read_text())
    text = note.read_text()
    assert "$$x^2 + y$$\n^eq-1" in text and "- $y$" not in text
    assert "*Transcribed from the page image (PDF p. 2) by a later pass, 2026-11-22.*" in text
    db = sqlite3.connect(cfg.corpus_db_path)
    row = db.execute("SELECT expression, expression_source, expression_confidence FROM equations "
                     "WHERE item_key = 'K1' AND position = 1").fetchone()
    other = db.execute("SELECT DISTINCT expression_source FROM equations WHERE position > 1").fetchall()
    db.close()
    assert row == ("x^2 + y", "page_image", "high") and other == [("paper",)]
