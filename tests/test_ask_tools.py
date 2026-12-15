"""The ask tools `outside_citations`, `pdf_pages`, `save_answer`, the server and its config."""

import asyncio
import json
import os
import sqlite3
from dataclasses import replace
from datetime import date
from pathlib import PurePosixPath

import pytest
# Imported at collection, before the conftest guard replaces subprocess.Popen: the SDK annotates with it.
from mcp.server.mcpserver.exceptions import ToolError

from ask_fakes import A, B, C, FakeWorks, build
from zotwise.ask import answers, outside, pdf
from zotwise.ask.command import desktop_config, mcp_main
from zotwise.ask.common import Refusal
from zotwise.ask.server import build_server, call
from zotwise.config import REPO_ROOT, ConfigError, load_config

DAY = date(2026, 10, 23)


@pytest.fixture
def cfg(tmp_path):
    return build(tmp_path)


# outside_citations

def _outside(cfg, keys, fake):
    return outside.outside_citations(cfg, keys, client_factory=lambda mailto: fake)


def test_outside_ranks_by_citing_papers_and_names_them(cfg):
    fake = FakeWorks({"W1": ("Shared classic", 1990, "10.9/one"), "W2": ("Second", 2001, None),
                      "W3": ("Third", 2010, "10.9/three")})
    out = _outside(cfg, [A, B, C], fake)
    # WB is a library item (B's OpenAlex id), so it is never outside; W1 is cited by all three.
    assert [(w["openalex_id"], w["cited_by_count"]) for w in out["works"]] == [("W1", 3), ("W2", 2), ("W3", 1),
                                                                             ("WLIB", 1)]
    assert out["works"][0] == {"openalex_id": "W1", "title": "Shared classic", "year": 1990, "doi": "10.9/one",
                               "cited_by_count": 3, "cited_by": [A, B, C], "found_in_openalex": True}
    assert out["works"][3]["found_in_openalex"] is False and out["works"][3]["title"] is None
    assert "not in the library" in out["label"]


def test_outside_fetches_each_work_once(cfg):
    fake = FakeWorks({"W1": ("Shared classic", 1990, None)})
    _outside(cfg, [A], fake)
    assert len(fake.calls) == 1 and fake.calls[0]["filter"].startswith("openalex:")
    _outside(cfg, [A, B], fake)
    assert len(fake.calls) == 1    # every work cached, the not-found ones included
    conn = sqlite3.connect(cfg.refs_dir / outside.WORKS_NAME)
    assert conn.execute("SELECT count(*), sum(found) FROM works").fetchone() == (4, 1)
    conn.close()


def test_outside_drops_a_work_whose_doi_is_in_the_library(cfg):
    fake = FakeWorks({"W1": ("Shared classic", 1990, None), "W3": ("Really B", 2015, "10.1/B")})
    assert "W3" not in [w["openalex_id"] for w in _outside(cfg, [A], fake)["works"]]


def test_outside_total_leaves_out_works_dropped_as_in_the_library_by_doi(cfg):
    fake = FakeWorks({"W1": ("Shared classic", 1990, None), "W3": ("Really B", 2015, "10.1/B")})
    out = _outside(cfg, [A], fake)
    # Every work left is listed, so nothing was cut, and the total counts only works outside the library.
    assert out["outside_works_total"] == len(out["works"]) and not out["truncated"]


def test_outside_failed_fetch_caches_nothing_and_says_so(cfg):
    fake = FakeWorks({"W1": ("Shared classic", 1990, None)})
    fake.down = True
    out = _outside(cfg, [A], fake)
    assert out["works"][0]["title"] is None and "could not be reached" in out["notes"][0]
    fake.down = False
    assert _outside(cfg, [A], fake)["works"][0]["title"] == "Shared classic"


def test_outside_caps_at_25(cfg):
    conn = sqlite3.connect(cfg.refs_dir / "openalex_cache.sqlite")
    conn.execute("UPDATE works SET referenced_works = ? WHERE item_key = ?",
                 (json.dumps([f"W{i:03d}" for i in range(40)]), A))
    conn.commit()
    conn.close()
    out = _outside(cfg, [A], FakeWorks())
    assert len(out["works"]) == outside.OUTSIDE_MAX and out["truncated"] and out["outside_works_total"] == 40


