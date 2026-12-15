"""`zotwise config show` for keys left out: the value the code runs with, not the template's, `off` where an empty
value turns a feature off, and keys that moved apart from keys that were retired."""

import dataclasses
import io
import json
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest

from zotwise.config import KNOWN_KEYS, Config
from zotwise.config_file import defaults, keys, show
from zotwise.config_file.command import config_main
from zotwise.config_file.edit import settable

TEMPLATE = """# The template.
vault_root = "/path/to/your vault"
data_dir = "data"
model = "claude-opus-5-5"          # the template suggests one; left out, ingest refuses
ingest_limit = 5
related_min_similarity = 0.92      # left out, related papers are off
scope_collections = []
hf_token = ""
# triage_refusal_models = ["claude-sonnet-5-5:medium"]
# api_usd_cap_per_run = 20
# alert_title_min_ratio = 0.9

[discovery_run]
weekday = ""               # "" follows the weekly run

[usage]
five_hour_max = 90
# [usage.triage]
# weekly_max = 50
"""

MINE = """vault_root = "{vault}"
data_dir = "{data}"
ask_weekly_max = 50
consolidate_route = "batch_api"
alert_title_rule = "strict"

[discovery_run]
weekday = ""

[weekly_run]
five_hour_max = 80

[usage.ingest]
weekly_max = 40
"""


@pytest.fixture
def files(tmp_path: Path) -> Tuple[Path, Path]:
    (tmp_path / "vault").mkdir()
    (tmp_path / "data").mkdir()
    example = tmp_path / "config.example.toml"
    example.write_text(TEMPLATE)
    config = tmp_path / "config.toml"
    config.write_text(MINE.format(vault=tmp_path / "vault", data=tmp_path / "data"))
    return config, example


def _show(files: Tuple[Path, Path], *flags: str) -> Tuple[int, str]:
    out = io.StringIO()
    code = config_main(["show", *flags], out, files[0], files[1])
    return code, out.getvalue()


def _rows(files: Tuple[Path, Path]) -> Dict[str, Dict[str, Any]]:
    code, text = _show(files, "--json")
    assert code == 0, text
    return {r["key"]: r for r in json.loads(text)["keys"]}


def test_an_unset_key_shows_the_codes_default_not_the_templates(files):
    rows = _rows(files)
    assert rows["ingest_limit"]["origin"] == "default" and rows["ingest_limit"]["in_force"] == 5
    # The template's model is only a suggestion: left out, the code has none and ingest refuses.
    model = rows["model"]
    assert model["origin"] == "default" and model["in_force"] is None and model["template_value"] == "claude-opus-5-5"
    assert "claude-opus-5-5" not in model["in_force_text"] and "refuses" in model["in_force_text"]
    # Keys commented out in the template still have a value in the code.
    assert rows["triage_refusal_models"]["in_force"] == ["claude-sonnet-5-5:medium"]
    assert rows["api_usd_cap_per_run"]["in_force"] == 20.0
    # A default the code resolves elsewhere is shown resolved.
    assert rows["alert_title_min_ratio"]["in_force"] == 0.92
    assert rows["usage.triage.weekly_max"]["in_force"] == 60.0


def test_an_empty_default_that_turns_a_feature_off_reads_off(files):
    rows = _rows(files)
    related = rows["related_min_similarity"]
    assert related["in_force_text"] == "off" and related["off"] is True and related["in_force"] is None
    # Empty that means something else says what it means instead.
    scope = rows["scope_collections"]
    assert scope["off"] is False and scope["in_force"] == [] and "whole library" in scope["in_force_text"]
    # A secret left out reads only "empty".
    assert rows["hf_token"]["in_force"] == "empty"


def test_a_set_empty_value_shows_what_the_code_resolves_it_to(files):
    row = _rows(files)["discovery_run.weekday"]
    assert row["origin"] == "config" and row["value"] == "" and row["in_force"] == "Sunday"


