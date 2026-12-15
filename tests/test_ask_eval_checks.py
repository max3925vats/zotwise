"""The checks `zotwise ask eval report` makes. No fact is graded."""

import io
from datetime import datetime
import json
from dataclasses import replace

import pytest

from ask_eval_fakes import EM, MODEL, FakeClaude, Script, cite_of, questions_yaml, skill_folder
from ask_fakes import A, B, C, build
from zotwise.ask.eval_checks import check, flags, links_in, note_path, trace_line
from zotwise.ask.eval_command import ask_main
from zotwise.ask.eval_report import report_text
from zotwise.ask.eval_run import Options, run_dir, run_eval
from zotwise.ask.eval_session import mcp_config
from zotwise.ask.eval_set import Question
from zotwise.ask.eval_stream import read_stream
from zotwise.config import REPO_ROOT


@pytest.fixture
def cfg(tmp_path):
    return build(tmp_path)


def _keys(cfg):
    return {f"Literature/Extractions/Paper {k}.md": k for k in (A, B, C)}


def _check(cfg, answer, script, q=None, earlier=()):
    q = q or Question(id=1, type="value", question="?", must_cite=((A,), (B, C)), should_cite=(C,))
    stream = read_stream(script.text())
    return check(q, answer, stream, [read_stream(s.text()) for s in earlier], _keys(cfg), cfg.vault_root.name)


def test_a_cite_copied_from_a_tool_result_passes_and_resolves_to_its_key(cfg):
    a, b = cite_of(cfg, A), cite_of(cfg, B)
    script = Script().skill().tool("search", {"text": "x"}, {"hits": [{"cite": a}, {"cite": b}]})
    c = _check(cfg, f"Binds {a}; also {b}.\n\n*Trace: search (2).*", script)
    assert c.skill_used and c.links == 2 and not c.invented
    assert c.cited == [A, B] and c.groups_met == [True, True] and not c.missed
    assert c.should_found == [] and c.trace and c.em_dashes == 0


def test_a_label_changed_is_relabelled_and_a_url_changed_is_invented(cfg):
    a = cite_of(cfg, A)
    one_off = a.replace("2019", "2018")                       # the label changed by one character
    path_off = a[:-2] + ("X" if a[-2] != "X" else "Y") + ")"  # the URL changed by one character
    script = Script().tool("paper", {"item_key": A}, {"cite": a})
    c = _check(cfg, f"{one_off} and {path_off}", script)
    assert c.relabelled == [one_off]
    assert [why for _, why in c.invented] == ["no tool result returned it"]
    said = flags(Question(1, "v", "?"), c)
    assert any(f.startswith("relabelled link ") for f in said) and any(f.startswith("invented link ") for f in said)


def test_a_pdf_page_added_to_the_cites_own_label_is_correct(cfg):
    a = cite_of(cfg, A)                     # [AuthorA 2019](obsidian://...)
    url = a[a.index("(") + 1:-1]
    script = Script().tool("paper", {"item_key": A}, {"cite": a})
    ok = [f"[AuthorA 2019, PDF p. 7]({url})", f"[AuthorA 2019, PDF pp. 4-5]({url})",
          f"[AuthorA 2019, PDF pp. 4\u20135]({url})"]
    c = _check(cfg, " ".join(ok), script)
    assert c.invented == [] and c.relabelled == [] and c.links == 3
    c = _check(cfg, f"[AuthorA 2019, p. 7]({url})", script)
    assert c.relabelled == [f"[AuthorA 2019, p. 7]({url})"] and c.invented == []


def test_a_link_no_tool_returned_and_a_bare_link_are_invented(cfg):
    a, b = cite_of(cfg, A), cite_of(cfg, B)
    script = Script().tool("paper", {"item_key": A}, {"cite": a})
    bare = b[b.index("(") + 1:-1]
    c = _check(cfg, f"{b} and see {bare}.", script)
    assert [why for _, why in c.invented] == ["no tool result returned it", "a bare link, not a cite string"]
    assert c.cited == [B]          # the key still resolves, so the report shows what was cited


def test_a_follow_up_counts_its_first_questions_cites(cfg):
    a = cite_of(cfg, A)
    first = Script("s1").tool("paper", {"item_key": A}, {"cite": a})
    second = Script("s1").answer("x")
    assert _check(cfg, f"{a}", second, earlier=[first]).invented == []
    assert _check(cfg, f"{a}", second).invented != []


