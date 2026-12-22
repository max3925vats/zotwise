"""Explicit session tool lists and the transcript check.

The fixtures are init and tool_use lines copied from real transcripts (written content cut): an extraction
from data/logs/0.6.1/ (Read, Write, Edit only) and repeat 1 of experiment cons1 (Bash and Agent used).
"""
import json
from pathlib import Path

import pytest

from zotwise.consolidate import session as consolidate_session
from zotwise.ingest.skill import build_command
from zotwise.ingest.tools import CONSOLIDATE_TOOLS, EXTRACT_TOOLS, bash_problems, tool_args, \
    tool_warning, transcript_warning
from zotwise.ingest.transcript import read_transcript

FIXTURES = Path(__file__).parent / "fixtures" / "transcripts"


def _t(name: str):
    return read_transcript((FIXTURES / name).read_text(encoding="utf-8"))


def _after(argv, flag):
    return argv[argv.index(flag) + 1]


def test_extraction_argv_names_exactly_read_write_edit(tmp_path):
    argv = build_command(tmp_path / "K.pdf", tmp_path / "K.json", "m", "s" * 64, "t", "K", tmp_path, "high", 3)
    assert _after(argv, "--tools") == "Read,Write,Edit"
    assert argv.count("--tools") == 1 and "--allowedTools" not in argv
    assert not any("Bash" in a for a in argv)
    assert _after(argv, "--permission-mode") == "acceptEdits"


def test_consolidate_argv_names_read_write_and_only_the_search_commands(tmp_path):
    argv = consolidate_session.build_command(tmp_path / "in", tmp_path / "p.yaml", tmp_path / "parts", "m", "high", tmp_path)
    assert _after(argv, "--tools") == "Read,Write,Bash"
    i = argv.index("--allowedTools")
    rules = argv[i + 1:argv.index("--setting-sources")]
    assert rules == ["Bash(grep:*)", "Bash(head:*)", "Bash(tail:*)", "Bash(wc:*)", "Bash(cut:*)", "Bash(cd:*)"]
    # The variadic list ends at the next flag, so nothing after it is read as a rule.
    assert argv[i + 1 + len(rules)].startswith("--")
    assert "Edit" not in _after(argv, "--tools") and "Agent" not in " ".join(argv)


def test_tool_args_without_bash_has_no_allowed_rules():
    assert tool_args(("Read",)) == ["--tools", "Read"]


def test_real_extraction_transcript_used_only_its_tools_but_was_offered_the_full_set():
    t = _t("tools_extract.log")
    assert set(t.tools_used) == {"Read", "Write", "Edit"}
    w = transcript_warning(t, EXTRACT_TOOLS)
    # The 0.6.1 sessions ran before --tools: the init event lists the full set, which is warned about.
    assert w is not None and w.startswith("offered tools outside the list (")
    assert "Bash" in w and "Agent" in w and "WebFetch" in w and "used tools" not in w


def test_real_cons1_transcript_warns_on_bash_and_subagents_for_extraction_and_subagents_for_consolidate():
    t = _t("tools_cons1_repeat1.log")
    assert t.tools_used.count("Agent") == 4 and t.tools_used.count("Bash") == 4
    as_extraction = transcript_warning(t, EXTRACT_TOOLS)
    assert "used tools outside the list (Agent 4x, Bash 4x)" in as_extraction
    as_consolidate = transcript_warning(t, CONSOLIDATE_TOOLS)
    assert "used tools outside the list (Agent 4x)" in as_consolidate
    offered = as_consolidate.split("offered tools outside the list (")[1].split(")")[0].split(", ")
    assert "Bash" not in offered and "Read" not in offered and "Edit" in offered
    # Task in the init event and Agent in a tool_use are the same tool, named once.
    assert "Agent" in offered and "Task" not in offered


def test_a_session_with_the_explicit_list_and_allowed_use_has_no_warning():
    lines = [{"type": "system", "subtype": "init", "tools": ["Read", "Write", "Bash"]},
             {"type": "assistant", "message": {"model": "m", "content": [
                 {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "cd inputs && grep -n -F x dossier.md | head -5"}},
                 {"type": "tool_use", "id": "b", "name": "Read", "input": {"file_path": "inputs/vocabulary.tsv"}}]}},
             {"type": "result", "subtype": "success", "result": "proposals.yaml"}]
    t = read_transcript("\n".join(json.dumps(x) for x in lines))
    assert t.init_tools == ["Read", "Write", "Bash"] and t.tools_used == ["Bash", "Read"]
    assert transcript_warning(t, CONSOLIDATE_TOOLS) is None
    assert transcript_warning(t, EXTRACT_TOOLS) == "offered tools outside the list (Bash); used tools outside the list (Bash 1x)"


def test_no_init_event_means_nothing_offered_is_judged():
    assert tool_warning(None, ["Read"], [], EXTRACT_TOOLS) is None


@pytest.mark.parametrize("command", [
    "cd inputs && wc -l dossier.md && head -40 dossier.md",
    "grep -n -A6 -E '^## (a|b)' dossier.md 2>/dev/null",
    "cut -f1 vocabulary.tsv | tail -3",
    "F=dossier.md; grep -c x \"$F\"",
    "grep x a 2>&1 | head",
])
def test_read_only_search_commands_pass(command):
    assert bash_problems(command) == []


@pytest.mark.parametrize("command, problem", [
    ("grep x dossier.md > out.txt", "output redirection"),
    ("head dossier.md >> ../../log", "output redirection"),
    # These can write a file, so they are off the list altogether.
    ("awk '{print}' dossier.md", "awk"),
    ("sed -n '10,20p' dossier.md", "sed"),
    ("cut -f1 vocabulary.tsv | sort -u", "sort"),
    ("grep -c x dossier.md | uniq", "uniq"),
    ("cat dossier.md", "cat"),
    ("grep x a && rm -rf b", "rm"),
    ("curl https://example.org", "curl"),
    ("grep $(cat names) a", "command substitution"),
    ("grep 'unbalanced", "unparsed command"),
])
def test_commands_outside_the_list_are_named(command, problem):
    assert problem in bash_problems(command)


def test_consolidate_warning_names_bad_commands():
    w = tool_warning(["Read", "Write", "Bash"], ["Bash", "Bash"], ["grep x a", "rm a"], CONSOLIDATE_TOOLS)
    assert w == "shell commands outside the read-only search list (rm)"


def test_shell_structure_is_not_a_command():
    # As in cons1 repeat 3: a loop of search calls, and a grep continued over lines.
    assert bash_problems('for n in "a b" c; do grep -n -A6 -F -x "## $n" dossier.md; done') == []
    assert bash_problems("grep -n -e '## a' \\\n  -e '## b' dossier.md | cut -c1-240") == []
    assert bash_problems("for n in a; do rm $n; done") == ["rm"]
