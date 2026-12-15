"""The library commands' help and hint lines say what each command really does: what it writes, what it
downloads, what a limit counts, which models the -m hint knows, and what --suspects prints in a dry run."""

import io
from types import SimpleNamespace

import pytest

from zotwise import cli
from zotwise import config as config_mod
from zotwise.checks.run import run_check
from zotwise.cli_args import known_models, suspicious

# The library fixture: a fake ingest of one good and one suspect paper, with thresholds set.
from test_checks_command import lib, no_real_claude  # noqa: F401


def _help(capsys, *argv: str) -> str:
    """A command's --help with its whitespace folded, so a line argparse wraps still reads as one."""
    with pytest.raises(SystemExit) as exc:
        cli.main([*argv, "--help"])
    assert exc.value.code == 0
    return " ".join(capsys.readouterr().out.split())


def _check(cfg, dry_run: bool, keys_only: bool):
    out = io.StringIO()
    code = run_check(cfg, None, dry_run, keys_only, out)
    return code, out.getvalue()


def test_dry_run_suspects_prints_the_stored_suspect_keys(lib):  # noqa: F811
    tmp, z, cfg = lib
    # Before any check there is no store: nothing to print, and the dry run creates none.
    assert _check(cfg, dry_run=True, keys_only=True) == (0, "")
    assert not cfg.checks_path.exists()
    _check(cfg, dry_run=False, keys_only=False)
    before = cfg.checks_path.read_bytes()
    assert _check(cfg, dry_run=True, keys_only=True) == (0, "BADPAPR2\n")
    assert cfg.checks_path.read_bytes() == before


def test_check_suspects_help_says_what_each_form_prints(capsys):
    text = _help(capsys, "check")
    assert "run the checks, then print only the suspect keys" in text
    assert "with -n, those the last check stored" in text


def test_check_calibrate_help_names_what_it_writes(capsys):
    text = _help(capsys, "check", "calibrate")
    assert "writes data/checks/calibration.md and .tsv" in text
    assert "read only" not in text


def test_zotero_target_help_says_inventory_refreshes_the_snapshot(capsys):
    text = _help(capsys)
    positional = text.split("positional arguments:", 1)[1].split("options:", 1)[0]
    assert "`inventory`: refresh the Zotero snapshot" in positional


def test_all_names_the_embedding_download_and_the_concept_map(capsys):
    text = _help(capsys)
    line = text.split(" all ", 1)[1].split(" index | render | hubs ", 1)[0]
    assert "embeddings (downloads the model once)" in line and "concept map" in line


def test_experiment_report_says_it_downloads_no_model(capsys):
    # The report embeds only with models already in the Hugging Face cache.
    assert "downloads none" in _help(capsys, "experiment", "report")
    listing = _help(capsys, "experiment").split(" report ", 1)[1].split(" consolidate ", 1)[0]
    assert "downloads none" in listing


def test_experiment_api_listing_names_the_batch_api(capsys):
    # Requests go to the Batch API unless --direct sends one paper as a Messages request.
    listing = _help(capsys, "experiment").split(" api ", 1)[1].split(" report ", 1)[0]
    assert "Batch API" in listing and "one Messages request per paper" not in listing


def test_refs_limit_counts_the_rechecks_too(capsys):
    assert "N OpenAlex items, N re-checks and N Crossref strings" in _help(capsys, "refs")


def test_the_l0_hint_says_a_limit_is_at_least_one():
    why = suspicious("-l", "0") or ""
    assert "at least 1" in why and "--limit 0" not in why


def test_known_models_includes_the_map_and_ask_models(monkeypatch):
    cfg = SimpleNamespace(map_model="claude-map-x", ask_model="claude-ask-y",
                          map_refusal_models=(("claude-mapref-z", "high"),))
    monkeypatch.setattr(config_mod, "load_config", lambda: cfg)
    names = known_models()
    assert {"claude-map-x", "claude-ask-y", "claude-mapref-z"} <= set(names)


def test_bench_report_help_says_it_writes_report_md(capsys):
    text = _help(capsys, "ask", "bench", "paperqa")
    line = text.split(" report ", 1)[1].split(" blind ", 1)[0]
    assert "writes report.md" in line and "read only" not in line
