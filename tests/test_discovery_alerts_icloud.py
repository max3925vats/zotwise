"""iCloud Mail as a read-only alert source, and Message-ID dedup across accounts."""

import io
import logging
from datetime import date, datetime, timezone

import imaplib
import pytest

from zotwise.config import Config, account_tag
from zotwise.discovery import command
from zotwise.discovery.alerts import imap as imap_mod
from zotwise.discovery.alerts.cache import mailbox_tag
from zotwise.discovery.alerts.imap import (ALLOWED, NO_MAILBOX_WARNING, AlertAccessError, Throttled, fetch,
                                            fetch_summary)
from zotwise.discovery.store import open_store, store_path

from test_discovery_alerts_imap import FakeImap, _eml

T0 = datetime(2026, 11, 25, 6, tzinfo=timezone.utc)
GMAIL = "alerts@example.org"
ICLOUD = "me@icloud.example"
SECRET = "icloud app password"


class FakeICloud(FakeImap):
    """iCloud-like: no \\All mailbox; messages per mailbox, each with its own UIDVALIDITY."""

    def __init__(self, boxes, validities=None, bad_search=False, throttle=False):
        super().__init__({})
        self.boxes = boxes
        self.validities = validities or {name: 100 + i for i, name in enumerate(boxes)}
        self.bad_search = bad_search
        self.throttle = throttle
        self.examined = []

    def list(self, directory, pattern):
        self.sent.append("LIST")
        lines = [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Sent) "/" "Sent Messages"']
        lines += [f'(\\HasNoChildren) "/" "{n}"'.encode() for n in self.boxes if n != "INBOX"]
        return "OK", lines

    def select(self, mailbox, readonly=False):
        self.sent.append("EXAMINE" if readonly else "SELECT")
        name = mailbox.strip('"')
        self.examined.append(name)
        self.messages = self.boxes.get(name, {})
        self.uidvalidity = self.validities.get(name, 1)
        return "OK", [str(len(self.messages)).encode()]

    def uid(self, command, *args):
        if command == "SEARCH" and self.bad_search:
            self.sent.append("UID SEARCH")
            raise imaplib.IMAP4.error(f"BAD [CLIENTBUG] search not supported for {ICLOUD}")
        if command == "FETCH" and self.throttle and "BODY.PEEK[]" in args[1]:
            self.sent.append("UID FETCH")
            return "NO", [b"[THROTTLED] Account exceeded command or bandwidth limits"]
        return super().uid(command, *args)


def _run(tmp_path, fake, user=ICLOUD, host="imap.mail.me.com", mailboxes=("Scholar",), conn=None):
    conn = conn or open_store(store_path(tmp_path))
    result = fetch(conn, tmp_path, user, date(2026, 11, 1), date(2026, 11, 25), T0, connect=lambda: fake,
                   password_reader=lambda u: SECRET, host=host, mailboxes=mailboxes)
    return conn, result


def test_the_default_connection_goes_to_the_accounts_host(monkeypatch):
    seen = []

    def fake_ssl(host, port, ssl_context=None, timeout=None):
        seen.append((host, port, ssl_context.check_hostname, timeout))
        return FakeImap({})
    monkeypatch.setattr(imap_mod.imaplib, "IMAP4_SSL", fake_ssl)
    imap_mod._default_connect("imap.mail.me.com")
    imap_mod._default_connect()
    assert seen[0][:3] == ("imap.mail.me.com", 993, True) and seen[0][3] > 0
    assert seen[1][0] == "imap.gmail.com"


def test_icloud_reads_the_configured_mailbox_with_tagged_ids(tmp_path):
    fake = FakeICloud({"INBOX": {1: _eml(1)}, "Scholar": {1: _eml(2), 2: _eml(3)}})
    conn, result = _run(tmp_path, fake)
    assert fake.examined == ["Scholar"] and result.fetched == 2 and not result.warnings
    mt = mailbox_tag("Scholar")
    assert result.msg_uids == [f"{account_tag(ICLOUD)}-{mt}-101-1", f"{account_tag(ICLOUD)}-{mt}-101-2"]
    row = conn.execute("SELECT * FROM alert_messages ORDER BY uid").fetchone()
    assert row["host"] == "imap.mail.me.com" and row["mailbox"] == "Scholar"
    assert row["path"].endswith(f"{mt}-101-1.eml")
    assert set(fake.sent) <= set(ALLOWED) and "SELECT" not in fake.sent


