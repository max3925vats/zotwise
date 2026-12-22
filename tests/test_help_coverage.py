"""Every command is in --help: the top-level list names every first word zotwise takes (and both `zotero`
subcommands), `ask --help` names the subcommands dispatched before its parser, and each command that starts model
work carries the marker, so nothing that can spend usage is hidden from the help."""

import pytest

from zotwise import cli
from zotwise.help_text import MODEL


def _help(capsys, *argv: str) -> str:
    with pytest.raises(SystemExit) as exc:
        cli.main([*argv, "--help"])
    assert exc.value.code == 0
    return capsys.readouterr().out


def _commands_block(text: str) -> str:
    return text.split("commands:", 1)[1].split("\n\n", 1)[0]


def _names(line: str) -> list:
    # The command column is 22 wide; "index | render | hubs" names three.
    return [w.strip() for w in line[2:24].split("|") if w.strip()]


def test_every_first_word_is_in_the_top_level_list(capsys):
    block = _commands_block(_help(capsys))
    listed = {n.split()[0] for line in block.splitlines() for n in _names(line)}
    missing = [c for c in cli.COMMANDS if c not in listed]
    assert missing == []
    assert "zotero inventory" in block and "zotero authorize" in block


# The first words whose work starts model sessions (or paid requests), and so carry the marker in the list.
MODEL_WORK = ("ingest", "consolidate", "summaries", "equations", "ask", "map", "discovery", "experiment")


def test_model_work_is_marked_in_the_top_level_list(capsys):
    block = _commands_block(_help(capsys))
    lines = {line.split()[0]: line for line in block.splitlines() if line.strip()}
    assert [c for c in MODEL_WORK if MODEL.strip() not in lines[c]] == []


def test_ask_help_lists_eval_report_and_bench(capsys):
    text = _help(capsys, "ask")
    assert "eval report" in text and "bench paperqa" in text


def test_map_build_and_name_have_help_lines_with_the_marker(capsys):
    text = _help(capsys, "map")
    lines = {line.split()[0]: line for line in text.splitlines() if line.startswith("    ") and line.split()}
    assert MODEL.strip() in lines["build"] and MODEL.strip() in lines["name"]
    for action in ("build", "name"):
        assert MODEL.strip() in _help(capsys, "map", action).split("\n\n")[1]


@pytest.mark.parametrize("argv", [("zotero",), ("migrate-keys",)])
def test_the_other_words_say_what_they_do(capsys, argv):
    block = _commands_block(_help(capsys))
    line = next(x for x in block.splitlines() if x.split()[:1] == list(argv))
    assert len(line.split()) > 2


def test_ingest_refused_help_names_the_model_it_uses(capsys):
    # Without --model each refused paper starts on the list's first model that has not refused it, else the run's own.
    text = " ".join(_help(capsys, "ingest").split())
    assert "without --model, each paper starts on the first of extract_refusal_models that has not refused it" in text
    assert "with an empty list or" in text and "the configured model" in text
