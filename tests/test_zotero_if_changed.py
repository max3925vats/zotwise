"""`zotero inventory --if-changed`: one small version request, a new snapshot only when the library moved, and quiet
exit 0 with no run log when Zotero does not answer, nothing changed, or the library lock is held. Snapshot writes
are atomic: a reader sees the old file or the new one, never part of one."""

import json
import os
import threading
import urllib.parse
from pathlib import Path

import pytest

from zotwise import cli
from zotwise.lock import LIBRARY, lock_path
from zotwise.zotero import api
from zotwise.zotero.command import _write_json, run_if_changed

from test_zotero_inventory import make_env


@pytest.fixture()
def env(tmp_path: Path):
    return make_env(tmp_path)


class VersionedApi:
    """The fixture library, plus the versions endpoint as Zotero 7 serves it: a JSON object of item key to version,
    with the library's Last-Modified-Version in the headers."""

    def __init__(self, env, version: int):
        self.full = env["fake"]
        self.full.lib["last_modified_version"] = version
        self.version = version
        self.urls = []

    def __call__(self, url: str):
        self.urls.append(url)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        if q.get("format") == "versions":
            return ({"Last-Modified-Version": str(self.version), "Total-Results": "4"},
                    {"ITEMAAAA": self.version})
        return self.full(url)


def _snapshot(env, version: int) -> Path:
    path = env["data_dir"] / "zotero" / "inventory.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"library_version": version, "items": [], "collections": []}))
    return path


def _runs_dir(env) -> Path:
    return env["data_dir"] / "logs" / "runs"


def test_unchanged_version_asks_once_and_writes_nothing(env):
    path = _snapshot(env, 39)
    before = path.read_bytes()
    fake = VersionedApi(env, 39)
    assert run_if_changed(env["cfg"], fetch=fake, probe=fake) == 0
    assert len(fake.urls) == 1 and "format=versions" in fake.urls[0] and "limit=1" in fake.urls[0]
    assert path.read_bytes() == before
    assert not _runs_dir(env).exists()


def test_changed_version_retakes_the_snapshot(env):
    path = _snapshot(env, 12)
    fake = VersionedApi(env, 39)
    assert run_if_changed(env["cfg"], fetch=fake, probe=fake) == 0
    inv = json.loads(path.read_text())
    assert inv["library_version"] == 39 and [i["item_key"] for i in inv["items"]] == ["ITEMAAAA", "ITEMBBBB",
                                                                                       "ITEMCCCC"]


def test_no_snapshot_yet_counts_as_changed(env):
    fake = VersionedApi(env, 39)
    assert run_if_changed(env["cfg"], fetch=fake, probe=fake) == 0
    assert json.loads((env["data_dir"] / "zotero" / "inventory.json").read_text())["library_version"] == 39


def test_zotero_down_is_quiet_and_exit_0(env, capsys):
    path = _snapshot(env, 12)
    before = path.read_bytes()

    def refuse(url):
        raise api.ZoteroUnreachable("no answer")
    assert run_if_changed(env["cfg"], fetch=refuse, probe=refuse) == 0
    assert path.read_bytes() == before
    assert capsys.readouterr().out == ""
    assert not _runs_dir(env).exists()


def test_lock_held_is_quiet_and_never_asks_zotero(env, capsys):
    path = _snapshot(env, 12)
    before = path.read_bytes()
    fake = VersionedApi(env, 39)
    # Another live process (this test's parent) holds the library lock, as an ingest would.
    env["data_dir"].mkdir(parents=True, exist_ok=True)
    lock_path(env["data_dir"], LIBRARY).write_text(f"pid {os.getppid()} ingest 20261217T090000Z-ingest\n")
    assert run_if_changed(env["cfg"], fetch=fake, probe=fake) == 0
    assert fake.urls == [] and path.read_bytes() == before
    assert capsys.readouterr().out == ""


def test_the_cli_keeps_no_run_log_when_nothing_changed(env, monkeypatch):
    _snapshot(env, 39)
    fake = VersionedApi(env, 39)
    monkeypatch.setattr(cli, "load_config", lambda: env["cfg"])
    monkeypatch.setattr("zotwise.zotero.command.http_fetch", fake)
    monkeypatch.setattr("zotwise.zotero.command.probe_fetch", fake)
    assert cli.main(["zotero", "inventory", "--if-changed"]) == 0
    assert not _runs_dir(env).exists()


def test_the_cli_keeps_a_run_log_when_it_retakes_the_snapshot(env, monkeypatch):
    _snapshot(env, 12)
    fake = VersionedApi(env, 39)
    monkeypatch.setattr(cli, "load_config", lambda: env["cfg"])
    monkeypatch.setattr("zotwise.zotero.command.http_fetch", fake)
    monkeypatch.setattr("zotwise.zotero.command.probe_fetch", fake)
    assert cli.main(["zotero", "inventory", "--if-changed"]) == 0
    assert [p.name for p in _runs_dir(env).iterdir()]


@pytest.mark.parametrize("argv", [["index", "--if-changed"], ["zotero", "authorize", "--if-changed"]])
def test_if_changed_belongs_to_zotero_inventory_only(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2
    assert "--if-changed" in capsys.readouterr().err


def test_a_reader_never_sees_half_a_snapshot(tmp_path):
    path = tmp_path / "inventory.json"
    big = {"library_version": 1, "items": [{"item_key": f"K{i:07d}", "title": "x" * 200} for i in range(3000)]}
    _write_json(path, big)
    stop = threading.Event()
    seen, torn = [], []

    def read():
        while not stop.is_set():
            try:
                seen.append(json.loads(path.read_text())["library_version"])
            except ValueError as exc:
                torn.append(exc)
    reader = threading.Thread(target=read)
    reader.start()
    try:
        for v in range(2, 12):
            _write_json(path, {**big, "library_version": v})
    finally:
        stop.set()
        reader.join()
    assert not torn
    assert seen and set(seen) <= set(range(1, 12))
    assert not [p for p in os.listdir(tmp_path) if p != "inventory.json"]


def _holders(env) -> list:
    """The holder words each take in the lock history recorded."""
    found = sorted((env["data_dir"] / "logs" / "lock_history").glob("*.jsonl"))
    rows = [json.loads(line) for path in found for line in path.read_text().splitlines() if line.strip()]
    return [r["holder"] for r in rows if r["event"] == "take"]


def test_the_check_records_its_own_holder_and_a_typed_inventory_keeps_the_plain_one(env):
    from zotwise.zotero.command import run_inventory
    _snapshot(env, 12)
    fake = VersionedApi(env, 39)
    assert run_if_changed(env["cfg"], fetch=fake, probe=fake) == 0
    assert run_inventory(env["cfg"], fake) == 0
    assert _holders(env) == ["zotero inventory --if-changed", "zotero inventory"]