def test_outside_notes_papers_without_a_list_and_refuses_no_keys(cfg):
    out = _outside(cfg, ["UUUU9999", "ZZZZ0000"], FakeWorks())
    assert out["works"] == [] and "UUUU9999, ZZZZ0000" in out["notes"][0]
    with pytest.raises(Refusal, match="at least one"):
        _outside(cfg, [], FakeWorks())


def test_outside_sends_the_openalex_key_not_the_mailto(cfg):
    """OpenAlex gets the API key (as a header, in the client), never the email."""
    seen = []
    outside.outside_citations(replace(cfg, crossref_mailto="me@example.com", openalex_api_key="KEY"), [B],
                              client_factory=lambda k: seen.append(k) or FakeWorks())
    assert seen == ["KEY"]


# pdf_pages

@pytest.mark.parametrize("spec, pages", [("2", [2]), ("1-3", [1, 2, 3]), ("3, 1", [3, 1]), ("1-2,2", [1, 2])])
def test_parse_pages(spec, pages):
    assert pdf.parse_pages(spec) == pages


@pytest.mark.parametrize("spec", ["", "a", "0", "3-1", "1-6", "1,2,3,4,5,6", "1-3, 5-7"])
def test_parse_pages_refusals(spec):
    with pytest.raises(Refusal):
        pdf.parse_pages(spec)


def test_pdf_pages_returns_text_with_page_numbers(cfg):
    out = pdf.pdf_pages(cfg, A, "2-3")
    assert out["page_count"] == 3
    assert [(p["page"], p["text"].strip()) for p in out["pages"]] == [(2, "Second page text"), (3, "Third page text")]


def test_pdf_pages_beyond_the_end_says_so(cfg):
    out = pdf.pdf_pages(cfg, A, "3-4")
    assert [p["page"] for p in out["pages"]] == [3] and "not there: 4" in out["note"]


def test_pdf_pages_repairs_a_mime_wrapped_copy_and_never_touches_storage(tmp_path):
    cfg = build(tmp_path, mime_wrapped=True)
    stored = tmp_path / "Zotero" / "storage" / "PDFATT01" / "paper.pdf"
    before, mtime = stored.read_bytes(), stored.stat().st_mtime_ns
    assert pdf.pdf_pages(cfg, A, "1")["pages"][0]["text"].strip() == "First page text"
    assert stored.read_bytes() == before and stored.stat().st_mtime_ns == mtime
    assert sorted(p.name for p in stored.parent.iterdir()) == ["paper.pdf"]


def test_pdf_pages_through_the_server_come_in_parts_under_the_size_limit(cfg, monkeypatch):
    from zotwise.ask import parts
    # Five dense pages (or a page with duplicated text layers) can pass the client's result size limit.
    big = [{"page": p, "text": ("Dense line of page text.\n" * 1200)} for p in (1, 2, 3)]
    monkeypatch.setattr(pdf, "pdf_pages", lambda c, key, pages: {
        "item_key": A, "page_count": 3, "pages": big, "note": None, "cite_as": "(Surname Year, p. N)"})
    server = build_server(cfg)

    def text(part):
        return asyncio.run(server.call_tool("pdf_pages", {"item_key": A, "pages": "1-3", "part": part})).content[0].text
    one = text(1)
    assert one.startswith(f"item_key: {A}\npage_count: 3\n") and "## PDF page 1" in one
    total = int(one.rsplit("part 1 of ", 1)[1].split(";", 1)[0])
    assert total >= 2 and f'call pdf_pages("{A}", "1-3", part=2)' in one
    texts = [one] + [text(n) for n in range(2, total + 1)]
    assert all(len(t[: t.rindex("\npart ")]) <= parts.ASK_RESULT_CHARS for t in texts)
    assert sum(t.count("Dense line") for t in texts) == 3600


@pytest.mark.parametrize("key, reason", [(B, "no PDF"), (C, "has 2 PDFs"), ("ZZZZ0000", "not in the Zotero")])
def test_pdf_pages_refusals(cfg, key, reason):
    with pytest.raises(Refusal, match=reason):
        pdf.pdf_pages(cfg, key, "1")


