"""`zotwise config show | set | init` on temp files: comments and order kept, invalid values refused, secrets and
addresses never shown, nothing written without --apply."""

import io
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from zotwise.config import account_tag
from zotwise.config_file.command import config_main
from zotwise.config_file.edit import EditError, apply, literal, plan
from zotwise.config_file.scan import scan

TEMPLATE = """# The header of the template.
# The vault the notes go into.
vault_root = "/path/to/your vault"
data_dir = "data"          # relative to the repo root

# Papers per ingest run when --limit is not given.
ingest_limit = 5
item_types = ["journalArticle",
              "preprint"]   # eligible types
hf_token = ""
# scholar_imap_user = "<alerts address>"

[weekly_run]
weekday = "Tuesday"        # the day
time = "18:30"

# How much one start may take.
[control]
max_papers = 40            # ingest and reruns
"""

MINE = """# my own comment
vault_root = "{vault}"
data_dir = "{data}"          # relative to the repo root
ingest_limit = 5
hf_token = "hf_secretvalue123"
scholar_imap_user = "someone@example.org"

[weekly_run]
weekday = "Tuesday"        # the day
time = "18:30"
"""


@pytest.fixture
def files(tmp_path: Path) -> tuple[Path, Path]:
    (tmp_path / "vault").mkdir()
    (tmp_path / "data").mkdir()
    example = tmp_path / "config.example.toml"
    example.write_text(TEMPLATE)
    config = tmp_path / "config.toml"
    config.write_text(MINE.format(vault=tmp_path / "vault", data=tmp_path / "data"))
    return config, example


def _run(argv: list[str], files: tuple[Path, Path]) -> tuple[int, str]:
    out = io.StringIO()
    code = config_main(argv, out, files[0], files[1])
    return code, out.getvalue()


def test_scan_follows_multiline_values_and_commented_keys() -> None:
    found = scan(TEMPLATE)
    types = found.active("item_types")
    assert types is not None and types.last == types.first + 1 and types.inline == "eligible types"
    assert found.active("weekly_run.weekday") is not None
    commented = found.example("scholar_imap_user")
    assert commented is not None and commented.commented
    assert found.active("ingest_limit").comment == "Papers per ingest run when --limit is not given."  # type: ignore[union-attr]


def test_show_hides_secrets_and_addresses(files: tuple[Path, Path]) -> None:
    code, text = _run(["show", "--json"], files)
    assert code == 0
    found = json.loads(text)
    assert found["schema"] == 1
    by_key = {r["key"]: r for r in found["keys"]}
    assert by_key["hf_token"]["value"] == "set"
    assert by_key["scholar_imap_user"]["value"] == f"account {account_tag('someone@example.org')}"
    assert "hf_secretvalue123" not in text and "someone@example.org" not in text
    assert by_key["ingest_limit"]["comment"] == "Papers per ingest run when --limit is not given."
    assert by_key["control.max_papers"]["set"] is False and by_key["control.max_papers"]["template_value"] == 40
    assert by_key["vault_root"]["verdict"] == "ok"
    # What config set refuses is marked, so the app offers no field for it.
    assert by_key["hf_token"]["settable"] is False and by_key["scholar_imap_user"]["settable"] is False
    assert by_key["ingest_limit"]["settable"] is True


def test_show_flags_a_placeholder(files: tuple[Path, Path]) -> None:
    config, _ = files
    config.write_text(config.read_text().replace(f'vault_root = "{config.parent / "vault"}"',
                                                 'vault_root = "/path/to/your vault"'))
    code, text = _run(["show", "--json"], files)
    row = {r["key"]: r for r in json.loads(text)["keys"]}["vault_root"]
    assert row["placeholder"] is True and row["verdict"] == "fail: placeholder left"