def test_a_follow_up_counts_the_skill_its_first_question_used(cfg):
    first = Script("s1").skill()
    second = Script("s1").answer("x")
    assert _check(cfg, "x", second, earlier=[first]).skill_used
    assert not _check(cfg, "x", second).skill_used


def test_a_stopped_answer_gets_tool_counts_only(cfg):
    refusal = ("API Error: flagged (https://www.anthropic.com/legal/aup). Learn more: "
               "https://support.claude.com/en/articles/8106465")
    script = Script().skill().tool("search", {"text": "x"}, {"hits": []})
    q = Question(id=1, type="value", question="?", must_cite=((A,),))
    c = check(q, refusal, read_stream(script.text()), [], _keys(cfg), cfg.vault_root.name, stopped=True)
    assert c.stopped and c.http == [] and c.links == 0 and c.missed == [] and c.tools == {"Skill": 1, "search": 1}
    assert flags(q, c) == []


# Two answers shaped like real runs (their links, labels and trace), on invented papers; tool results built here.

FIXTURES = REPO_ROOT / "tests" / "fixtures" / "ask_eval"


def _links_of(answer):
    return sorted({link.text for link in links_in(answer) if link.markdown})


def _real_check(cfg, answer, returned, key_of=None):
    script = Script().skill()
    for i, cite_text in enumerate(returned):
        script = script.tool("search", {"text": str(i)}, {"hits": [{"cite": cite_text}]})
    q = Question(id=1, type="value", question="?")
    return check(q, answer, read_stream(script.text()), [], key_of or {}, cfg.vault_root.name)


def test_v1_011_q15_page_labels_are_correct_and_its_sub_trace_counts(cfg):
    answer = (FIXTURES / "v1-011_q15.md").read_text(encoding="utf-8")
    # The tools returned each paper's plain cite; the answer adds PDF pages to the Halvard one.
    returned = [t for t in _links_of(answer) if ", PDF p" not in t]
    c = _real_check(cfg, answer, returned)
    assert c.links == 7 and c.invented == [] and c.relabelled == [] and c.trace


def test_v1_011_opus5_q13_hand_built_links_stay_invented(cfg):
    answer = (FIXTURES / "v1-011-opus5_q13.md").read_text(encoding="utf-8")
    built = [t for t in _links_of(answer) if t.startswith(("[Lindqvist 2014]", "[Shimomura 2007]"))]
    assert len(built) == 2
    c = _real_check(cfg, answer, [t for t in _links_of(answer) if t not in built])
    assert sorted(c.invented) == sorted((t, "no tool result returned it") for t in built)
    assert c.relabelled == [] and c.trace


def test_an_escaped_non_ascii_cite_in_a_json_result_is_found(cfg):
    a = cite_of(cfg, A, label="Müller 2019")
    raw = json.dumps({"cite": a}, ensure_ascii=True)
    assert "\\u00fc" in raw
    c = _check(cfg, f"{a}", Script().tool("paper", {"item_key": A}, raw))
    assert c.invented == [] and c.cited == [A]


def test_http_links_are_allowed_only_with_a_doi_outside_citations_returned(cfg):
    script = Script().tool("outside_citations", {"item_keys": [A]},
                           {"works": [{"title": "T", "doi": "10.1021/ab1234"}]})
    c = _check(cfg, "See https://doi.org/10.1021/AB1234 and https://example.org/paper.", script)
    assert c.http == [("https://doi.org/10.1021/AB1234", True), ("https://example.org/paper", False)]


def test_a_link_to_a_note_that_is_not_an_extracted_paper_is_listed(cfg):
    hub = "[Mixed Mode Resin](obsidian://open?vault=x&file=Literature%2FConnections%2FConcepts%2FMixed%20Mode%20Resin)"
    c = _check(cfg, hub.replace("vault=x", "vault=" + cfg.vault_root.name.replace("'", "%27").replace(" ", "%20")),
               Script())
    assert c.not_papers == ["Literature/Connections/Concepts/Mixed Mode Resin.md"] and c.cited == []


def test_must_cite_missed_and_should_cite_found(cfg):
    a, cc = cite_of(cfg, A), cite_of(cfg, C)
    script = Script().tool("search", {"text": "x"}, [a, cc])
    c = _check(cfg, f"{cc}", script)
    assert c.groups_met == [False, True] and c.missed == [(A,)] and c.should_found == [C]


