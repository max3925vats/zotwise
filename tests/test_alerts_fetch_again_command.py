"""`discovery alerts fetch --again`: the alert messages whose cached file the tidy deleted, fetched back read-only
from the account and mailbox that hold them, written to the path they had, and parsed again; and a parse that finds
a file the tidy deleted says to fetch it again. A fake IMAP server, no network."""

import hashlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from zotwise.config import account_tag
from zotwise.discovery.alerts import imap as imap_mod
from zotwise.discovery.alerts.imap import ALLOWED, fetch_again
from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.tidy import tidy

from test_discovery_alerts_command import FIXTURES, MAIN, REAL, _cfg, _main
from test_discovery_alerts_imap import FakeImap

NAMES = ("rel_author_pdf", "kw_query", "unknown_markup")
RANGE = ["--since", "2021-08-01", "--until", "2021-10-31"]


def _fetched_and_tidied(tmp_path, monkeypatch):
    """Three alerts fetched and parsed (two parse, one is unknown markup), then fetched long ago as far as the tidy
    can tell, and tidied: the two parsed messages' files are gone."""
    cfg = _cfg(tmp_path, monkeypatch)
    imap = FakeImap({i + 1: (FIXTURES / f"{n}.eml").read_bytes() for i, n in enumerate(NAMES)})
    monkeypatch.setattr(imap_mod, "_default_connect", lambda *a: imap)
    assert _main(["alerts", "fetch", *RANGE])[0] == 0
    assert _main(["alerts", "parse"])[0] == 0
    conn = open_store(store_path(cfg.data_dir))
    paths = {r["msg_uid"]: cfg.data_dir / r["path"] for r in conn.execute("SELECT * FROM alert_messages")}
    digests = {k: hashlib.sha256(p.read_bytes()).hexdigest() for k, p in paths.items()}
    listings = [tuple(r) for r in conn.execute("SELECT msg_uid, idx, raw_title FROM alert_listings ORDER BY 1, 2")]
    long_ago = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    conn.execute("UPDATE alert_messages SET fetched_at = ?", (long_ago,))
    conn.commit()
    tidy(replace(cfg, discovery_slim_after_days=0), conn, [], datetime.now(timezone.utc))
    conn.close()
    return cfg, imap, paths, digests, listings


def test_the_tidy_deletes_the_parsed_files_and_a_plain_fetch_still_skips_them(tmp_path, monkeypatch):
    cfg, imap, paths, _, _ = _fetched_and_tidied(tmp_path, monkeypatch)
    tag = account_tag(REAL)
    assert [k for k, p in sorted(paths.items()) if p.exists()] == [f"{tag}-7-3"]     # the unparsed one stays
    code, text = _main(["alerts", "fetch", *RANGE])
    assert code == 0 and "3 already cached" in text and "0 fetched" in text
    assert not paths[f"{tag}-7-1"].exists()


def test_a_parse_that_finds_a_tidied_file_says_to_fetch_it_again(tmp_path, monkeypatch):
    _fetched_and_tidied(tmp_path, monkeypatch)
    code, text = _main(["alerts", "parse", "--reparse"])
    assert code == 0 and "cache file missing 2" in text
    assert "2 of the missing were removed by the tidy: `zotwise discovery alerts fetch --again --since 2021-" in text


def test_fetch_again_brings_the_files_back_where_they_were_and_parses_them(tmp_path, monkeypatch):
    cfg, imap, paths, digests, listings = _fetched_and_tidied(tmp_path, monkeypatch)
    imap.sent.clear()
    imap.fetch_sets.clear()
    code, text = _main(["alerts", "fetch", "--again", *RANGE])
    assert code == 0, text
    tag = account_tag(REAL)
    assert f"account {tag} (weekly): 2 to fetch again, 2 fetched" in text
    assert "parsed again: parsed 2" in text
    # Read-only as every fetch: the allowed commands only, BODY.PEEK only, and only the two messages asked for.
    assert set(imap.sent) <= set(ALLOWED) and "EXAMINE" in imap.sent
    assert all("BODY.PEEK" in parts for _, parts in imap.fetch_sets)
    assert sorted(u for uids, _ in imap.fetch_sets for u in uids) == [1, 2]
    assert {k: hashlib.sha256(p.read_bytes()).hexdigest() for k, p in paths.items()} == digests
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM alert_messages WHERE raw_removed_at IS NOT NULL").fetchone()[0] == 0
    assert [tuple(r) for r in conn.execute("SELECT msg_uid, idx, raw_title FROM alert_listings ORDER BY 1, 2")] == listings
    for out in (text,):
        assert REAL not in out and MAIN not in out and "app password" not in out


def test_fetch_again_needs_the_range(tmp_path, monkeypatch):
    _fetched_and_tidied(tmp_path, monkeypatch)
    code, text = _main(["alerts", "fetch", "--again", "--since", "2021-08-01"])
    assert code == 2 and "--since YYYY-MM-DD --until YYYY-MM-DD" in text


def test_fetch_again_dry_run_counts_and_sends_nothing(tmp_path, monkeypatch):
    cfg, imap, paths, _, _ = _fetched_and_tidied(tmp_path, monkeypatch)
    imap.sent.clear()
    code, text = _main(["alerts", "fetch", "--again", *RANGE, "-n"])
    assert code == 0 and f"account {account_tag(REAL)} (weekly): 2 to fetch again" in text
    assert imap.sent == [] and not paths[f"{account_tag(REAL)}-7-1"].exists()


def test_messages_of_an_account_not_read_are_counted_by_tag(tmp_path, monkeypatch):
    _fetched_and_tidied(tmp_path, monkeypatch)
    code, text = _main(["alerts", "fetch", "--again", *RANGE, "--account", "backlog"])
    assert code == 0 and f"other accounts (--account all reads every configured one): {account_tag(REAL)} 2" in text


def test_after_a_uidvalidity_change_a_message_is_found_by_its_message_id(tmp_path, monkeypatch):
    cfg, imap, paths, digests, _ = _fetched_and_tidied(tmp_path, monkeypatch)
    # The server renumbered its mailbox: new UIDVALIDITY, the same messages under other UIDs.
    imap.uidvalidity = 8
    imap.messages = {10 + uid: raw for uid, raw in imap.messages.items()}
    conn = open_store(store_path(cfg.data_dir))
    rows = conn.execute("SELECT * FROM alert_messages WHERE raw_removed_at IS NOT NULL ORDER BY msg_uid").fetchall()
    result = fetch_again(conn, cfg.data_dir, REAL, rows, connect=lambda: imap, password_reader=lambda u: "pw")
    assert (result.wanted, result.fetched, result.not_found) == (2, 2, 0)
    assert all(hashlib.sha256(paths[k].read_bytes()).hexdigest() == digests[k] for k in result.msg_uids)