def test_set_changes_one_line_and_keeps_every_comment(files: tuple[Path, Path]) -> None:
    config, example = files
    old = config.read_text()
    planned = plan(old, "weekly_run.weekday", "Wednesday", example.read_text())
    assert not planned.added
    old_lines, new_lines = old.splitlines(), planned.new.splitlines()
    changed = [(a, b) for a, b in zip(old_lines, new_lines) if a != b]
    assert changed == [('weekday = "Tuesday"        # the day', 'weekday = "Wednesday"      # the day')]
    assert len(old_lines) == len(new_lines)


def test_a_missing_key_is_added_under_its_table_with_the_template_comment(files: tuple[Path, Path]) -> None:
    config, example = files
    planned = plan(config.read_text(), "control.max_papers", "20", example.read_text())
    assert planned.added
    assert planned.new.rstrip().endswith("[control]\nmax_papers = 20  # ingest and reruns")
    top = plan(config.read_text(), "item_types", '["report"]', example.read_text())
    lines = top.new.splitlines()
    # A top-level key goes before the first table, never into one.
    assert lines.index('item_types = ["report"]  # eligible types') < lines.index("[weekly_run]")


def test_values_are_typed_as_toml_or_quoted() -> None:
    assert literal("10") == "10"
    assert literal("true") == "true"
    assert literal('["a", "b"]') == '["a", "b"]'
    assert literal("Wednesday") == '"Wednesday"'
    assert literal('say "hi"') == '"say \\"hi\\""'


def test_secrets_and_addresses_are_refused(files: tuple[Path, Path]) -> None:
    config, example = files
    for key in ("hf_token", "scholar_imap_user", "scholar_imap_hosts.x"):
        with pytest.raises(EditError, match="by hand"):
            plan(config.read_text(), key, "x", example.read_text())


def test_unknown_key_names_the_closest(files: tuple[Path, Path]) -> None:
    code, text = _run(["set", "ingest_limt", "3"], files)
    assert code == 2 and "did you mean ingest_limit" in text


def test_an_invalid_value_is_refused_and_nothing_written(files: tuple[Path, Path]) -> None:
    config, _ = files
    before = config.read_text()
    code, text = _run(["set", "weekly_run.weekday", "Someday", "--apply"], files)
    assert code == 1 and "refused, nothing written" in text
    assert config.read_text() == before
    assert not list(config.parent.glob("config.toml.bak-*"))
    assert not (config.parent / "data" / "config-backups").exists()


def test_without_apply_only_the_diff(files: tuple[Path, Path]) -> None:
    config, _ = files
    before = config.read_text()
    code, text = _run(["set", "ingest_limit", "9"], files)
    assert code == 0 and "-ingest_limit = 5" in text and "+ingest_limit = 9" in text
    assert "nothing written" in text and config.read_text() == before


def test_the_diff_hides_secrets_and_addresses(files: tuple[Path, Path]) -> None:
    config, example = files
    text = config.read_text().replace('ingest_limit = 5\nhf_token', 'ingest_limit = 5\nhf_token')
    planned = plan(text, "ingest_limit", "6", example.read_text())
    diff = planned.diff(config)
    assert "hf_secretvalue123" not in diff and "someone@example.org" not in diff


def test_apply_keeps_a_backup_in_the_data_folder_and_writes_through_a_link(files: tuple[Path, Path],
                                                                          tmp_path: Path) -> None:
    config, example = files
    real = tmp_path / "real.toml"
    real.write_text(config.read_text())
    config.unlink()
    config.symlink_to(real)
    planned = plan(config.read_text(), "ingest_limit", "7", example.read_text())
    backups = tmp_path / "data" / "config-backups"
    backup = apply(planned, config, backups, datetime(2026, 12, 8, 15, 2, tzinfo=timezone.utc))
    # The copy holds the keys, so it goes under the data folder (git ignores it), never beside config.toml.
    assert backup == backups / "config.toml.bak-20261208T150200Z"
    assert "ingest_limit = 5" in backup.read_text()
    assert not list(tmp_path.glob("*.bak-*"))
    assert config.is_symlink() and "ingest_limit = 7" in real.read_text()