def test_trace_line_forms_and_em_dashes(cfg):
    assert trace_line("Answer.\n\nTrace: sql (3).") and trace_line("x\n*Trace: read 2 notes.*")
    assert trace_line("x\n**Trace:** read 2") and not trace_line("x\nThe trace: none")
    assert trace_line("x\n<sub>Trace: two searches.</sub>") and trace_line("x\n<small>Trace: one note.</small>")
    assert trace_line("x\n<sub>*Trace: sql (3).*</sub>") and trace_line("x\n_Trace: none._")
    assert not trace_line("x\n<sub>How I found these: a search.</sub>")
    c = _check(cfg, f"One {EM} two {EM} three", Script())
    assert c.em_dashes == 2 and "2 em dashes" in flags(Question(1, "v", "?"), c)


def test_tool_calls_notes_read_and_pdf_pages_are_counted(cfg):
    script = (Script().skill().tool("paper", {"item_key": A}, "note").tool("paper", {"item_key": B}, "note")
              .tool("pdf_pages", {"item_key": A, "pages": "4-5"}, {"pages": []}))
    c = _check(cfg, "x", script)
    assert c.tools == {"Skill": 1, "paper": 2, "pdf_pages": 1}
    assert c.notes_read == [A, B] and c.pdf_pages == [f"{A} 4-5"]


def test_links_in_reads_markdown_then_bare_in_order():
    text = "a [L](obsidian://open?vault=v&file=f) b https://x.org/y. c obsidian://open?vault=v&file=g"
    assert [(link.url, link.markdown) for link in links_in(text)] == [
        ("obsidian://open?vault=v&file=f", True), ("https://x.org/y", False), ("obsidian://open?vault=v&file=g", False)]
    assert note_path("obsidian://open?vault=My%20V&file=A%2FB") == ("My V", "A/B.md")


def test_the_mcp_config_names_the_zotwise_server_in_this_repo():
    server = mcp_config(uv="/x/uv")["mcpServers"]["zotwise"]
    assert server == {"command": "/x/uv", "args": ["run", "--directory", str(REPO_ROOT), "zotwise", "mcp"]}


