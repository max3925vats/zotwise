"""`zotwise config show | set` on the real config.example.toml, commented-out keys included, so a template
change that the line scanner or the editor reads wrongly fails here and not on someone's config.toml.

The template's comment wording changes often, so nothing here pins it: keys, values and line positions only.
"""

import io
import json
import re
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from zotwise.config import REPO_ROOT, load_config
from zotwise.config_file.command import config_main
from zotwise.config_file.keys import ADDRESS_TABLES, MOVED, RETIRED, settable
from zotwise.config_file.scan import scan
from zotwise.config_file.show import ADDRESS_KEYS, SECRET_KEYS

TEMPLATE = (REPO_ROOT / "config.example.toml").read_text(encoding="utf-8")


def made_from_template(template: str, root: Path) -> str:
    """config.toml as `config init` copies it, with the placeholders a fresh install must replace filled with
    folders under `root` (doctor fails on a placeholder left, and load_config needs real folders)."""
    text = re.sub(r'^vault_root = .*$', f"vault_root = {json.dumps(str(root / 'vault'))}", template, flags=re.M)
    text = re.sub(r'^data_dir = "[^"]*"', f"data_dir = {json.dumps(str(root / 'data'))}", text, flags=re.M)
    return re.sub(r'^zotero_data_dir = .*$', f"zotero_data_dir = {json.dumps(str(root / 'Zotero'))}", text,
                  flags=re.M)


@pytest.fixture
def files(tmp_path: Path) -> Tuple[Path, Path]:
    for name in ("vault", "data", "Zotero"):
        (tmp_path / name).mkdir()
    example = tmp_path / "config.example.toml"
    example.write_text(TEMPLATE, encoding="utf-8")
    config = tmp_path / "config.toml"
    config.write_text(made_from_template(TEMPLATE, tmp_path), encoding="utf-8")
    return config, example


def _run(argv: List[str], files: Tuple[Path, Path]) -> Tuple[int, str]:
    out = io.StringIO()
    code = config_main(argv, out, files[0], files[1])
    return code, out.getvalue()


def _show(files: Tuple[Path, Path]) -> Dict[str, Dict[str, Any]]:
    code, text = _run(["show", "--json"], files)
    found = json.loads(text)
    assert code == 0 and found["error"] is None, found["error"]
    return {r["key"]: r for r in found["keys"]}


def _flat(table: Dict[str, Any], prefix: str = "") -> Dict[str, Any]:
    """Every value of a parsed TOML file by its dotted key, tables walked into."""
    out: Dict[str, Any] = {}
    for key, value in table.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            out.update(_flat(value, f"{name}."))
        else:
            out[name] = value
    return out


def _changed(before: str, after: str) -> set[str]:
    old, new = _flat(tomllib.loads(before)), _flat(tomllib.loads(after))
    return {k for k in old.keys() | new.keys() if old.get(k, object()) != new.get(k, object())}


# ---- show --------------------------------------------------------------------------------------------------------


def test_the_filled_template_loads_with_no_placeholder_left(files: Tuple[Path, Path]) -> None:
    load_config(files[0])
    assert not [k for k, r in _show(files).items() if r["placeholder"]]


def test_show_lists_every_key_the_template_documents(files: Tuple[Path, Path]) -> None:
    rows = _show(files)
    documented = {e.name for e in scan(TEMPLATE).entries}
    # The address-keyed tables are documented in prose only (their keys are addresses), but are keys all the same.
    assert documented | ADDRESS_TABLES <= set(rows), sorted(documented | ADDRESS_TABLES - set(rows))
    assert not [k for k, r in rows.items() if r["kind"] != "current"]
    commented = {e.name for e in scan(TEMPLATE).entries if e.commented} - {e.name for e in scan(TEMPLATE).entries
                                                                          if not e.commented}
    assert commented, "the template comments some keys out"
    for name in commented:
        assert rows[name]["set"] is False and rows[name]["origin"] == "default", name


def test_every_key_shows_its_value_or_the_codes_default(files: Tuple[Path, Path]) -> None:
    for name, row in _show(files).items():
        assert row["in_force_text"], name
        assert "unknown" not in row["in_force_text"], name
        if row["set"]:
            assert row["origin"] == "config" and not row["verdict"].startswith("fail"), (name, row["verdict"])
        else:
            assert row["origin"] == "default" and row["verdict"] == "default" and row["value"] is None, name
        if row["off"]:
            assert row["in_force_text"] == "off", name


def test_keys_an_empty_value_turns_off_read_off(files: Tuple[Path, Path]) -> None:
    rows = _show(files)
    for name in ("scholar_imap_user", "discovery_cuts", "extract_refusal_models", "anthropic_key_expires"):
        assert rows[name]["off"] is True and rows[name]["in_force_text"] == "off", name
    # A key that falls back to another reads as that value, not off.
    assert rows["ask_model"]["off"] is False and rows["ask_model"]["in_force"] == rows["model"]["value"]