def test_icloud_without_a_mailbox_reads_inbox_with_a_warning_and_short_ids(tmp_path):
    fake = FakeICloud({"INBOX": {4: _eml(4)}})
    _, result = _run(tmp_path, fake, mailboxes=())
    assert fake.examined == ["INBOX"] and result.warnings == [NO_MAILBOX_WARNING]
    assert result.msg_uids == [f"{account_tag(ICLOUD)}-100-4"]


def test_two_mailboxes_keep_their_uids_apart(tmp_path):
    fake = FakeICloud({"INBOX": {1: _eml(1)}, "Scholar": {1: _eml(2)}}, validities={"INBOX": 5, "Scholar": 5})
    conn, result = _run(tmp_path, fake, mailboxes=("INBOX", "Scholar"))
    assert result.fetched == 2 and len(set(result.msg_uids)) == 2
    assert all(mailbox_tag("INBOX") in u or mailbox_tag("Scholar") in u for u in result.msg_uids)


def test_gmail_ids_and_paths_are_unchanged(tmp_path):
    conn, result = _run(tmp_path, FakeImap({5: _eml(5)}), user=GMAIL, host="imap.gmail.com", mailboxes=())
    assert result.msg_uids == [f"{account_tag(GMAIL)}-7-5"]
    row = conn.execute("SELECT path, host FROM alert_messages").fetchone()
    assert row["path"].endswith(f"{account_tag(GMAIL)}/2026-11/7-5.eml") and row["host"] == "imap.gmail.com"


def test_a_copy_cached_from_gmail_is_not_fetched_from_icloud_and_the_reverse(tmp_path):
    conn, first = _run(tmp_path, FakeImap({1: _eml(1), 2: _eml(2)}), user=GMAIL, host="imap.gmail.com",
                       mailboxes=())
    fake = FakeICloud({"Scholar": {7: _eml(1), 8: _eml(2), 9: _eml(3)}})
    conn, icloud = _run(tmp_path, fake, conn=conn)
    assert (icloud.duplicates, icloud.fetched) == (2, 1) and "2 copies skipped" in fetch_summary(icloud)
    assert [u for u, parts in fake.fetch_sets if "BODY.PEEK[]" in parts] == [[9]]
    gmail = FakeImap({1: _eml(1), 2: _eml(2), 3: _eml(3)}, uidvalidity=9)
    conn, again = _run(tmp_path, gmail, user=GMAIL, host="imap.gmail.com", mailboxes=(), conn=conn)
    assert (again.duplicates, again.fetched) == (3, 0)


def test_a_bad_search_stops_the_account_with_one_line(tmp_path):
    with pytest.raises(AlertAccessError) as err:
        _run(tmp_path, FakeICloud({"Scholar": {1: _eml(1)}}, bad_search=True))
    assert str(err.value) == ("imap.mail.me.com refused the alert search (FROM, SINCE, BEFORE); this account stops "
                              "here")
    assert ICLOUD not in str(err.value) and err.value.__cause__ is None


def test_a_throttled_answer_stops_cleanly():
    with pytest.raises(Throttled) as err:
        imap_mod._ok(("NO", [b"[THROTTLED] limits"]), "imap.gmail.com")
    assert "run again tomorrow" in str(err.value)


class ThrottledLater(FakeICloud):
    """Answers the first `ok` message-body fetches, then limits the account as iCloud does."""

    def __init__(self, boxes, ok=1):
        super().__init__(boxes)
        self.ok = ok

    def uid(self, command, *args):
        if command == "FETCH" and "BODY.PEEK[]" in args[1]:
            self.ok -= 1
            self.throttle = self.ok < 0
        return super().uid(command, *args)


def test_a_throttle_mid_fetch_keeps_what_was_cached_and_stops_with_one_line(tmp_path):
    # 30 messages come in two chunks; the server limits the account at the second, so the first chunk's 25 stay
    # cached and recorded, and the next fetch asks only for the other 5.
    fake = ThrottledLater({"Scholar": {u: _eml(u) for u in range(1, 31)}})
    conn = open_store(store_path(tmp_path))
    with pytest.raises(Throttled) as err:
        _run(tmp_path, fake, conn=conn)
    assert str(err.value).startswith("imap.mail.me.com is limiting this account") and ICLOUD not in str(err.value)
    # Counted on a fresh connection: closing the fetch's own drops anything it had not committed, so only the
    # per-message commits keep the 25.
    conn.close()
    conn = open_store(store_path(tmp_path))
    assert conn.execute("SELECT COUNT(*) FROM alert_messages").fetchone()[0] == 25
    again = FakeICloud({"Scholar": {u: _eml(u) for u in range(1, 31)}})
    _, result = _run(tmp_path, again, conn=conn)
    assert result.cached == 25 and result.fetched == 5


