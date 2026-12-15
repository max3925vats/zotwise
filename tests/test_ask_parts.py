"""The ask tools `paper`, `concept` and `schema` in parts."""

import asyncio

import pytest
# Imported at collection, before the conftest guard replaces subprocess.Popen: the SDK annotates with it.
from mcp.server.mcpserver.exceptions import ToolError

from ask_fakes import A, build
from zotwise.ask import parts
from zotwise.ask.server import build_server

PARA = "A paragraph of note text that runs on for a while.\n\n"


@pytest.fixture
def cfg(tmp_path):
    return build(tmp_path)


def _text(cfg, tool, args):
    return asyncio.run(build_server(cfg).call_tool(tool, args)).content[0].text


def test_split_joins_to_the_whole_text_and_cuts_at_paragraphs():
    text = PARA * 30
    got = parts.split_parts(text, 500, 500)
    assert "".join(got) == text and len(got) > 1
    assert all(len(p) <= 500 and p.endswith("\n\n") for p in got[:-1])


def test_split_cuts_a_table_at_a_row_never_inside_one():
    rows = "".join(f"| {i} | [Smith 2019](obsidian://open?vault=V&file=Paper%20{i}) |\n" for i in range(50))
    got = parts.split_parts(rows, 300, 300)
    assert "".join(got) == rows
    assert all(p.endswith("|\n") for p in got)


def test_a_note_just_over_the_limit_comes_in_two_parts(cfg, monkeypatch):
    note = cfg.vault_root / f"Literature/Extractions/Paper {A}.md"
    body = PARA * 20
    note.write_text(body)
    monkeypatch.setattr(parts, "ASK_RESULT_CHARS", len(body) - 10)
    one = _text(cfg, "paper", {"item_key": A})
    two = _text(cfg, "paper", {"item_key": A, "part": 2})
    head, rest = one.split("\n\n", 1)
    assert head.startswith(f"item_key: {A}\n") and "cite: [Smith 2019](obsidian://" in head
    assert rest.endswith(f'part 1 of 2; call paper("{A}", part=2) for the next part\n')
    assert two.endswith("part 2 of 2, the last\n") and not two.startswith("item_key:")
    first = rest[: -len(f'\npart 1 of 2; call paper("{A}", part=2) for the next part\n')]
    second = two[: -len("\npart 2 of 2, the last\n")]
    assert first + second == body


def test_concept_cites_come_whole_with_part_one_only(cfg, monkeypatch):
    hub = cfg.vault_root / "Literature/Connections/Concepts/Capto MMC.md"
    hub.write_text(PARA * 40)
    monkeypatch.setattr(parts, "ASK_RESULT_CHARS", 800)
    one = _text(cfg, "concept", {"name_or_key": "Capto MMC"})
    assert "paper_cites:\n- " in one and one.count("](obsidian://") >= 2
    for n in range(2, 5):
        later = _text(cfg, "concept", {"name_or_key": "Capto MMC", "part": n})
        assert "paper_cites:" not in later and "obsidian://" not in later


def test_an_out_of_range_part_is_a_refusal_naming_the_count(cfg, monkeypatch):
    with pytest.raises(ToolError, match="part 2 does not exist: this result has 1 part$"):
        _text(cfg, "paper", {"item_key": A, "part": 2})
    with pytest.raises(ToolError, match="part 0 does not exist"):
        _text(cfg, "schema", {"part": 0})


def test_schema_puts_the_guide_first(cfg):
    text = _text(cfg, "schema", {})
    assert text.index("Counts of rows are not comparable") < text.index("CREATE TABLE papers")


def test_a_note_of_sixty_thousand_characters_comes_in_three_or_more_parts_that_join_whole(cfg):
    # Run v1-012b: notes of 54,000 to 61,000 characters were refused whole by the client.
    note = cfg.vault_root / f"Literature/Extractions/Paper {A}.md"
    body = PARA * (60_000 // len(PARA))
    note.write_text(body)
    one = _text(cfg, "paper", {"item_key": A})
    total = int(one.rsplit("part 1 of ", 1)[1].split(";", 1)[0])
    assert total >= 3
    texts = [one] + [_text(cfg, "paper", {"item_key": A, "part": n}) for n in range(2, total + 1)]
    # Each part's Markdown, header included on part 1, without its last line naming the next call.
    bodies = [t[: t.rindex("\npart ")] for t in texts]
    assert all(len(b) <= parts.ASK_RESULT_CHARS for b in bodies)
    head, first = bodies[0].split("\n\n", 1)
    assert head.startswith(f"item_key: {A}\n")
    assert first + "".join(bodies[1:]) == body


def test_a_concept_with_hundreds_of_papers_keeps_part_one_within_the_limit_and_points_to_sql():
    from zotwise.ask.server import _as_text
    cites = [{"item_key": f"K{i:07d}", "cite": f"[Author{i} 2019](obsidian://open?vault=V&file=Literature%2F"
                                               f"Extractions%2FPaper%20K{i:07d}%20{'x' * 60}.md)"} for i in range(600)]
    result = {"concept_key": "o'brien resin", "canonical": "O'Brien resin", "papers": 600, "hub_path": "h.md",
              "obsidian_link": "obsidian://h", "paper_cites": cites, "markdown": PARA * 40}
    one = _as_text(result, 1, 'concept("O\'Brien resin", part={n})')
    body = one[: one.rindex("\npart ")] if "\npart 1 of" in one else one
    assert len(body) <= parts.ASK_RESULT_CHARS
    listed = one.count("](obsidian://open")
    assert 0 < listed < 600
    # The rest are one sql call away, and the quote in the key is doubled so the call runs as given.
    assert (f"{600 - listed} more papers: sql(\"SELECT DISTINCT item_key FROM paper_concepts "
            "WHERE concept_key = 'o''brien resin'\")") in one