def test_secrets_read_set_or_empty_and_addresses_are_never_printed(files: Tuple[Path, Path]) -> None:
    config, _ = files
    text = config.read_text(encoding="utf-8")
    text = re.sub(r'^hf_token = ""', 'hf_token = "hf_synthetic_value_0123"', text, flags=re.M)
    text = re.sub(r'^# scholar_imap_user = .*$', 'scholar_imap_user = "alerts.synthetic@example.org"', text,
                  flags=re.M)
    text = re.sub(r'^# scholar_imap_backlog_users = .*$', 'scholar_imap_backlog_users = ["old.synthetic@example.net"]',
                  text, flags=re.M)
    text += '\n[scholar_imap_hosts]\n"old.synthetic@example.net" = "imap.mail.me.com"\n'
    config.write_text(text, encoding="utf-8")
    code, out = _run(["show", "--json"], files)
    assert code == 0
    assert "hf_synthetic_value_0123" not in out and "synthetic@example" not in out
    rows = {r["key"]: r for r in json.loads(out)["keys"]}
    assert rows["hf_token"]["value"] == "set" and rows["openalex_api_key"]["value"] == "empty"
    for name in SECRET_KEYS:
        assert rows[name]["value"] in ("set", "empty") and rows[name]["template_value"] is None, name
    for name in (*ADDRESS_KEYS, *ADDRESS_TABLES):
        assert rows[name]["settable"] is False, name
    assert rows["scholar_imap_user"]["value"].startswith("account ")
    code, out = _run(["show"], files)
    assert "hf_synthetic_value_0123" not in out and "synthetic@example" not in out


# ---- set ---------------------------------------------------------------------------------------------------------


def _set(files: Tuple[Path, Path], key: str, value: str) -> str:
    """Sets the key with --apply, after checking the dry run writes nothing; returns the file before."""
    config, _ = files
    before = config.read_text(encoding="utf-8")
    code, out = _run(["set", key, value], files)
    assert code == 0 and "nothing written" in out, out
    assert config.read_text(encoding="utf-8") == before
    code, out = _run(["set", key, value, "--apply"], files)
    assert code == 0 and "written" in out, out
    load_config(config)
    return before


def test_a_key_set_in_the_template_changes_its_one_line(files: Tuple[Path, Path]) -> None:
    config, _ = files
    before = _set(files, "ingest_limit", "9")
    after = config.read_text(encoding="utf-8")
    assert _changed(before, after) == {"ingest_limit"} and load_config(config).ingest_limit == 9
    old, new = before.splitlines(), after.splitlines()
    assert len(old) == len(new) and sum(a != b for a, b in zip(old, new)) == 1


@pytest.mark.parametrize("key, value, expected", [
    ("preprint_recheck_days", "45", 45),
    ("discovery_learned", "off", "off"),
    ("discovery_feeds", '["journal", "topic"]', ["journal", "topic"]),
    ("alert_page_hosts", '["example.org"]', ["example.org"]),
])
def test_a_commented_key_is_set_where_the_template_comments_it(files: Tuple[Path, Path], key: str, value: str,
                                                               expected: Any) -> None:
    config, _ = files
    before = config.read_text(encoding="utf-8")
    example = scan(before).example(key)
    assert example is not None and example.commented
    _set(files, key, value)
    after = config.read_text(encoding="utf-8")
    assert _changed(before, after) == {key} and tomllib.loads(after)[key] == expected
    # The commented example becomes the key's line: in its own block with its comment above, not beside some
    # other block's header, and no stray commented continuation of the old value is left behind.
    entry = scan(after).active(key)
    assert entry is not None and entry.first == example.first
    assert entry.above == example.above
    assert len(after.splitlines()) <= len(before.splitlines())
    assert not [e for e in scan(after).entries if e.name == key and e.commented and e.first == example.first]


def test_a_top_level_key_absent_from_config_goes_before_the_tables_and_their_comments(
        files: Tuple[Path, Path]) -> None:
    config, _ = files
    # A config.toml written by hand that lacks the key altogether, not even as a comment.
    text = "\n".join(line for line in config.read_text(encoding="utf-8").splitlines()
                     if not re.match(r"#\s?preprint_recheck_days\s*=", line)) + "\n"
    config.write_text(text, encoding="utf-8")
    _set(files, "preprint_recheck_days", "45")
    after = config.read_text(encoding="utf-8")
    assert _changed(text, after) == {"preprint_recheck_days"}
    lines = after.splitlines()
    at, header = lines.index("preprint_recheck_days = 45"), lines.index("[weekly_run]")
    assert at < header
    # The comment written above [weekly_run] stays right above it.
    between = lines[at + 1:header]
    assert between[0] == "" and all(line.startswith("#") for line in between[1:]), between


@pytest.mark.parametrize("key, value", [("weekly_run.max_papers", "30"), ("usage.weekly_max", "55"),
                                        ("discovery_run.weekday", "Saturday"), ("control.max_concepts", "20")])
def test_a_key_in_a_table(files: Tuple[Path, Path], key: str, value: str) -> None:
    config, _ = files
    before = _set(files, key, value)
    after = config.read_text(encoding="utf-8")
    assert _changed(before, after) == {key}
    assert len(before.splitlines()) == len(after.splitlines())