def test_two_writes_in_one_second_keep_two_backups(files: tuple[Path, Path], tmp_path: Path) -> None:
    config, example = files
    backups = tmp_path / "data" / "config-backups"
    at = datetime(2026, 12, 8, 15, 2, tzinfo=timezone.utc)
    first_text = config.read_text()
    first = apply(plan(first_text, "ingest_limit", "7", example.read_text()), config, backups, at)
    second_text = config.read_text()
    second = apply(plan(second_text, "ingest_limit", "9", example.read_text()), config, backups, at)
    third = apply(plan(config.read_text(), "ingest_limit", "11", example.read_text()), config, backups, at)
    assert len({first, second, third}) == 3
    # Each copy is the file as it was just before its own write; none was overwritten.
    assert first.read_text() == first_text and second.read_text() == second_text
    assert "ingest_limit = 9" in third.read_text()


def test_set_apply_backs_up_into_data_dir_and_says_the_copy_holds_the_keys(files: tuple[Path, Path]) -> None:
    config, _ = files
    code, text = _run(["set", "ingest_limit", "8", "--apply"], files)
    assert code == 0 and "ingest_limit = 8" in config.read_text()
    copies = list((config.parent / "data" / "config-backups").glob("config.toml.bak-*"))
    assert len(copies) == 1 and "hf_secretvalue123" in copies[0].read_text()
    assert not list(config.parent.glob("config.toml.bak-*"))
    assert str(copies[0]) in text
    assert "it holds your keys, so do not share it" in text


def test_init_copies_the_template_only_when_there_is_no_config(files: tuple[Path, Path]) -> None:
    config, _ = files
    code, text = _run(["init"], files)
    assert code == 1 and "exists" in text
    config.unlink()
    code, _ = _run(["init"], files)
    assert code == 0 and config.read_text() == TEMPLATE


def test_a_discovery_day_too_near_the_weekly_run_warns_and_empty_follows_it(files: tuple[Path, Path]) -> None:
    code, out = _run(["set", "discovery_run.weekday", "Wednesday"], files)
    assert code == 0 and "+weekday = \"Wednesday\"" in out
    assert "warning: the discovery run (Wednesday 06:00) starts 11 h 30 min from the weekly run" in out
    code, out = _run(["set", "discovery_run.weekday", ""], files)
    assert code == 0 and "warning" not in out


def test_an_indented_comment_line_carries_on_the_key_above():
    from zotwise.config_file.scan import scan
    text = ("a = 1    # first half\n"
            "         # second half\n"
            "b = 2    # b's own\n")
    got = scan(text)
    assert got.example("a").comment == "first half second half"
    assert got.example("b").comment == "b's own"


def test_a_refusal_model_list_round_trips_through_set_and_load(files: tuple[Path, Path]) -> None:
    # The app's Settings page saves the refusal-fallback lists and the fallback switches this way.
    from zotwise.config import load_config
    config, _ = files
    code, text = _run(["set", "triage_refusal_models", '["claude-opus-5-5:high", "claude-sonnet-5-5:medium"]',
                       "--apply"], files)
    assert code == 0, text
    assert load_config(config).triage_refusal_models == (("claude-opus-5-5", "high"), ("claude-sonnet-5-5", "medium"))
    code, text = _run(["set", "triage_refusal_models", "[]", "--apply"], files)
    assert code == 0 and load_config(config).triage_refusal_models == ()
    code, text = _run(["set", "extract_fallback", "batch_api", "--apply"], files)
    assert code == 0 and load_config(config).extract_fallback == "batch_api"