def test_moved_keys_are_apart_from_retired_ones(files):
    rows = _rows(files)
    for key, new in (("ask_weekly_max", "usage.ask_eval.weekly_max"),
                     ("weekly_run.five_hour_max", "usage.five_hour_max")):
        assert rows[key]["kind"] == "moved" and rows[key]["moved_to"] == new, key
        assert rows[key]["verdict"].startswith("warn: moved") and "still used" in rows[key]["verdict"]
    for key in ("consolidate_route", "alert_title_rule"):
        assert rows[key]["kind"] == "retired" and rows[key]["moved_to"] is None, key
        assert rows[key]["verdict"].startswith("warn: retired") and "ignored" in rows[key]["verdict"]
    # A task's own caps are current keys even though the template only names them in a comment.
    assert rows["usage.ingest.weekly_max"]["kind"] == "current" and rows["usage.ingest.weekly_max"]["verdict"] == "ok"
    assert rows["ingest_limit"]["kind"] == "current" and rows["ingest_limit"]["moved_to"] is None


def test_the_text_marks_defaults_and_counts_moved_and_retired(files):
    code, text = _show(files)
    lines = text.splitlines()
    assert code == 0
    assert "  ingest_limit = 5 (default)" in lines
    assert "  related_min_similarity = off (default)" in lines
    assert not any(line.startswith("  model = claude-opus-5-5") for line in lines)
    assert any(line.startswith("  consolidate_route = batch_api   [warn: retired") for line in lines)
    assert any(line.startswith("  ask_weekly_max = 50   [warn: moved to usage.ask_eval.weekly_max") for line in lines)
    assert "2 moved (still used), 2 retired (ignored)" in lines[-1]


def test_settable_leaves_out_retired_and_moved_keys(files):
    keys = settable()
    for key in ("consolidate_route", "consolidate_fallback", "alert_title_rule", "ask_five_hour_max",
                "ask_weekly_max", "weekly_run.five_hour_max", "weekly_run.weekly_max"):
        assert key not in keys, key
    assert "weekly_run.max_papers" in keys and "usage.ingest.weekly_max" in keys
    out = io.StringIO()
    assert config_main(["set", "consolidate_route", "batch_api"], out, files[0], files[1]) == 2
    assert config_main(["set", "ask_weekly_max", "50"], io.StringIO(), files[0], files[1]) == 2


def test_every_key_whose_default_is_empty_says_what_empty_means():
    """A new key with an empty default must be placed: `off`, or a phrase saying what empty does."""
    base = Config(vault_root=Path("v"), data_dir=Path("d"))
    fields = {f.name for f in dataclasses.fields(Config)}
    for key in sorted(KNOWN_KEYS & fields):
        if key in show.SECRET_KEYS or key in keys.RETIRED or key in keys.MOVED or key in defaults.REQUIRED:
            continue
        value = getattr(base, key)
        if value is None or value == "" or value == ():
            assert key in defaults.OFF_WHEN_EMPTY or key in defaults.EMPTY_MEANS or key in defaults.RESOLVED, key


def test_zero_reads_as_what_it_does():
    from zotwise.config_file.show import render
    assert defaults.text_for("discovery_note_top_not", 0, render) == ("off", True)
    assert defaults.text_for("check_workers", 0, render)[0].startswith("0: the core count")
    assert defaults.text_for("ingest_limit", 5, render) == ("5", False)
    assert defaults.text_for("keep_full_transcripts", False, render) == ("false", False)


def test_a_resolved_key_whose_source_is_unset_says_not_set():
    from zotwise.config_file.show import render
    text, off = defaults.text_for("ask_model", None, render)
    assert text.startswith("not set") and "null" not in text and not off


def test_a_coverage_guard_set_to_zero_reads_off():
    # 0 turns the coverage guard off; unset, it is the title rule's own figure.
    from zotwise.config_file.show import render
    assert defaults.text_for("alert_title_min_coverage", 0, render) == ("off", True)
    assert defaults.text_for("alert_title_min_coverage", 0.75, render)[0] == "0.75 (the title rule's own)"