def test_the_report_has_a_table_flags_totals_and_partial_premise_apart(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr("zotwise.ask.eval_run.skill_commit", lambda folder: None)
    qfile = questions_yaml(tmp_path / "q.yaml", """\
  - id: 1
    type: value
    question: "Q-one"
    must_cite: [[AAAA1111], [BBBB2222]]
  - id: 2
    type: value
    premise: partial
    question: "Q-two"
    must_cite: [[AAAA1111]]
  - id: 3
    type: not_answerable
    question: "Q-three"
    design_only: true
""")
    run_cfg = replace(cfg, ask_eval_file=qfile, ask_skill_dir=skill_folder(tmp_path / "s"), model=MODEL)
    a = cite_of(cfg, A)
    invented = cite_of(cfg, B, label="Nobody 1999")
    fake = FakeClaude({
        "Q-one": Script("s1").skill().tool("paper", {"item_key": A}, {"cite": a})
        .answer(f"{a} and {invented} {EM}\n\n*Trace: one note.*"),
        "Q-two": Script("s2").skill().tool("paper", {"item_key": A}, {"cite": a}).answer(f"{a}\n\nTrace: x"),
        "Q-three": Script("s3").refused()})
    # A fixed Monday: the run refuses to start in the weekly run's window, and the real clock may be in it.
    assert run_eval(run_cfg, Options(name="r"), io.StringIO(), extractor=fake, verbose=False,
                    now=lambda: datetime(2026, 11, 30, 10, 0)) == 0
    text = report_text(run_cfg, run_dir(run_cfg, "r"))
    main, rest = text.split("## Partial premise (scored apart)")
    assert "| 1 | value | ok | yes | 2 | 1 |" in main and "| 2/2 |" in main
    assert "| 3 | not_answerable | refused |" in main and "| 2 | value |" not in main
    assert "| 2 | value | ok | yes | 1 | 0 |" in rest
    assert "- Q1: invented link" in text and "1 em dash" in text and "- Q3: refused" in text
    assert "- Must-cite groups met: 3 of 3" in text and "- Outcomes: ok 2, refused 1" in text
    assert "0 relabelled" in text and "- Trace lines: 2 of 2 asked and not stopped" in text
    assert (run_dir(run_cfg, "r") / "report.md").read_text() == text
    out = io.StringIO()
    monkeypatch.setattr("zotwise.ask.eval_command.load_config", lambda: run_cfg)
    assert ask_main(["eval", "report", "--name", "r"], out) == 0
    # By default the heading, the totals and where the full report is; all of it with --verbose.
    short = out.getvalue()
    assert short.startswith("# Ask eval r\n") and "- Outcomes: ok 2, refused 1" in short and "| 1 |" not in short
    assert short.rstrip().endswith(str(run_dir(run_cfg, "r") / "report.md"))
    assert ask_main(["eval", "report", "--name", "missing"], io.StringIO()) == 1


def test_v1_012b_q15_a_page_range_in_words_is_correct_not_relabelled(cfg):
    # Run v1-012b Q15 wrote `[Halvard 2010, PDF pp. 4 to 5]` on a correct cite URL.
    a = cite_of(cfg, A)
    url = a[a.index("(") + 1:-1]
    script = Script().tool("paper", {"item_key": A}, {"cite": a})
    ok = [f"[AuthorA 2019, PDF pp. 4 to 5]({url})", f"[AuthorA 2019, PDF p. 4 to 5]({url})"]
    c = _check(cfg, " ".join(ok), script)
    assert c.invented == [] and c.relabelled == [] and c.links == 2 and c.cited == [A]
    # A URL no tool returned is still invented, whatever its label says.
    off = url[:-1] + ("X" if url[-1] != "X" else "Y")
    c = _check(cfg, f"[AuthorA 2019, PDF pp. 4 to 5]({off})", script)
    assert [why for _, why in c.invented] == ["no tool result returned it"] and c.relabelled == []


def test_a_doi_with_brackets_is_read_whole_by_both_patterns(cfg):
    doi = "10.1016/0021-9673(93)80812-m"
    script = Script().tool("outside_citations", {"item_keys": [A]}, {"works": [{"title": "T", "doi": doi}]})
    assert read_stream(script.text()).outside_dois() == {doi}
    link = f"[Guiochon 1993](https://doi.org/{doi})"
    assert [x.url for x in links_in(f"See {link}.")] == [f"https://doi.org/{doi}"]
    c = _check(cfg, f"See {link} and (doi 10.1016/s0021-9673(01)00001-x).", script)
    assert c.http == [(f"https://doi.org/{doi}", True)]
    assert f"http link https://doi.org/{doi}" in flags(Question(1, "v", "?"), c)
    # An unbalanced bracket is no Markdown link, as CommonMark has it; only the bare URL before it is read.
    assert [(x.url, x.markdown) for x in links_in("[x](https://doi.org/10.1/ab(c)")] == [
        ("https://doi.org/10.1/ab", False)]


def test_totals_count_every_asked_question_and_name_those_with_no_answer_file(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr("zotwise.ask.eval_run.skill_commit", lambda folder: None)
    qfile = questions_yaml(tmp_path / "q.yaml", """\
  - id: 1
    type: value
    question: "Q-one"
    must_cite: [[AAAA1111]]
  - id: 2
    type: value
    question: "Q-two"
    must_cite: [[AAAA1111], [BBBB2222]]
""")
    run_cfg = replace(cfg, ask_eval_file=qfile, ask_skill_dir=skill_folder(tmp_path / "s"), model=MODEL)
    a = cite_of(cfg, A)
    fake = FakeClaude({
        "Q-one": Script("s1").skill().tool("paper", {"item_key": A}, {"cite": a}).answer(f"{a}\n\nTrace: x"),
        "Q-two": Script("s2").skill().tool("paper", {"item_key": A}, {"cite": a}).answer(f"{a}\n\nTrace: y")})
    assert run_eval(run_cfg, Options(name="r"), io.StringIO(), extractor=fake, verbose=False,
                    now=lambda: datetime(2026, 11, 30, 10, 0)) == 0
    # An answer file lost after the run: the question was still asked, so it stays in every denominator.
    (run_dir(run_cfg, "r") / "2.md").unlink()
    text = report_text(run_cfg, run_dir(run_cfg, "r"))
    assert "- Skill used: 1 of 2 asked" in text
    assert "- Must-cite groups met: 1 of 3" in text
    assert "- Trace lines: 1 of 2 asked and not stopped" in text
    assert "- No answer file: 1 of 2 asked (Q2)" in text