def test_a_refusal_model_list_entry_the_config_check_refuses_is_refused(files: tuple[Path, Path]) -> None:
    from zotwise.config import load_config
    config, _ = files
    main = load_config(config).summary_model
    before = config.read_text()
    code, text = _run(["set", "summary_refusal_models", f'["{main}:medium"]', "--apply"], files)
    assert code == 1 and "refused, nothing written" in text and config.read_text() == before
    code, text = _run(["set", "triage_refusal_models", '["not-a-model"]', "--apply"], files)
    assert code == 1 and config.read_text() == before
    cfg = load_config(config)
    own = f"{cfg.triage_model}:{cfg.triage_effort}"
    code, text = _run(["set", "triage_refusal_models", f'["{own}"]', "--apply"], files)
    assert code == 1 and "the step's own model and effort" in text and config.read_text() == before


def test_show_names_the_models_and_efforts_a_model_list_picks_from(tmp_path) -> None:
    from zotwise.config import EFFORTS
    from zotwise.config_file.show import rows
    from zotwise.discovery.triage.prices import PRICES
    got = rows(tmp_path / "config.toml", tmp_path / "config.example.toml")
    assert "claude-opus-5-6" in got["models"]
    assert got["models"] == list(PRICES) and got["efforts"] == list(EFFORTS)


def test_show_writes_no_probe_file_and_still_flags_a_folder_it_cannot_write(files: tuple[Path, Path]) -> None:
    # A chat may run `config show`: it checks the folders without creating anything in them (a create and delete
    # would still move the folder's modification time).
    config, _ = files
    folders = [config.parent / "vault", config.parent / "data"]
    before = [f.stat().st_mtime_ns for f in folders]
    # The listings too: a probe file made and removed within the clock's resolution would leave the time as it was.
    listed = [sorted(p.name for p in f.iterdir()) for f in [config.parent, *folders]]
    code, text = _run(["show", "--json"], files)
    assert code == 0 and [f.stat().st_mtime_ns for f in folders] == before
    assert [sorted(p.name for p in f.iterdir()) for f in [config.parent, *folders]] == listed
    assert {r["key"]: r for r in json.loads(text)["keys"]}["data_dir"]["verdict"] == "ok"
    folders[1].chmod(0o555)
    try:
        code, text = _run(["show", "--json"], files)
    finally:
        folders[1].chmod(0o755)
    assert {r["key"]: r for r in json.loads(text)["keys"]}["data_dir"]["verdict"].startswith("fail")