# save_answer

def test_save_answer_writes_one_note_with_frontmatter(cfg):
    out = answers.save_answer(cfg, "Ligand clusters: what drives them?", "The answer.\n", "Why do ligands cluster?",
                              today=DAY)
    assert out["saved"] == "Literature/Answers/2026-10-23 Ligand clusters what drives them.md"
    text = (cfg.vault_root / out["saved"]).read_text()
    assert text.startswith('---\ntype: answer\ndate: 2026-10-23\ntitle: "Ligand clusters: what drives them?"\n'
                           'question: "Why do ligands cluster?"\n---\n\nThe answer.\n')
    assert out["obsidian_link"].startswith("obsidian://open?vault=Test%27s%20Vault&file=Literature%2FAnswers")


def test_save_answer_never_overwrites(cfg):
    first = answers.save_answer(cfg, "Same", "one", "q", today=DAY)["saved"]
    second = answers.save_answer(cfg, "Same", "two", "q", today=DAY)["saved"]
    third = answers.save_answer(cfg, "Same", "three", "q", today=DAY)["saved"]
    assert (first, second, third) == ("Literature/Answers/2026-10-23 Same.md", "Literature/Answers/2026-10-23 Same (2).md",
                                      "Literature/Answers/2026-10-23 Same (3).md")
    assert (cfg.vault_root / first).read_text().endswith("one\n")


def test_save_answer_title_cannot_build_a_path(cfg):
    out = answers.save_answer(cfg, "../../outside/evil", "x", "q", today=DAY)
    assert out["saved"] == "Literature/Answers/2026-10-23 outside evil.md"
    assert sorted(p.name for p in (cfg.vault_root / "Literature" / "Answers").iterdir()) == ["2026-10-23 outside evil.md"]


def test_save_answer_folder_symlinked_out_of_the_vault_is_refused(cfg, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, cfg.vault_root / "Literature" / "Answers")
    with pytest.raises(Refusal, match="outside the vault"):
        answers.save_answer(cfg, "t", "x", "q", today=DAY)
    assert list(elsewhere.iterdir()) == []


def test_save_answer_folder_inside_the_hub_folder_is_refused(cfg):
    bad = replace(cfg, answers_dir=PurePosixPath("Literature/Connections/Concepts/Answers"))
    with pytest.raises(Refusal, match="overlaps hub_dir"):
        answers.save_answer(bad, "t", "x", "q", today=DAY)


@pytest.mark.parametrize("title, markdown, question", [("", "x", "q"), ("///", "x", "q"), ("t", " ", "q"),
                                                        ("t", "x", "")])
def test_save_answer_refusals(cfg, title, markdown, question):
    with pytest.raises(Refusal):
        answers.save_answer(cfg, title, markdown, question, today=DAY)


# answers_dir in config.toml, under the same guards as the vault folders

def _config(tmp_path, line=""):
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "v"\ndata_dir = "d"\n{line}\n')
    return load_config(path)


def test_answers_dir_default_and_setting(tmp_path):
    assert _config(tmp_path).answers_dir == PurePosixPath("Literature/Answers")
    assert _config(tmp_path, 'answers_dir = "Q&A"').answers_dir == PurePosixPath("Q&A")


@pytest.mark.parametrize("line, reason", [
    ('answers_dir = "/tmp/answers"', "must be relative"), ('answers_dir = "../answers"', "must not contain"),
    ('answers_dir = "."', "not the vault root"), ('answers_dir = ""', "non-empty"),
    ('answers_dir = "Literature/Extractions/Answers"', "answers_dir .* and paper_dir .* overlap"),
    ('answers_dir = "Literature/Connections"', "answers_dir .* and hub_dir .* overlap"),
    ('answers_dir = "concepts"', "answers_dir .* and briefing_concepts_dir .* overlap"),
])
def test_answers_dir_guards(tmp_path, line, reason):
    with pytest.raises(ConfigError, match=reason):
        _config(tmp_path, line)


# The server: every tool registered, refusals as tool errors, calls logged without results.

