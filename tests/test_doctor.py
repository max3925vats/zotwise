"""`zotwise doctor`: each check with fakes for commands, Zotero and the clock of processes."""

import dataclasses
import hashlib
import io
import json
import os
import shutil

import pytest

from zotwise.config import REPO_ROOT, account_tag, load_config
from zotwise.doctor import checks as c
from zotwise.doctor.command import doctor_main, run_checks
from zotwise.doctor.pins import PINNED_HASHES
from zotwise.experiment.plan import skill_hash
from zotwise.launch_agents import STOP_GRACE_SECONDS

ADDRESS = "alerts@example.com"


def probes(tmp_path, keychain=True, claude=True, zotero=True, alive=True, macos=True, writes="yes"):
    def run(cmd):
        if list(cmd[:3]) == ["claude", "auth", "status"]:
            return (0, '{"loggedIn": true, "authMethod": "claude.ai"}') if claude else (1, "")
        if cmd[:1] == ["claude"]:
            return (0, "9.9.9 (Claude Code)") if claude else (1, "broken")
        if cmd[:1] == ["security"]:
            return (0 if keychain else 44), ""
        raise AssertionError(f"unexpected command {cmd}")
    return c.Probes(run=run, http_ok=lambda url: zotero, which=lambda name: "/bin/claude" if claude else None,
                    alive=lambda pid: alive, started=lambda pid: None, home=tmp_path / "home", is_macos=macos,
                    local_writes=lambda root: writes)


def write_config(tmp_path, extra=""):
    vault, data = tmp_path / "vault", tmp_path / "data"
    vault.mkdir(exist_ok=True)
    data.mkdir(exist_ok=True)
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "{vault}"\ndata_dir = "{data}"\n'
                    f'zotero_api = "http://localhost:23119/api/users/0"\n{extra}')
    return path


def skill_root(tmp_path):
    root = tmp_path / "repo"
    shutil.copytree(REPO_ROOT / "skill", root / "skill", ignore=shutil.ignore_patterns("__pycache__"))
    return root


def by_name(found, name):
    return [x for x in found if x.name == name]


def test_the_pins_table_matches_every_pinned_skill_folder():
    """A new pinned copy must come with its line in the table, or doctor would call it unknown."""
    for folder in sorted((REPO_ROOT / "skill").iterdir()):
        if folder.is_dir():
            words = (folder / "PINNED").read_text().split()
            if words[:3] == ["public", "variant", "of"]:
                # A public export rewrites SKILL.md; its PINNED carries that text's own hash instead.
                assert c._pinned(folder).status == c.OK, folder.name
                continue
            assert PINNED_HASHES.get(words[0]) == skill_hash(folder), folder.name


def test_a_ready_install_passes(tmp_path):
    out = io.StringIO()
    code = doctor_main([], out, probes(tmp_path), write_config(tmp_path, f'scholar_imap_user = "{ADDRESS}"\n'),
                       skill_root(tmp_path))
    text = out.getvalue()
    assert code == 0, text
    assert "fail" not in text.replace(", 0 fail", "")
    assert text.splitlines()[-1].startswith("doctor: ") and text.splitlines()[-1].endswith(" 0 fail")
    # Accounts are named by tag, never by address.
    assert ADDRESS not in text and account_tag(ADDRESS) in text


def test_a_missing_or_unfinished_config_fails(tmp_path):
    found, cfg = c.config(tmp_path / "config.toml")
    assert cfg is None and found[0].status == c.FAIL and "not found" in found[0].detail
    path = tmp_path / "config.toml"
    path.write_text('vault_root = "/path/to/your Obsidian vault"\ndata_dir = "d"\n'
                    '# crossref_mailto = "<your email address>"\n')
    found, cfg = c.config(path)
    assert cfg is None and found[0].status == c.FAIL and found[0].detail == "placeholders left on line 1"
    path.write_text('vault_root = "v"\ndata_dir = "d"\nno_such_key = 1\n')
    found, cfg = c.config(path)
    assert cfg is None and "no_such_key" in found[0].detail
    code = doctor_main([], io.StringIO(), probes(tmp_path), path, skill_root(tmp_path))
    assert code == 1