def test_set_without_apply_builds_its_diff_in_memory_and_writes_no_copy(files: tuple[Path, Path], tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    # config.toml holds keys, so a dry `config set` (a chat may run it) never writes a copy of it anywhere, a temp
    # folder included; a value the config load refuses is still refused.
    import tempfile

    def no_temp(*a: object, **k: object) -> None:
        raise AssertionError("a temporary file or folder was made")
    for name in ("TemporaryDirectory", "NamedTemporaryFile", "mkstemp", "mkdtemp"):
        monkeypatch.setattr(tempfile, name, no_temp)
    config, _ = files
    folder_before = config.parent.stat().st_mtime_ns
    listed = sorted(p.name for p in config.parent.iterdir())
    text_before = config.read_text()
    code, text = _run(["set", "ingest_limit", "7"], files)
    assert code == 0 and "ingest_limit = 7" in text
    code, text = _run(["set", "ingest_limit", "0"], files)
    assert code == 1
    assert config.read_text() == text_before and config.parent.stat().st_mtime_ns == folder_before
    assert sorted(p.name for p in config.parent.iterdir()) == listed


def test_a_config_error_fails_only_the_key_it_names() -> None:
    from zotwise.config_file.show import _verdict
    error = "/c/config.toml: summary_model must be a non-empty string"
    # `model` is a word inside `summary_model`, not the key the error is about.
    assert _verdict("model", True, False, error, None, "current") == "ok"
    assert _verdict("summary_model", True, False, error, None, "current").startswith("fail:")
    assert _verdict("effort", True, False, "consolidate_effort 'x' unknown; allowed: low, high", None, "current") == "ok"
    # The loader's own refusal-list error, which has `model` and `effort` as whole words in its prose: it is
    # about triage_refusal_models, so only that row fails.
    own = ("/c/config.toml: triage_refusal_models names claude-opus-5-5:high, the step's own model and effort; "
           "list only other models (or efforts)")
    assert _verdict("model", True, False, own, None, "current") == "ok"
    assert _verdict("effort", True, False, own, None, "current") == "ok"
    assert _verdict("triage_refusal_models", True, False, own, None, "current").startswith("fail:")


def test_a_config_error_fails_the_keys_its_list_names_and_no_other() -> None:
    from zotwise.config_file.show import _verdict
    unknown = "/c/config.toml: unknown key(s) embeding_model, modle; the keys are those of config.example.toml"
    assert _verdict("embeding_model", True, False, unknown, None, "unknown").startswith("fail:")
    assert _verdict("model", True, False, unknown, None, "current") == "ok"
    missing = "/c/config.toml: missing, empty or non-string key(s): vault_root, data_dir"
    assert _verdict("data_dir", True, False, missing, None, "current").startswith("fail:")
    assert _verdict("vault_root", True, False, missing, None, "current").startswith("fail:")
    assert _verdict("model", True, False, missing, None, "current") == "ok"
    extract = ("/c/config.toml: extract_refusal_models names claude-opus-5-5, the step's own model; refusals are "
               "held or sent on")
    assert _verdict("model", True, False, extract, None, "current") == "ok"
    assert _verdict("extract_refusal_models", True, False, extract, None, "current").startswith("fail:")


def test_a_bad_value_in_a_table_fails_that_keys_row_and_not_the_others() -> None:
    from zotwise.config_file.show import _verdict
    control = "/c/config.toml: [control] ask_max must be a whole number from 1 to 100000, got 0"
    assert _verdict("control.ask_max", True, False, control, None, "current").startswith("fail:")
    assert _verdict("control.other_cap", True, False, control, None, "current") == "ok"
    usage = "/c/config.toml: [usage.ingest] five_hour_max must be a percent from 0 to 100, got 200"
    assert _verdict("usage.ingest.five_hour_max", True, False, usage, None, "current").startswith("fail:")
    assert _verdict("usage.ingest.weekly_max", True, False, usage, None, "current") == "ok"
    assert _verdict("usage.triage.five_hour_max", True, False, usage, None, "current") == "ok"
    # An unknown key listed after the table names it, and only it.
    unknown = "/c/config.toml: unknown key(s) in [control]: foo; the keys are a, b"
    assert _verdict("control.foo", True, False, unknown, None, "unknown").startswith("fail:")
    assert _verdict("control.a", True, False, unknown, None, "current") == "ok"


def test_the_usage_loaders_own_errors_fail_the_rows_they_name() -> None:
    # Taken from the real loader, so a change of its wording shows here.
    from pathlib import Path as _Path
    from zotwise.config_file.show import _verdict
    from zotwise.usage_caps import UsageError, parse_usage

    def error(raw):
        with pytest.raises(UsageError) as caught:
            parse_usage(raw, _Path("/c/config.toml"))
        return str(caught.value)

    unknown = error({"usage": {"five_hour_max": 90, "ingset": {}}})
    from zotwise.config_file.show import _error_keys
    assert _error_keys(unknown) == ["usage.ingset"]
    assert _verdict("usage.ingset", True, False, unknown, None, "unknown").startswith("fail:")
    assert _verdict("usage.five_hour_max", True, False, unknown, None, "current") == "ok"
    # An old top-level key with a bad value: its own row fails, though it is a moved key, and no other row does.
    legacy = error({"ask_five_hour_max": 200})
    assert _verdict("ask_five_hour_max", True, False, legacy, None, "moved").startswith("fail:")
    assert _verdict("ask_weekly_max", True, False, legacy, None, "moved").startswith("warn: moved")
    assert _verdict("usage.five_hour_max", True, False, legacy, None, "current") == "ok"
