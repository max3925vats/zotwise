"""The weekly note's Read order and its passed-over section."""

import json
from dataclasses import replace
from datetime import date

from zotwise.discovery.note import GROUP_OVER, LAST_NOTE_AT, write_note
from zotwise.discovery.store import state_value

from sunday_fakes import HIC, add, config, store

DAY = date(2026, 11, 22)
COUNTS = {"window": ["2026-11-08", "2026-11-22"], "scored": 40, "total": {"above_bar": 12}, "feeds": {}}
PASSED = "## Highest-scored papers triage passed over"


def _write(cfg, conn):
    return write_note(cfg, conn, "discovery-20261122T060000Z", DAY, COUNTS, 5)


def _cites(conn, cid, n):
    conn.execute("UPDATE candidates SET library_cites = ? WHERE cand_id = ?", (n, cid))
    conn.commit()


def _order(text, section_end):
    part = text.split("## Read", 1)[1].split(section_end, 1)[0]
    return [line.split("**")[1] for line in part.splitlines() if line.startswith("- [ ] ")]


def test_read_is_ordered_by_hubs_then_library_cites_then_score(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    add(conn, "One hub high score", doi="10.9/a", score=0.99)
    add(conn, "Two hubs", doi="10.9/b", score=0.5, hubs=(HIC, "Ion exchange"))
    _cites(conn, add(conn, "One hub many cites", doi="10.9/c", score=0.6), 7)
    add(conn, "No hub", doi="10.9/d", score=0.999, hubs=())
    add(conn, "One hub low score", doi="10.9/e", score=0.7)
    text = _write(cfg, conn).path.read_text()
    assert _order(text, "## Preprints") == ["Two hubs", "One hub many cites", "One hub high score",
                                            "One hub low score", "No hub"]


def test_inside_hub_groups_the_read_order_holds(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    for i in range(GROUP_OVER):
        add(conn, f"Filler {i}", doi=f"10.9/f{i}", score=0.9 - i * 0.01, hubs=("Ion exchange",))
    add(conn, "HIC high score", doi="10.9/h1", score=0.95)
    _cites(conn, add(conn, "HIC cited", doi="10.9/h2", score=0.4), 3)
    text = _write(cfg, conn).path.read_text()
    hic = text.split(f"### {HIC}", 1)[1].split("###", 1)[0]
    assert hic.index("HIC cited") < hic.index("HIC high score")


def test_passed_over_papers_in_a_collapsed_callout_and_recorded_as_shown(tmp_path):
    cfg = replace(config(tmp_path), discovery_note_top_not=2)
    conn = store(cfg)
    add(conn, "A read one", doi="10.9/r")
    low = add(conn, "Passed low", doi="10.9/n1", verdict="not", score=0.3, reason="Off topic")
    high = add(conn, "Passed high", doi="10.9/n2", verdict="not", score=0.8, reason="Off topic")
    add(conn, "Passed old adjacent", doi="10.9/n3", verdict="adjacent", score=0.5, reason="Near")
    res = _write(cfg, conn)
    text = res.path.read_text()
    tail = text.split(PASSED, 1)[1].split("## This run", 1)[0]
    assert tail.startswith("\n\n> [!note]- 2 papers triage judged not worth reading, highest score first\n"
                           f"> - [ ] **Passed high** (J Chromatogr A, 2026). Lee et al. [doi.org/10.9/n2]"
                           f"(https://doi.org/10.9/n2) <!-- cand_id: {high} -->\n>   Why: Off topic.")
    assert "Passed old adjacent" in tail and "Passed low" not in text
    assert text.index(PASSED) < text.index("## This run")
    assert "shown 1." in text                       # the footer counts the main sections only
    rows = {r[0]: r[1] for r in conn.execute("SELECT cand_id, section FROM shown")}
    assert rows[high] == "top_not" and low not in rows
    assert res.counts["top_not"] == 2 and state_value(conn, LAST_NOTE_AT) is not None


def test_only_papers_triaged_since_the_last_note(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    add(conn, "Before the note", doi="10.9/b", verdict="not")
    _write(cfg, conn)
    # Triaged before the last note was written, never shown: not picked up later.
    add(conn, "Triaged earlier", doi="10.9/e", verdict="not")
    later = add(conn, "Triaged later", doi="10.9/l", verdict=None)
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict, reason, hubs, time) VALUES (?,?,?,?,?,?)",
                 (later, "h1", "not", "no", json.dumps([]), "2099-01-01T00:00:00+00:00"))
    conn.commit()
    text = _write(cfg, conn).path.read_text()
    tail = text.split(PASSED, 1)[1]
    assert "Triaged later" in tail and "Triaged earlier" not in text and "Before the note" not in text


def test_zero_hides_the_section(tmp_path):
    cfg = replace(config(tmp_path), discovery_note_top_not=0)
    conn = store(cfg)
    add(conn, "Passed", doi="10.9/n", verdict="not")
    text = _write(cfg, conn).path.read_text()
    assert PASSED not in text and "Passed" not in text
