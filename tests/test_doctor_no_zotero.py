"""`doctor --no-zotero` skips only the Zotero checks, prints them as skipped (never ok), and still checks the
claude sign-in; `--offline` is its hidden alias, kept for old notes."""

import io
import json

import pytest

from test_doctor import probes, skill_root, write_config
from zotwise import cli
from zotwise.control.actions import actions
from zotwise.doctor import checks as c
from zotwise.doctor.command import doctor_main

ZOTERO_CHECKS = {"zotero", "zotero writes"}


def _json(tmp_path, *flags, **probe):
    out = io.StringIO()
    cfg = write_config(tmp_path, 'discovery_add_collection = "Pending Imports"\n')
    code = doctor_main([*flags, "--json"], out, probes(tmp_path, **probe), cfg, skill_root(tmp_path))
    return code, json.loads(out.getvalue())


@pytest.mark.parametrize("flag", ["--no-zotero", "--offline"])
def test_the_zotero_checks_are_skipped_not_ok(tmp_path, flag):
    code, found = _json(tmp_path, flag, zotero=False, writes="down")
    by = {x["name"]: x for x in found["checks"]}
    assert {n: by[n]["status"] for n in ZOTERO_CHECKS} == {n: "skipped" for n in ZOTERO_CHECKS}
    assert all("--no-zotero" in by[n]["detail"] for n in ZOTERO_CHECKS)
    assert code == 0 and found["summary"]["skipped"] == 2 and found["summary"]["ready"] is True
    assert "2 skipped" in found["summary"]["text"]


def test_the_claude_sign_in_is_still_checked(tmp_path):
    _, found = _json(tmp_path, "--no-zotero", claude=False)
    by = {x["name"]: x for x in found["checks"]}
    assert by["claude login"]["status"] == c.FAIL


def test_the_plain_line_says_skipped(tmp_path):
    out = io.StringIO()
    doctor_main(["--no-zotero"], out, probes(tmp_path), write_config(tmp_path), skill_root(tmp_path))
    line = next(x for x in out.getvalue().splitlines() if " zotero: " in x)
    assert line.startswith("skipped") and not line.startswith("ok")


def test_help_names_no_zotero_and_hides_offline(capsys):
    with pytest.raises(SystemExit):
        cli.main(["doctor", "--help"])
    text = capsys.readouterr().out
    assert "--no-zotero" in text and "--offline" not in text
    # The help says what the command writes: nothing, apart from a writability probe.
    assert "reads only, apart from a writability probe" in " ".join(text.split())


def test_the_command_list_says_the_same_about_doctor():
    # The command list of `zotwise` (its module text) words doctor's writes as its own help does.
    assert "reads only, apart from a writability probe" in " ".join((cli.__doc__ or "").replace("#", " ").split())


def test_the_app_action_says_no_zotero():
    names = {a.name: a for a in actions()}
    action = names["doctor.no_zotero"]
    assert action.fixed == ("--no-zotero",) and "doctor.offline" not in names