def test_a_task_cap_commented_under_its_table_header_goes_into_that_table(files: Tuple[Path, Path]) -> None:
    config, _ = files
    before = _set(files, "usage.triage.weekly_max", "50")
    after = config.read_text(encoding="utf-8")
    assert _changed(before, after) == {"usage.triage.weekly_max"}
    raw = tomllib.loads(after)
    assert raw["usage"]["triage"]["weekly_max"] == 50 and raw["usage"]["weekly_max"] == 60


@pytest.mark.parametrize("key, why", [(next(iter(MOVED)), "moved"), (RETIRED[0], "retired"),
                                      ("hf_token", "by hand"), ("scholar_imap_user", "by hand"),
                                      ("scholar_imap_hosts", "by hand"), ("no_such_key", "unknown key")])
def test_refused_keys_write_nothing(files: Tuple[Path, Path], key: str, why: str) -> None:
    config, _ = files
    before = config.read_text(encoding="utf-8")
    code, out = _run(["set", key, "1", "--apply"], files)
    assert code == 2 and why in out
    assert config.read_text(encoding="utf-8") == before
    assert not (config.parent / "data" / "config-backups").exists()


def _current(row: Dict[str, Any]) -> Any:
    """The value to write back: the one config.toml holds, else the one the code uses."""
    return row["value"] if row["set"] else row["in_force"]


@pytest.mark.parametrize("key", settable())
def test_every_settable_key_round_trips_its_own_value(files: Tuple[Path, Path], key: str) -> None:
    config, _ = files
    rows = _show(files)
    row = rows.get(key)
    if row is None:
        # A task's own cap table the template does not mention: the code's value is the [usage] default.
        row = {"set": False, "in_force": rows[f"usage.{key.rsplit('.', 1)[1]}"]["in_force"]}
    value = _current(row)
    if value is None:
        value = ""   # a key whose default is no value at all: written empty, which means the same
    before = config.read_text(encoding="utf-8")
    code, out = _run(["set", key, json.dumps(value), "--apply"], files)
    assert code == 0, out
    after = config.read_text(encoding="utf-8")
    load_config(config)
    assert _changed(before, after) <= {key}
    again = _show(files)[key]
    assert again["set"] is True
    assert again["in_force"] == row["in_force"], (again["in_force"], row["in_force"])


# ---- the app's fixture -------------------------------------------------------------------------------------------

APP_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "app" / "config.json"
# Where the app's other fixtures say the install lives.
EXAMPLE_HOME = "/home/example"


def app_fixture(tmp: Path) -> str:
    """What `zotwise config show --json` prints for a config made from the real template, with every path of the
    machine it ran on written as /home/example so the fixture names no real person or folder. One synthetic key
    is filled so the app has a secret that reads `set`; no address is set, as none may appear in a fixture."""
    for name in ("vault", "data", "Zotero", "zotwise"):
        (tmp / name).mkdir(exist_ok=True)
    example = tmp / "zotwise" / "config.example.toml"
    example.write_text(TEMPLATE, encoding="utf-8")
    config = tmp / "zotwise" / "config.toml"
    text = made_from_template(TEMPLATE, tmp)
    config.write_text(re.sub(r'^openalex_api_key = ""', 'openalex_api_key = "synthetic"', text, flags=re.M),
                      encoding="utf-8")
    out = io.StringIO()
    assert config_main(["show", "--json"], out, config, example) == 0
    shown = out.getvalue()
    for real in sorted({str(tmp.resolve()), str(tmp)}, key=len, reverse=True):
        shown = shown.replace(real, EXAMPLE_HOME)
    # The fixtures are kept at one space of indent, as the others in that folder are.
    return json.dumps(json.loads(shown), ensure_ascii=False, indent=1) + "\n"


def test_the_app_fixture_has_the_shape_config_show_prints(tmp_path: Path) -> None:
    """Keys and fields only: the template's comment wording changes often, and the fixture need not follow it."""
    made = json.loads(app_fixture(tmp_path))
    kept = json.loads(APP_FIXTURE.read_text(encoding="utf-8"))
    assert set(kept) == set(made)
    assert [r["key"] for r in kept["keys"]] == [r["key"] for r in made["keys"]]
    assert all(set(r) == set(made["keys"][0]) for r in kept["keys"])


if __name__ == "__main__":
    # Regenerates the app's fixture: uv run python tests/test_config_real_template.py
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        APP_FIXTURE.write_text(app_fixture(Path(folder)), encoding="utf-8")
    print(f"wrote {APP_FIXTURE}")


def test_an_uncommented_example_keeps_its_inline_comment_only_for_the_examples_own_value(
        files: Tuple[Path, Path]) -> None:
    # The template's inline comment describes the example value; beside another value it would mislead.
    config, _ = files
    _set(files, "discovery_learned", '"off"')
    assert 'discovery_learned = "off"' in config.read_text(encoding="utf-8").splitlines()
    _set(files, "discovery_learned_model", '"logistic"')
    line = next(x for x in config.read_text(encoding="utf-8").splitlines()
                if x.startswith("discovery_learned_model ="))
    assert line.endswith('# or "boosted"'), line
