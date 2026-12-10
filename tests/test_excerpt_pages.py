"""`api-mixed` may cite `PDF p. N` as the N-th page of the attached excerpt. A record that reads
that way is mapped to paper pages when the reply is written, and in the report for records written before."""

import json
from pathlib import Path

from zotwise.checks.quotes import cited_pages, cites_excerpt_positions, map_excerpt_pages, map_record_pages
from zotwise.experiment.alternatives import map_excerpt_records
from zotwise.experiment.api_reply import EXCERPT, PAPER, classify_reply
from zotwise.ingest.extract import OK, Outcome

from ingest_fakes import FIXTURE_060, MODEL

ATTACHED = [5, 6, 7, 9]


def test_positions_become_paper_pages():
    assert map_excerpt_pages("p. 5; PDF p. 1; Results; Fig. 1", ATTACHED) == ("p. 5; PDF p. 5; Results; Fig. 1", [])
    # a range over a gap in the excerpt is split into its runs of paper pages
    assert map_excerpt_pages("PDF pp. 2-4", ATTACHED) == ("PDF pp. 6-7, PDF p. 9", [])
    assert map_excerpt_pages("PDF pp. 1-2", ATTACHED)[0] == "PDF pp. 5-6"


def test_a_position_outside_the_excerpt_cites_no_page():
    got, outside = map_excerpt_pages("p. 12; PDF p. 8; Discussion", ATTACHED)
    assert got == "p. 12; excerpt p. 8; Discussion" and outside == [8]
    assert cited_pages(got) == []            # so the checks search the whole PDF for this row
    got, outside = map_excerpt_pages("PDF pp. 4-5", ATTACHED)
    assert got == "PDF p. 9" and outside == [5]


def test_record_mapping_leaves_source_and_input_alone():
    record = {"source": {"path": "PDF p. 1 is not a citation here"},
              "quantitative_results": [{"evidence_location": "PDF p. 2"}, {"evidence_location": "Table 1"}],
              "key_parameters_evidence": "PDF p. 4"}
    got, changes = map_record_pages(record, ATTACHED)
    assert got["source"] == record["source"] and record["quantitative_results"][0]["evidence_location"] == "PDF p. 2"
    assert got["quantitative_results"][0]["evidence_location"] == "PDF p. 6"
    assert got["key_parameters_evidence"] == "PDF p. 9"
    assert [c["field"] for c in changes] == ["quantitative_results[0].evidence_location", "key_parameters_evidence"]


def _cites(*locations):
    return {"source": {}, "quantitative_results": [{"evidence_location": x} for x in locations]}


def test_which_records_read_as_excerpt_positions():
    # alt58's five papers: TEST0027 cites 1-4 of a 5-page excerpt of pages 5-9; the rest cite paper pages
    assert cites_excerpt_positions(_cites("PDF p. 1", "PDF p. 5"), [5, 6, 7, 8, 9])
    assert not cites_excerpt_positions(_cites("PDF p. 16", "PDF p. 41"), list(range(6, 33)))   # past the excerpt
    assert not cites_excerpt_positions(_cites("PDF p. 3"), [2, 3])                          # past the excerpt
    assert not cites_excerpt_positions(_cites("PDF p. 2"), [2, 3])                          # only attached pages
    assert not cites_excerpt_positions(_cites("Results"), [2, 3])                           # nothing cited


def _message(record):
    return {"model": MODEL, "stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(record)}],
            "usage": {"input_tokens": 1, "output_tokens": 1}}


def test_the_stored_json_cites_paper_pages_and_the_log_keeps_the_original(tmp_path: Path):
    record = json.loads(FIXTURE_060.read_text())
    record["source"]["item_key"], record["source"]["pdf_sha256"] = "K1", "a" * 64
    for row in record["quantitative_results"]:
        row["evidence_location"] = "p. 6; PDF p. 2; Results"
    record["quantitative_results"][0]["evidence_location"] = "p. 5; PDF p. 1; Results"
    final, log = tmp_path / "out" / "K1.1.json", tmp_path / "out" / "K1.1.log"
    o = Outcome(item_key="K1", outcome="failed")
    classify_reply("K1", MODEL, "a" * 64, _message(record), tmp_path / "tmp", final, log, o, True, ATTACHED)
    assert o.outcome == OK, o.reason
    stored = json.loads(final.read_text())
    assert stored["quantitative_results"][0]["evidence_location"] == "p. 5; PDF p. 5; Results"
    lines = log.read_text().splitlines()
    assert "p. 5; PDF p. 1; Results" in lines[0]
    mapped = json.loads(lines[1])["pages_mapped"]
    assert mapped["pages_attached"] == ATTACHED and mapped["reading"] == EXCERPT
    assert {"field": "quantitative_results[0].evidence_location", "from": "p. 5; PDF p. 1; Results",
            "to": "p. 5; PDF p. 5; Results"} in mapped["changes"]


def test_a_record_citing_paper_pages_is_stored_as_written(tmp_path: Path):
    record = json.loads(FIXTURE_060.read_text())
    record["source"]["item_key"], record["source"]["pdf_sha256"] = "K1", "a" * 64
    for row in record["quantitative_results"]:
        row["evidence_location"] = "p. 12; PDF p. 12; Results"
    final, log = tmp_path / "out" / "K1.1.json", tmp_path / "out" / "K1.1.log"
    o = Outcome(item_key="K1", outcome="failed")
    classify_reply("K1", MODEL, "a" * 64, _message(record), tmp_path / "tmp", final, log, o, True, ATTACHED)
    assert json.loads(final.read_text())["quantitative_results"][0]["evidence_location"] == "p. 12; PDF p. 12; Results"
    assert json.loads(log.read_text().splitlines()[1])["pages_mapped"] == {
        "pages_attached": ATTACHED, "reading": PAPER, "changes": []}


def test_the_report_maps_only_records_written_before_58c():
    old = {"quantitative_results": [{"evidence_location": "PDF p. 1"}]}
    new = {"quantitative_results": [{"evidence_location": "PDF p. 1"}]}
    paper = {"quantitative_results": [{"evidence_location": "PDF p. 9"}]}
    records = {"a": {"K1": old, "K2": new, "K3": paper}, "b": {"K1": dict(old)}}
    rows = {("a", "K1"): {"input": "api-mixed", "pages_attached": ATTACHED},
            ("a", "K2"): {"input": "api-mixed", "pages_attached": ATTACHED, "pages_mapped": True},
            ("a", "K3"): {"input": "api-mixed", "pages_attached": ATTACHED},
            ("b", "K1"): {"input": "api-md"}}
    map_excerpt_records(records, rows)
    assert records["a"]["K1"]["quantitative_results"][0]["evidence_location"] == "PDF p. 5"
    assert records["a"]["K2"]["quantitative_results"][0]["evidence_location"] == "PDF p. 1"
    assert records["a"]["K3"]["quantitative_results"][0]["evidence_location"] == "PDF p. 9"
    assert records["b"]["K1"]["quantitative_results"][0]["evidence_location"] == "PDF p. 1"