def test_errors_name_the_hosts_setup_and_no_address(tmp_path):
    def refuse(u):
        return SECRET
    fake = FakeICloud({})
    fake.refuse_login = True
    with pytest.raises(AlertAccessError) as err:
        fetch(open_store(store_path(tmp_path)), tmp_path, ICLOUD, date(2026, 11, 1), date(2026, 11, 2), T0,
              connect=lambda: fake, password_reader=refuse, host="imap.mail.me.com")
    assert "account.apple.com" in str(err.value) and ICLOUD not in str(err.value) and SECRET not in str(err.value)

    def runner(args, **kw):
        import subprocess
        return subprocess.CompletedProcess(args, 44, stdout="", stderr="")
    with pytest.raises(AlertAccessError) as err:
        imap_mod.keychain_password(ICLOUD, runner=runner, host="imap.mail.me.com")
    assert "app-specific password" in str(err.value) and ICLOUD not in str(err.value)


def _cfg(tmp_path, monkeypatch):
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", scholar_imap_user=GMAIL,
                 scholar_imap_backlog_users=(ICLOUD,), scholar_imap_hosts=((ICLOUD, "imap.mail.me.com"),),
                 scholar_imap_mailboxes=((ICLOUD, ("Scholar",)),))
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(imap_mod, "keychain_password", lambda u, **k: SECRET)
    return cfg


def _main(argv):
    out = io.StringIO()
    code = command.discovery_main(argv, out)
    return code, out.getvalue()


def test_mailboxes_command_lists_names_and_flags_by_tag(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    _cfg(tmp_path, monkeypatch)
    fake = FakeICloud({"Scholar": {}})
    hosts = []
    monkeypatch.setattr(imap_mod, "_default_connect", lambda host="imap.gmail.com": hosts.append(host) or fake)
    code, text = _main(["alerts", "mailboxes", "--account", "backlog"])
    assert code == 0 and hosts == ["imap.mail.me.com"]
    assert f"account {account_tag(ICLOUD)} (backlog, imap.mail.me.com): 3 mailboxes; [scholar_imap_mailboxes] Scholar" \
        in text
    assert "  Sent Messages  (\\HasNoChildren \\Sent)" in text and "  Scholar" in text
    assert set(fake.sent) <= set(ALLOWED) and "EXAMINE" not in fake.sent
    assert ICLOUD not in text + caplog.text and SECRET not in text + caplog.text


def test_fetch_command_uses_each_accounts_host(tmp_path, monkeypatch):
    _cfg(tmp_path, monkeypatch)
    fakes = {"imap.gmail.com": FakeImap({1: _eml(1)}), "imap.mail.me.com": FakeICloud({"Scholar": {3: _eml(3)}})}
    monkeypatch.setattr(imap_mod, "_default_connect", lambda host="imap.gmail.com": fakes[host])
    code, text = _main(["alerts", "fetch", "--account", "all", "--since", "2026-11-01"])
    assert code == 0 and "1 fetched (weekly)" in text and "1 fetched (backlog)" in text
    assert fakes["imap.mail.me.com"].examined == ["Scholar"]
    assert GMAIL not in text and ICLOUD not in text


@pytest.mark.parametrize("error", [OSError("connection reset"), imaplib.IMAP4.error("server hiccup")])
def test_mailboxes_command_says_a_server_hiccup_in_one_line(tmp_path, monkeypatch, error):
    _cfg(tmp_path, monkeypatch)
    fake = FakeICloud({"Scholar": {}})

    def broken_list(directory, pattern):
        raise error
    fake.list = broken_list
    monkeypatch.setattr(imap_mod, "_default_connect", lambda host="imap.gmail.com": fake)
    import contextlib
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code, text = _main(["alerts", "mailboxes", "--account", "backlog"])
    said = text + err.getvalue()
    assert code == 1 and f"account {account_tag(ICLOUD)} (backlog): " in said and "imap.mail.me.com" in said
    assert ICLOUD not in said and "Traceback" not in said
