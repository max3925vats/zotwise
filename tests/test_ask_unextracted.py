"""`unextracted` by metadata only, and `pdf_pages` for extracted papers only."""

import asyncio
import json

import pytest

from ask_fakes import A, B, C, E, F, G, H, U, build
from zotwise.ask import pdf
from zotwise.ask.common import Refusal
from zotwise.ask.server import build_server
from zotwise.ask.unextracted import MAX_HITS, unextracted


@pytest.fixture
def cfg(tmp_path):
    return build(tmp_path)


def _inventory(cfg):
    path = cfg.zotero_out_dir / "inventory.json"
    return path, json.loads(path.read_text())


def test_finds_eligible_unextracted_items_by_title_abstract_and_tag(cfg):
    out = unextracted(cfg, "arginine")
    assert sorted(h["item_key"] for h in out["hits"]) == [E, F]   # E by its abstract, F by its title
    hit = next(h for h in out["hits"] if h["item_key"] == E)
    assert hit == {"item_key": E, "title": "Elution of antibodies from Capto MMC", "year": 2020,
                   "first_author": "AuthorE", "snippet": hit["snippet"]}
    assert "[Arginine]" in hit["snippet"] and "cite" not in hit
    assert out["command"] == f"uv run zotwise ingest --items {' '.join(h['item_key'] for h in out['hits'])}"
    assert [h["item_key"] for h in unextracted(cfg, '"protein A"')["hits"]] == [F]   # a tag


def test_extracted_and_ineligible_items_never_appear(cfg):
    # A matches by its abstract but is extracted; B and C are extracted (ok, model mismatch); G is a book
    # without the extract tag, H has no PDF, U has no PDF and only a failed extraction.
    seen = {h["item_key"] for q in ("arginine", "ligand OR hydrophobic OR solvation OR neighbour OR handbook OR file")
            for h in unextracted(cfg, q)["hits"]}
    assert seen == {E, F} and not seen & {A, B, C, G, H, U}


def test_no_hits_has_no_command_and_empty_text_is_refused(cfg):
    out = unextracted(cfg, "chromatofocusing")
    assert out["hits"] == [] and out["command"] is None
    with pytest.raises(Refusal, match="empty"):
        unextracted(cfg, "  ")


def test_punctuation_falls_back_to_words(cfg):
    assert {h["item_key"] for h in unextracted(cfg, "arginine (elution")["hits"]} == {E}


def test_inventory_without_abstracts_says_so(cfg):
    path, inv = _inventory(cfg)
    for item in inv["items"]:
        item.pop("abstract", None)
    path.write_text(json.dumps(inv))
    out = unextracted(cfg, "arginine")
    assert [h["item_key"] for h in out["hits"]] == [F]
    assert any("no abstracts yet" in n for n in out["notes"])


def test_no_candidates_says_nothing_is_waiting_not_no_abstracts(cfg):
    # Only the extracted and ineligible items left: every candidate gone, the abstracts still in the inventory.
    path, inv = _inventory(cfg)
    inv["items"] = [i for i in inv["items"] if i["item_key"] not in (E, F)]
    path.write_text(json.dumps(inv))
    out = unextracted(cfg, "arginine")
    assert out["candidates"] == 0 and out["hits"] == []
    assert "no library item is waiting to be extracted" in out["notes"]
    assert not any("no abstracts" in n for n in out["notes"])


def test_candidates_present_has_no_nothing_waiting_note(cfg):
    out = unextracted(cfg, "arginine")
    assert out["candidates"] > 0
    assert not any("waiting" in n or "no abstracts" in n for n in out["notes"])


def test_cut_at_20_hits(cfg):
    path, inv = _inventory(cfg)
    pdf_ = inv["items"][0]["attachments"][0]
    for n in range(MAX_HITS + 3):
        key = f"K{n:07d}"
        inv["items"].append({"item_key": key, "title": f"Arginine study {n}", "year": 2000, "item_type": "report",
                             "tags": [], "attachments": [{**pdf_, "attachment_key": f"Q{n:07d}",
                                                              "sha256": f"{n:064x}",
                                                              "sha256_read": f"{n:064x}"}]})
    path.write_text(json.dumps(inv))
    out = unextracted(cfg, "arginine")
    assert out["hit_count"] == MAX_HITS and out["truncated"]


def test_missing_inventory_is_refused(cfg):
    (cfg.zotero_out_dir / "inventory.json").unlink()
    with pytest.raises(Refusal, match="inventory"):
        unextracted(cfg, "arginine")


def test_pdf_pages_refuses_an_unextracted_item(cfg):
    with pytest.raises(Refusal, match=rf"{E} is not extracted.*unextracted\(text\).*ingest --items {E}"):
        pdf.pdf_pages(cfg, E, "1")


def test_pdf_pages_refuses_an_item_with_only_a_failed_extraction(cfg):
    with pytest.raises(Refusal, match="not extracted"):
        pdf.pdf_pages(cfg, U, "1")


def test_pdf_pages_refuses_everything_without_a_state_database(cfg):
    cfg.state_path.unlink()
    with pytest.raises(Refusal, match="not extracted"):
        pdf.pdf_pages(cfg, A, "1")


def test_server_tool_runs_unextracted(cfg):
    result = asyncio.run(build_server(cfg).call_tool("unextracted", {"text": "arginine"}))
    assert E in json.dumps(result.model_dump()) and "ingest --items" in json.dumps(result.model_dump())
