"""Every experiment dry run keeps its run log (`data/logs/runs/`), so its help never says it writes nothing at all."""

import io

import pytest

from zotwise.experiment import command


@pytest.mark.parametrize("action", ["run", "api", "consolidate", "summaries", "equations"])
def test_each_dry_run_help_names_the_run_log(action, capsys):
    with pytest.raises(SystemExit) as stop:
        command.experiment_main([action, "--help"], io.StringIO())
    assert stop.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    dry = text.split("--dry-run", 1)[1]
    assert "nothing but this run's log" in dry, dry


def test_the_consolidate_dry_run_help_says_what_it_prints(capsys):
    # It prints the sessions a run of --repeats would start and their caps, not only one request's size.
    with pytest.raises(SystemExit):
        command.experiment_main(["consolidate", "--help"], io.StringIO())
    text = " ".join(capsys.readouterr().out.split())
    assert "the sessions a run of --repeats would start" in text and "run nothing" in text
