"""`discovery alerts ... -n`: every subcommand reads, says what it would do, and writes nothing but its run log.

The store is filled by a real fetch (a fake IMAP server) and parse, with one listing in the rematch cache, one
scrubbed fixture and one sample file; then each dry run must leave every file as it was, take no lock, send no
request and open no IMAP session."""

import contextlib
import csv
import io

import pytest

from zotwise.config import account_tag
from zotwise.discovery import command
from zotwise.discovery.alerts import command as alerts_command
from zotwise.discovery.alerts import imap as imap_mod
from zotwise.discovery.store import open_store, store_path

from discovery_fakes import FakeWeb
from test_discovery_alerts_command import REAL, _cfg, _fetch_fixtures
from test_discovery_alerts_match import _no_waiting  # noqa: F401
from test_explore_dry_runs import snapshot


def _main(argv):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main(argv, out)
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def _refuse(*_a, **_k):
    raise AssertionError("a dry run opened an IMAP session")


@pytest.fixture
def alerts(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    _fetch_fixtures(monkeypatch)
    assert _main(["alerts", "fetch", "--since", "2021-08-01", "--until", "2021-10-31"])[0] == 0
    assert _main(["alerts", "parse"])[0] == 0
    uid = f"{account_tag(REAL)}-7-1"
    assert _main(["alerts", "fixture", "--msg-uid", uid])[0] == 0
    conn = open_store(store_path(cfg.data_dir))
    # One listing resolved into the rematch cache, as a pass leaves it.
    conn.execute("INSERT INTO alert_resolve (msg_uid, idx, match, match_note, asked_at) "
                 "SELECT msg_uid, idx, 'unmatched', 'no match', 't' FROM alert_listings LIMIT 1")
    conn.commit()
    conn.close()
    sheet = tmp_path / "override.csv"
    with sheet.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["link", "raw alert title", "action", "reason"])
        w.writerow(["https://example.org/a", "A title", "unmatched", "not a paper"])
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": []}', encoding="utf-8")
    labelled = tmp_path / "labelled.tsv"
    labelled.write_text(f"msg_uid\tidx\tstratum\tdecision_now\tlabel\n{uid}\t0\tabove\taccept\tcorrect\n",
                        encoding="utf-8")
    # Anything that would reach the network or an IMAP server fails the test.
    web = FakeWeb({})
    monkeypatch.setattr("urllib.request.urlopen", web)
    monkeypatch.setattr(imap_mod, "_default_connect", _refuse)
    monkeypatch.setattr(alerts_command, "open_session", _refuse)
    return cfg, web, uid, sheet, labelled


CASES = [
    (["fetch", "-n"], 0, "dry run: nothing sent, nothing written"),
    (["fetch", "--account", "all", "--since", "2021-01-01", "-n"], 0, "2021-01-01 to "),
    (["parse", "-n"], 0, "would parse 0 of 3 cached messages"),
    (["parse", "--reparse", "-n"], 0, "would parse 3 of 3 cached messages"),
    (["match", "-n"], 0, "would match 12 listings"),
    (["match", "--limit", "5", "-n"], 0, "would match 5 listings"),
    (["match-sample", "-n"], 0, "would write"),
    (["rematch", "-n"], 0, "would resolve 11 listings"),
    (["rematch", "--apply", "-n"], 2, "would apply nothing: 11 listings are not resolved yet"),
    (["rematch", "--apply", "--partial", "-n"], 0, "would apply the cache to 1 listings"),
    (["rematch", "--redo", "errors", "-n"], 0, "would remove 0 cached listings"),
    (["rematch", "--status", "-n"], 0, "passes 0"),
    (["review-sheet", "-n"], 0, "would write 1 titles"),
    (["status", "-n"], 0, "Scholar Alerts"),
    (["fixture", "--refresh", "-n"], 0, "would rewrite 1 fixture"),
    (["mailboxes", "--account", "all", "-n"], 0, "would list its mailboxes"),
    (["confidence", "-n"], 0, "(dry run): the tiers"),
]


@pytest.mark.parametrize("argv,code,words", CASES, ids=[" ".join(c[0]) for c in CASES])
def test_every_alerts_dry_run_leaves_every_file_as_it_was(alerts, argv, code, words):
    cfg, web, _, _, _ = alerts
    root = cfg.data_dir.parent
    before = snapshot(root)
    got, text = _main(["alerts", *argv])
    assert got == code, text
    assert words in text
    assert web.requests == []
    assert snapshot(root) == before


def test_fixture_override_and_sample_score_dry_runs_write_nothing(alerts):
    cfg, web, uid, sheet, labelled = alerts
    root = cfg.data_dir.parent
    before = snapshot(root)
    code, text = _main(["alerts", "fixture", "--msg-uid", uid, "-n"])
    assert code == 0 and f"would write a scrubbed copy of {uid}" in text, text
    code, text = _main(["alerts", "fixture", "--msg-uid", "nope-1-1", "-n"])
    assert code == 1 and "no cached message nope-1-1" in text
    code, text = _main(["alerts", "rematch", "--override", str(sheet), "-n"])
    assert code == 0 and "would set up to 1 listings" in text, text
    code, text = _main(["alerts", "sample-score", str(labelled), "-n"])
    # The file is read and scored (its one row has no stored record to re-score, so it is skipped and counted).
    assert code == 0 and "labelled.tsv: 0 rows" in text and "skipped 1 rows" in text, text
    assert web.requests == [] and snapshot(root) == before


def test_alerts_dry_runs_without_a_store_say_so_and_create_none(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    monkeypatch.setattr(imap_mod, "_default_connect", _refuse)
    for what in ("fetch", "parse", "match", "rematch", "review-sheet", "match-sample"):
        code, text = _main(["alerts", what, "-n"])
        assert code == 1 and "no discovery store yet" in text, (what, text)
    assert not store_path(cfg.data_dir).exists()
    assert not list(cfg.data_dir.glob("*.lock")) and not (cfg.data_dir / "logs" / "lock_history").exists()