def test_the_example_config_fails_until_filled_in(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text((REPO_ROOT / "config.example.toml").read_text())
    found, cfg = c.config(path)
    assert cfg is None and "placeholders left" in found[0].detail


def test_folders_must_exist_and_take_a_file(tmp_path):
    assert c.writable("data_dir", tmp_path / "missing").status == c.FAIL
    assert c.writable("data_dir", tmp_path).status == c.OK
    assert list(tmp_path.iterdir()) == []   # the probe file is gone again
    locked = tmp_path / "ro"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        if os.access(locked, os.W_OK):
            pytest.skip("running as a user who can write anywhere")
        assert c.writable("vault_root", locked).status == c.FAIL
    finally:
        locked.chmod(0o700)


def test_claude_missing_or_broken_fails(tmp_path):
    assert c.claude_cli(probes(tmp_path, claude=False)).status == c.FAIL
    good = c.claude_cli(probes(tmp_path))
    assert good.status == c.OK and good.detail == "9.9.9 (Claude Code)"


def test_an_edited_pinned_skill_fails_and_an_unknown_version_warns(tmp_path):
    root = skill_root(tmp_path)
    (root / "skill" / "consolidate" / "SKILL.md").write_text("edited\n")
    (root / "skill" / "paper-triage" / "PINNED").write_text("paper-triage-v9.9.9 " + "0" * 40 + "\n")
    found = {x.name: x for x in c.skills(None, root)}
    assert found["skill consolidate"].status == c.FAIL
    assert found["skill paper-triage"].status == c.WARN
    assert found["skill summarize-concepts"].status == c.OK


def test_a_public_variant_is_checked_by_its_skill_md_hash(tmp_path):
    root = skill_root(tmp_path)
    folder = root / "skill" / "consolidate"
    text = b"public text\n"
    (folder / "SKILL.md").write_bytes(text)
    (folder / "PINNED").write_text(f"public variant of consolidate-v0.2.1 ({'a' * 40}) sha256 "
                                   f"{hashlib.sha256(text).hexdigest()}\n")
    assert c._pinned(folder).status == c.OK
    (folder / "SKILL.md").write_bytes(b"changed\n")
    assert c._pinned(folder).status == c.FAIL


def test_markdown_skill_folders_are_checked_only_when_used(tmp_path):
    root = skill_root(tmp_path)
    cfg = load_config(write_config(tmp_path))
    assert not [x for x in c.skills(cfg, root) if x.name.startswith("extract_")]
    md = tmp_path / "md"
    md.mkdir()
    (md / "SKILL.md").write_text("a lab draft\n")
    cfg = load_config(write_config(tmp_path, f'extract_input = "mixed"\nextract_md_skill_dir = "{md}"\n'
                                             f'extract_mixed_skill_dir = "{tmp_path / "none"}"\n'))
    found = {x.name: x for x in c.skills(cfg, root)}
    assert found["extract_md_skill_dir"].status == c.WARN
    assert found["extract_mixed_skill_dir"].status == c.FAIL


def test_zotero_is_skipped_under_no_zotero_and_fails_when_closed(tmp_path):
    cfg = load_config(write_config(tmp_path))
    assert c.zotero(cfg, probes(tmp_path, zotero=False), offline=True).status == c.SKIPPED
    assert c.zotero(cfg, probes(tmp_path, zotero=False), offline=False).status == c.FAIL
    assert c.zotero(cfg, probes(tmp_path), offline=False).status == c.OK


def test_a_lock_left_by_a_dead_process_warns_with_the_way_out(tmp_path):
    cfg = load_config(write_config(tmp_path))
    (cfg.data_dir / "library.lock").write_text("pid 999999 ingest since 2026-01-01\n")
    assert c.stale_locks(cfg.data_dir, probes(tmp_path, alive=True))[0].status == c.OK
    found = c.stale_locks(cfg.data_dir, probes(tmp_path, alive=False))
    assert found[0].status == c.WARN and "library.lock" in found[0].detail and "zotwise" in found[0].detail


def test_logs_over_the_limit_or_unslimmed_warn(tmp_path):
    cfg = load_config(write_config(tmp_path, "logs_warn_gb = 0.000001\n"))
    runs = cfg.data_dir / "logs" / "runs"
    runs.mkdir(parents=True)
    (runs / "x.log").write_bytes(b"x" * 4096)
    found = c.logs(cfg)
    assert [x.status for x in found] == [c.WARN] and "logs_warn_gb" in found[0].detail
    assert [x.status for x in c.logs(load_config(write_config(tmp_path)))] == [c.OK]


def test_optional_pieces_warn_naming_what_they_enable(tmp_path):
    cfg = load_config(write_config(tmp_path, f'scholar_imap_user = "{ADDRESS}"\n'))
    found = c.optional(cfg, probes(tmp_path, keychain=False))
    assert all(x.status == c.WARN for x in found)
    text = "\n".join(x.line() for x in found)
    assert "Batch API route" in text and account_tag(ADDRESS) in text and ADDRESS not in text
    assert "weekly_run.sh --install" in text and "discovery_run.sh --install" in text
    agents = tmp_path / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    _install_agents_at_config_times(cfg, agents)
    assert all(x.status == c.OK for x in c.optional(cfg, probes(tmp_path)))
    no_alerts = c.optional(load_config(write_config(tmp_path)), probes(tmp_path))
    assert by_name(no_alerts, "scholar alerts")[0].status == c.WARN
    assert [x.status for x in c.optional(cfg, probes(tmp_path, macos=False))] == [c.WARN]


def _install_agents_at_config_times(cfg, agents):
    """Plists that start each agent at the time the config gives it, as the install scripts write them."""
    import plistlib

    from zotwise.weekly_settings import WEEKDAYS
    for key, label, _, _ in c.LAUNCH_AGENTS:
        day, hhmm = c.configured_when(cfg, key).split()
        hour, minute = (int(x) for x in hhmm.split(":"))
        interval = {"Weekday": WEEKDAYS.index(day), "Hour": hour, "Minute": minute}
        (agents / f"{label}.plist").write_bytes(plistlib.dumps({"Label": label, "StartCalendarInterval": interval,
                                                               "ExitTimeOut": STOP_GRACE_SECONDS}))
    hour, minute = (int(x) for x in cfg.discovery_collect_time.split(":"))
    label = c.NIGHTLY[1]
    (agents / f"{label}.plist").write_bytes(plistlib.dumps(
        {"Label": label, "StartCalendarInterval": {"Hour": hour, "Minute": minute}, "ExitTimeOut": STOP_GRACE_SECONDS}))


def test_checks_needing_a_config_are_skipped_without_one(tmp_path):
    found = run_checks(True, probes(tmp_path), tmp_path / "config.toml", skill_root(tmp_path))
    names = {x.name for x in found}
    assert "config" in names and "claude" in names and "zotero" not in names and "logs" not in names


def test_quiet_keeps_the_summary_line(tmp_path):
    out = io.StringIO()
    doctor_main(["--no-zotero"], out, probes(tmp_path), write_config(tmp_path), skill_root(tmp_path))
    assert out.getvalue().splitlines()[-1].startswith("doctor: ")


def test_json_gives_every_check_and_the_summary(tmp_path):
    out = io.StringIO()
    code = doctor_main(["--json"], out, probes(tmp_path), write_config(tmp_path, f'scholar_imap_user = "{ADDRESS}"\n'),
                       skill_root(tmp_path))
    found = json.loads(out.getvalue())
    assert code == 0 and found["schema"] == 1
    assert {"status", "name", "detail", "fix"} == set(found["checks"][0])
    assert found["summary"]["ready"] is True and found["summary"]["fail"] == 0
    assert found["summary"]["text"].startswith("doctor: ")
    assert ADDRESS not in out.getvalue()


def test_an_agent_installed_at_another_time_than_the_config_warns(tmp_path):
    import plistlib

    cfg = load_config(write_config(tmp_path, '\n[discovery_run]\nweekday = "Saturday"\n'))
    agents = tmp_path / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    for _, label, _, _ in c.LAUNCH_AGENTS:
        # Installed at the old fixed times: Tuesday 18:30 and Sunday 06:00.
        day, hour, minute = (2, 18, 30) if "weekly" in label else (0, 6, 0)
        (agents / f"{label}.plist").write_bytes(plistlib.dumps(
            {"Label": label, "StartCalendarInterval": {"Weekday": day, "Hour": hour, "Minute": minute},
             "ExitTimeOut": STOP_GRACE_SECONDS}))
    found = c.launchd(cfg, tmp_path / "home")
    assert [x.status for x in found] == [c.OK, c.WARN]
    assert found[1].detail == ("the scheduled discovery installed for Sunday 06:00, config says Saturday 06:00: "
                               "`scripts/discovery_run.sh --install`")
    assert found[1].fix == "scripts/discovery_run.sh --install"


def test_two_starts_under_12_hours_apart_warn(tmp_path):
    cfg = load_config(write_config(tmp_path, '\n[discovery_run]\nweekday = "Wednesday"\ntime = "02:00"\n'))
    close = [x for x in c.launchd(cfg, tmp_path / "home") if "starts" in x.detail]
    assert len(close) == 1 and close[0].status == c.WARN
    assert "Wednesday 02:00" in close[0].detail and "Tuesday 18:30" in close[0].detail
    assert "Sunday 06:00" in close[0].detail


# The collection ticked papers are added to.

def _inventory_with(tmp_path, collections):
    data = tmp_path / "data" / "zotero"
    data.mkdir(parents=True, exist_ok=True)
    (data / "inventory.json").write_text(json.dumps({"items": [], "collections": collections}))


def _add_checks(tmp_path, extra, writes="yes", keychain=True):
    from zotwise.config import load_config
    from zotwise.doctor import discovery_checks as dc
    cfg = load_config(write_config(tmp_path, extra))
    return dc.add_collection(cfg, probes(tmp_path, keychain=keychain, writes=writes), offline=False)


def test_add_collection_off_and_ok(tmp_path):
    found = _add_checks(tmp_path, 'discovery_add_collection = ""\n')
    assert [(x.status, x.name) for x in found] == [("ok", "add ticked")]
    # No Zotero snapshot yet: there is nothing to look the default add collection up in, so no "not found" line
    # (add-ticked creates it when missing either way); a line saying it was not checked, then the writes line.
    found = _add_checks(tmp_path, "")
    assert not [x for x in found if "not found" in x.detail]
    assert [(x.status, x.detail) for x in found][-1] == ("ok", "Zotero takes local writes and a key is in the Keychain (not tried)")


def test_add_collection_inside_reference_is_an_ok_inbox_outside_scope_warns(tmp_path):
    _inventory_with(tmp_path, [{"key": "REF", "name": "Learning", "parent_key": None},
                               {"key": "ADD", "name": "zotwise discovery", "parent_key": "REF"},
                               {"key": "WORK", "name": "Work", "parent_key": None}])
    found = _add_checks(tmp_path, 'discovery_reference_collections = ["Learning"]\nscope_collections = ["Work"]\n')
    warned = [x.detail for x in found if x.status == "warn"]
    ok = [x.detail for x in found if x.status == "ok"]
    assert any("inside a Reference collection, an inbox" in d for d in ok)
    assert not any("Reference" in d for d in warned)
    assert any("not inside scope_collections" in d for d in warned)


def test_a_misspelled_add_collection_says_add_ticked_will_create_it(tmp_path):
    _inventory_with(tmp_path, [{"key": "WORK", "name": "Work", "parent_key": None}])
    found = _add_checks(tmp_path, 'discovery_add_collection = "Pendng Imports"\n')
    notes = [x for x in found if "not found" in x.detail]
    assert [(x.status, x.detail) for x in notes] == [
        ("ok", 'add collection "Pendng Imports" not found; add-ticked will create it')]


def test_an_existing_add_collection_gets_no_not_found_line(tmp_path):
    _inventory_with(tmp_path, [{"key": "PI", "name": "Pending Imports", "parent_key": None}])
    found = _add_checks(tmp_path, 'discovery_add_collection = "Pending Imports"\n')
    assert not [x for x in found if "not found" in x.detail]


def test_local_writes_unavailable_or_no_key_warns(tmp_path):
    assert _add_checks(tmp_path, "", writes="no")[-1].status == "warn"
    assert "not answer" in _add_checks(tmp_path, "", writes="down")[-1].detail
    nokey = _add_checks(tmp_path, "", keychain=False)[-1]
    assert nokey.status == "warn" and nokey.fix == "zotwise zotero authorize"


# What each ok line claims, worded so a reader takes it the way the code means it.

def test_the_add_collection_note_says_to_move_a_paper_out_once_its_pdf_arrives(tmp_path):
    """A paper in any Reference collection stays a Reference paper whatever else it is in, so filing it in a
    second collection is not enough: it has to leave the add collection."""
    _inventory_with(tmp_path, [{"key": "REF", "name": "Reference", "parent_key": None},
                               {"key": "ADD", "name": "Pending Imports", "parent_key": "REF"}])
    found = _add_checks(tmp_path, 'discovery_reference_collections = ["Reference"]\n'
                                  'discovery_add_collection = "Pending Imports"\n')
    note = [x for x in found if x.name == "add ticked"]
    assert len(note) == 1 and note[0].status == "ok"
    assert "move" in note[0].detail and "out of 'Pending Imports'" in note[0].detail
    assert "PDF" in note[0].detail
    assert "stays a Reference paper" in note[0].detail
    assert "file them in a collection of your own" not in note[0].detail


def test_zotero_writes_says_the_key_is_in_the_keychain_and_was_not_tried(tmp_path):
    """Doctor only finds the Keychain item; it never sends a request with the key, so a revoked key still passes."""
    found = _add_checks(tmp_path, "")[-1]
    assert found.status == "ok" and found.name == "zotero writes"
    assert "a key is in the Keychain (not tried)" in found.detail


def test_claude_login_says_signed_in_and_not_tried_as_zotero_writes_does(tmp_path):
    """Doctor reads only the sign-in flags; it never starts a session, and the line says so the same way."""
    found = c.claude_login(probes(tmp_path))
    assert found.status == "ok" and found.detail.startswith("signed in (not tried)")
    assert "claude.ai" in found.detail


def test_the_zotero_write_check_asks_the_host_and_port_of_zotero_api(tmp_path):
    from zotwise.config import load_config
    from zotwise.doctor import discovery_checks as dc
    asked = []
    p = dataclasses.replace(probes(tmp_path), local_writes=lambda root: asked.append(root) or "yes")
    cfg = load_config(write_config(tmp_path).parent / "config.toml")
    cfg = dataclasses.replace(cfg, zotero_api="http://localhost:23120/api/users/0")
    dc.add_collection(cfg, p, offline=False)
    assert asked == ["http://localhost:23120/api/"]


def test_a_lock_held_by_a_live_process_names_its_holder_and_stays_ok(tmp_path):
    cfg = load_config(write_config(tmp_path))
    (cfg.data_dir / "library.lock").write_text("pid 4242 ingest since 2026-01-01\n")
    found = c.stale_locks(cfg.data_dir, probes(tmp_path, alive=True))
    assert [x.status for x in found] == [c.OK]
    assert found[0].detail == "library.lock held by pid 4242 ingest since 2026-01-01"
    # No lock file at all: nothing held and nothing stale.
    (cfg.data_dir / "library.lock").unlink()
    assert [x.detail for x in c.stale_locks(cfg.data_dir, probes(tmp_path))] == ["none held, none left by a dead "
                                                                                 "process"]


def test_logs_say_transcripts_are_kept_in_full_when_that_setting_is_on(tmp_path):
    """With keep_full_transcripts on, nothing is slimmed, so the line must not claim the transcripts are."""
    found = c.logs(load_config(write_config(tmp_path, "keep_full_transcripts = true\n")))
    assert [x.status for x in found] == [c.OK]
    assert "transcripts kept in full (keep_full_transcripts)" in found[0].detail
    assert "slimmed" not in found[0].detail
    assert "transcripts slimmed" in c.logs(load_config(write_config(tmp_path)))[0].detail


def test_an_installed_agent_whose_time_cannot_be_read_warns(tmp_path):
    """An unreadable plist says nothing about when launchd starts the run, so the config's time is not printed as
    though it were installed."""
    cfg = load_config(write_config(tmp_path))
    agents = tmp_path / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    for _, label, _, _ in (*c.LAUNCH_AGENTS, c.NIGHTLY):
        (agents / f"{label}.plist").write_text("not a plist")
    found = c.launchd(cfg, tmp_path / "home") + c.nightly(cfg, tmp_path / "home")
    assert [x.status for x in found] == [c.WARN, c.WARN, c.WARN]
    assert all("start time cannot be read" in x.detail for x in found)
    assert found[0].fix == "scripts/weekly_run.sh --install"


def test_an_empty_arxiv_contact_is_a_warning_and_the_address_is_never_shown(tmp_path):
    # arXiv may refuse a client that names no contact, so an empty arxiv_mailto is a warn, offline too.
    root = skill_root(tmp_path)
    found = run_checks(True, probes(tmp_path), write_config(tmp_path), root)
    arxiv = by_name(found, "arxiv contact")
    assert [x.status for x in arxiv] == [c.WARN] and "arxiv_mailto" in arxiv[0].detail
    found = run_checks(True, probes(tmp_path), write_config(tmp_path, f'arxiv_mailto = "{ADDRESS}"\n'), root)
    arxiv = by_name(found, "arxiv contact")
    assert [x.status for x in arxiv] == [c.OK] and ADDRESS not in arxiv[0].line()


def test_an_old_empty_lock_is_named_as_cleared_by_the_next_run_not_held(tmp_path):
    cfg = load_config(write_config(tmp_path))
    lock = cfg.data_dir / "library.lock"
    lock.write_text("")
    # A fresh empty file may be a run about to write its id, so it still counts as held.
    assert [x.detail for x in c.stale_locks(cfg.data_dir, probes(tmp_path))] == ["library.lock held by an empty "
                                                                                 "lock file"]
    old = lock.stat().st_mtime - 120
    os.utime(lock, (old, old))
    found = c.stale_locks(cfg.data_dir, probes(tmp_path))
    assert [x.status for x in found] == [c.WARN]
    assert "held" not in found[0].detail and "next" in found[0].detail and "empty" in found[0].detail


def test_the_reference_line_says_which_snapshot_it_counted(tmp_path):
    # The count is only as fresh as the last inventory: the line gives that snapshot's day.
    import os
    from datetime import datetime
    from zotwise.config import load_config
    from zotwise.doctor import discovery_checks as dc
    data = tmp_path / "data" / "zotero"
    data.mkdir(parents=True, exist_ok=True)
    inventory = data / "inventory.json"
    inventory.write_text(json.dumps({"items": [{"item_key": "A", "collections": ["REF"]}, {"item_key": "B"}],
                                     "collections": [{"key": "REF", "name": "Reference", "parent_key": None}]}))
    at = datetime(2026, 12, 10, 12, 0).timestamp()
    os.utime(inventory, (at, at))
    cfg = load_config(write_config(tmp_path, 'discovery_reference_collections = ["Reference"]\n'))
    found = dc.reference(cfg)
    assert [x.status for x in found] == ["ok"]
    assert "1 of 2 library papers" in found[0].detail and "Zotero snapshot of 2026-12-10" in found[0].detail


# An agent installed before its plist carried ExitTimeOut gets launchd's default grace (20 s) on a stop, which may
# cut the run's note and notification: installing it again writes the 60 s.

def _agents_without_grace(tmp_path, cfg, drop):
    import plistlib
    agents = tmp_path / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    _install_agents_at_config_times(cfg, agents)
    for label in drop:
        plist = agents / f"{label}.plist"
        data = plistlib.loads(plist.read_bytes())
        data.pop("ExitTimeOut")
        plist.write_bytes(plistlib.dumps(data))


def test_an_installed_agent_without_the_stop_grace_warns_with_the_install_command(tmp_path):
    cfg = load_config(write_config(tmp_path, "discovery_collect_nightly = true\n"))
    _agents_without_grace(tmp_path, cfg, ["com.zotwise.weekly"])
    found = c.launchd(cfg, tmp_path / "home")
    weekly = found[0]
    assert weekly.status == c.WARN and weekly.fix == "scripts/weekly_run.sh --install"
    assert "ExitTimeOut" in weekly.detail and "while no run is going" in weekly.detail
    assert found[1].status == c.OK
    assert all(x.status == c.OK for x in c.nightly(cfg, tmp_path / "home"))


def test_the_discovery_and_nightly_agents_without_the_stop_grace_warn_too(tmp_path):
    cfg = load_config(write_config(tmp_path, "discovery_collect_nightly = true\n"))
    _agents_without_grace(tmp_path, cfg, ["com.zotwise.discovery", "com.zotwise.collect"])
    found = c.launchd(cfg, tmp_path / "home") + c.nightly(cfg, tmp_path / "home")
    assert [x.status for x in found] == [c.OK, c.WARN, c.WARN]
    assert found[1].fix == "scripts/discovery_run.sh --install"
    assert found[2].fix == "scripts/discovery_run.sh --install-nightly"


def test_the_stop_grace_is_read_from_the_home_given_never_the_real_one(tmp_path):
    cfg = load_config(write_config(tmp_path))
    found = c.launchd(cfg, tmp_path / "home")
    assert all("not installed" in x.detail for x in found if x.status == c.WARN)


# With no Zotero snapshot, the add collection's place cannot be looked up: the check says it was not checked and
# what makes it checkable, rather than staying silent. It never asks Zotero itself.

def test_the_add_collection_with_no_snapshot_says_it_was_not_checked(tmp_path):
    found = _add_checks(tmp_path, 'discovery_add_collection = "Pending Imports"\n')
    note = [x for x in found if x.name == "add ticked"]
    assert len(note) == 1 and note[0].status == c.WARN
    assert "not checked" in note[0].detail and "zotwise zotero inventory" in note[0].detail
    assert note[0].fix == "zotwise zotero inventory"


def test_the_add_collection_with_no_snapshot_reads_no_zotero_under_no_zotero(tmp_path):
    from zotwise.doctor import discovery_checks as dc
    asked = []
    p = dataclasses.replace(probes(tmp_path), local_writes=lambda root: asked.append(root) or "yes",
                            http_ok=lambda url: asked.append(url) or True)
    cfg = load_config(write_config(tmp_path, 'discovery_add_collection = "Pending Imports"\n'))
    found = dc.add_collection(cfg, p, offline=True)
    assert asked == []
    assert [x.status for x in found] == [c.WARN, c.SKIPPED]
    assert "not checked" in found[0].detail


def test_with_no_snapshot_the_add_collection_is_not_called_outside_scope(tmp_path):
    # Its place is unknown without a snapshot, so the scope warning, which needs it, is not given either.
    found = _add_checks(tmp_path, 'discovery_add_collection = "Pending Imports"\nscope_collections = ["Work"]\n')
    assert not [x for x in found if "scope_collections" in x.detail]
    assert any("not checked" in x.detail for x in found)
