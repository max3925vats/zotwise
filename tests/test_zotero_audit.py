"""Zotero inventory: a stable sort and a version check with one retry, paging by Total-Results, a reply
that is not JSON, only PDFs hashed with unchanged hashes reused, and smaller details."""

import io
import json
import os
import urllib.parse
from pathlib import Path

import pytest

from zotwise import cli
from zotwise.config import Config, ConfigError, load_config
from zotwise.zotero import api, files
from zotwise.zotero.command import run_inventory

from test_zotero_inventory import make_env


@pytest.fixture()
def env(tmp_path: Path):
    return make_env(tmp_path)


def _run(env, fetch=None):
    out = io.StringIO()
    code = run_inventory(env["cfg"], fetch=fetch or env["fake"], page_size=2, out=out)
    path = env["data_dir"] / "zotero" / "inventory.json"
    return code, out.getvalue(), (json.loads(path.read_text()) if path.exists() else None)


# A stable sort, and a library that changes during the read is read again once, else refused.

def test_every_page_is_requested_in_a_stable_order(env):
    _run(env)
    for url in env["fake"].urls:
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        assert q["sort"] == "dateAdded" and q["direction"] == "asc"


class Changing:
    """The fake API, with the library version moving on during the first `bad_reads` reads."""

    def __init__(self, fake, bad_reads: int):
        self.fake, self.bad_reads, self.calls = fake, bad_reads, 0

    def __call__(self, url):
        headers, body = self.fake(url)
        self.calls += 1
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        read = (self.calls - 1) // 8           # 8 requests per full read of the fixture at 2 per page
        if read < self.bad_reads and q["start"] == "2" and "itemType" not in q and "collections" not in url:
            headers = {**headers, "Last-Modified-Version": "40"}
        return headers, body


def test_a_version_change_during_the_read_is_read_again_once(env):
    fetch = Changing(env["fake"], bad_reads=1)
    code, _, inv = _run(env, fetch)
    assert code == 0 and inv["library_versions_seen"] == [39] and fetch.calls == 16


def test_a_library_that_keeps_changing_is_refused_writing_nothing(env):
    code, text, inv = _run(env, Changing(env["fake"], bad_reads=2))
    assert code == 1 and inv is None and "changed while it was read" in text


def test_a_count_that_disagrees_with_total_results_is_refused(env):
    fake = env["fake"]

    def short(url):
        headers, body = fake(url)
        if "items/top" in url:
            headers = {**headers, "Total-Results": "9"}
        return headers, body

    code, text, inv = _run(env, short)
    assert code == 1 and inv is None and "Total-Results" in text


# Total-Results drives paging; a short page does not end it.

def test_a_short_page_does_not_end_paging_while_total_results_says_more():
    pages = {0: [1], 1: [2, 3], 3: [4]}

    def fetch(url):
        start = int(dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))["start"])
        return {"Total-Results": "4"}, pages[start]

    records, _ = api.fetch_all(fetch, "http://x", "items/top", page_size=2)
    assert records == [1, 2, 3, 4]


# A 200 that is not JSON takes the unreachable path (exit 2), not a traceback.

def test_a_reply_that_is_not_json_is_unreachable(monkeypatch):
    class Resp(io.BytesIO):
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(api.urllib.request, "urlopen", lambda url, timeout: Resp(b"<html>busy</html>"))
    with pytest.raises(api.ZoteroUnreachable, match="not JSON"):
        api.http_fetch("http://127.0.0.1:23119/api/users/0/items/top")


# Only PDFs are hashed; an unchanged PDF's hash is reused.

def _snapshot_attachment(env) -> None:
    folder = env["storage"] / "HTML0001"
    folder.mkdir()
    (folder / "page.html").write_text("<html>snapshot</html>")
    env["fake"].lib["attachments"].append({"key": "HTML0001", "version": 5, "data": {
        "key": "HTML0001", "itemType": "attachment", "parentItem": "ITEMAAAA", "linkMode": "imported_url",
        "contentType": "text/html", "filename": "page.html"}})


def test_only_pdfs_are_hashed(env):
    _snapshot_attachment(env)
    _, _, inv = _run(env)
    html = next(a for i in inv["items"] for a in i["attachments"] if a["attachment_key"] == "HTML0001")
    assert html["exists"] is True and html["size"] == len("<html>snapshot</html>") and html["sha256"] is None


def test_unchanged_pdf_hashes_are_reused_and_a_touched_file_is_hashed_again(env, monkeypatch):
    _, _, first = _run(env)
    hashed = []
    real = files._hash

    def spy(path):
        hashed.append(Path(path).name)
        return real(path)

    monkeypatch.setattr(files, "_hash", spy)
    _, _, second = _run(env)
    assert hashed == [] and second["items"] == first["items"]
    target = env["storage"] / "PDFA0001" / "a one.pdf"
    os.utime(target, ns=(target.stat().st_atime_ns, target.stat().st_mtime_ns + 5_000_000_000))
    _run(env)
    assert hashed == ["a one.pdf"]


def test_a_bumped_attachment_version_is_hashed_again_with_size_and_mtime_unchanged(env, monkeypatch):
    att = next(a for a in env["fake"].lib["attachments"] if a["key"] == "PDFA0001")
    att["version"] = 1                     # every local API record carries its version
    _run(env)
    hashed = []
    real = files._hash

    def spy(path):
        hashed.append(Path(path).name)
        return real(path)

    monkeypatch.setattr(files, "_hash", spy)
    # Zotero raises an attachment's version when it changes the record; the file on disk is as it was.
    _run(env)
    assert hashed == []                    # same version: reused
    att["version"] = 2
    _run(env)
    assert hashed == ["a one.pdf"]


# Smaller inventory details.

def test_library_version_is_the_newest_seen():
    from zotwise.zotero.inventory import library_version
    assert library_version([39, 41, 40]) == 41 and library_version([]) is None


def test_mailto_is_not_in_the_config_repr():
    assert "me@example.com" not in repr(Config(vault_root=Path("v"), data_dir=Path("d"),
                                               crossref_mailto="me@example.com"))


def test_zotero_inventory_refuses_dry_run(monkeypatch):
    monkeypatch.setattr(cli, "run_inventory", lambda cfg: pytest.fail("ran a real inventory"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["zotero", "inventory", "--dry-run"])
    assert exc.value.code == 2


def test_relative_paths_resolve_against_the_config_files_folder_and_empty_ones_are_refused(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('vault_root = "vault"\ndata_dir = "data"\nzotero_data_dir = "Zotero"\n')
    cfg = load_config(cfg_path)
    assert cfg.vault_root == tmp_path / "vault" and cfg.zotero_data_dir == tmp_path / "Zotero"
    cfg_path.write_text('vault_root = ""\ndata_dir = "data"\n')
    with pytest.raises(ConfigError, match="vault_root"):
        load_config(cfg_path)