def test_server_registers_the_eleven_tools_and_marks_the_two_writes(cfg):
    tools = asyncio.run(build_server(cfg).list_tools())
    assert sorted(t.name for t in tools) == sorted([
        "schema", "sql", "search", "paper", "concept", "related", "citing_lineage", "outside_citations",
        "unextracted", "pdf_pages", "save_answer"])
    # outside_citations keeps what OpenAlex returns in its works cache under data/, so it is not read-only either.
    writes = sorted(t.name for t in tools if not t.annotations.read_only_hint)
    assert writes == ["outside_citations", "save_answer"]
    assert not any(t.annotations.destructive_hint for t in tools)


def test_server_call_logs_without_results(cfg):
    server = build_server(cfg)
    result = asyncio.run(server.call_tool("sql", {"query": "SELECT title FROM papers"}))
    assert "Ligand patches" in json.dumps(result.model_dump())
    asyncio.run(server.call_tool("save_answer", {"title": "t", "markdown": "secret answer text", "question": "q?"}))
    log = next((cfg.data_dir / "logs" / "ask").iterdir()).read_text()
    assert 'sql {"query": "SELECT title FROM papers"} rows=3' in log
    assert "Ligand patches" not in log and "secret answer text" not in log and '"markdown": "<18 characters>"' in log


def test_server_refusal_is_a_tool_error_and_logged(cfg):
    with pytest.raises(ToolError, match="only a single SELECT"):
        asyncio.run(build_server(cfg).call_tool("sql", {"query": "DELETE FROM papers"}))
    log = next((cfg.data_dir / "logs" / "ask").iterdir()).read_text()
    assert "refused: only a single SELECT" in log


def test_unexpected_error_is_logged_with_traceback_and_named_to_the_model(cfg):
    def broken(c, **args):
        raise ValueError("bad\nvalue")
    with pytest.raises(ToolError) as caught:
        call(cfg, "concept", broken, name_or_key="x")
    # One line to the model: the type and message, and whose fault it is; no traceback.
    assert str(caught.value).startswith("concept failed: ValueError: bad value.")
    assert "tell the user" in str(caught.value) and "Traceback" not in str(caught.value)
    log = next((cfg.data_dir / "logs" / "ask").iterdir()).read_text()
    assert 'concept {"name_or_key": "x"} error: ValueError: bad value' in log
    assert "    Traceback (most recent call last):" in log


def test_refusal_still_reads_as_before(cfg):
    def refuse(c, **args):
        raise Refusal("no such thing")
    with pytest.raises(ToolError) as caught:
        call(cfg, "paper", refuse, item_key="x")
    assert str(caught.value) == "no such thing"
    log = next((cfg.data_dir / "logs" / "ask").iterdir()).read_text()
    assert "refused: no such thing" in log and "Traceback" not in log


def test_paper_tool_returns_location_lines_then_markdown(cfg):
    result = asyncio.run(build_server(cfg).call_tool("paper", {"item_key": A}))
    text = result.content[0].text
    assert text.startswith(f"item_key: {A}\nnote_path: Literature/Extractions/Paper {A}.md\nobsidian_link: obsidian://")
    assert text.endswith(f"# Paper {A}\n")


def test_concept_tool_returns_the_hub_and_logs_its_papers(cfg):
    # A past bug: the log line's count called len() on the concept's `papers` number, so every concept() call failed.
    result = asyncio.run(build_server(cfg).call_tool("concept", {"name_or_key": "Capto MMC"}))
    text = result.content[0].text
    assert text.startswith("concept_key: capto mmc\n") and text.endswith("The hub.\n")
    log = next((cfg.data_dir / "logs" / "ask").iterdir()).read_text()
    assert 'concept {"name_or_key": "Capto MMC", "part": 1} rows=' in log and "error:" not in log


# --print-config

def test_print_config_block(capsys):
    assert mcp_main(["--print-config"]) == 0
    block = json.loads(capsys.readouterr().out)
    assert block == desktop_config()
    server = block["mcpServers"]["zotwise"]
    assert server["args"] == ["run", "--directory", str(REPO_ROOT), "zotwise", "mcp"]
    assert set(server) == {"command", "args"}    # no env, so no secret can ride along
