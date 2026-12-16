"""The read-only Gmail IMAP reader and raw alert cache."""

import imaplib
import logging
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from zotwise.config import account_tag
from zotwise.discovery.alerts import imap as imap_mod
from zotwise.discovery.alerts.imap import (ALLOWED, MISSING, REFUSED, AlertAccessError, ImapRefused, ReadOnlyImap,
                                            fetch, fetch_summary, keychain_password)
from zotwise.discovery.store import open_store, store_path
from zotwise.legacy_names import keychain_services

T0 = datetime(2026, 11, 25, 6, tzinfo=timezone.utc)
ALERTS = "alerts@example.org"
MAIN = "main@example.org"
SECRET = "abcd efgh ijkl mnop"


def _eml(n: int) -> bytes:
    return ("Authentication-Results: mx.google.com; dkim=pass header.i=@google.com header.d=google.com\r\n"
            f"From: Google Scholar Alerts <scholaralerts-noreply@google.com>\r\nTo: {ALERTS}\r\n"
            f"Message-ID: <msg{n}@google.com>\r\nSubject: A Author - new articles\r\n"
            "Content-Type: text/html\r\n\r\n<html>listing</html>\r\n").encode()


class FakeImap:
    """Records every command name; serves `messages` {uid: raw} under `uidvalidity`."""

    def __init__(self, messages, uidvalidity=7, all_mail=True, refuse_login=False):
        self.messages = messages
        self.uidvalidity = uidvalidity
        self.all_mail = all_mail
        self.refuse_login = refuse_login
        self.sent = []
        self.fetch_sets = []
        self.debug = 4

    def login(self, user, password):
        self.sent.append("LOGIN")
        if self.refuse_login:
            raise imaplib.IMAP4.error(f"[AUTHENTICATIONFAILED] Invalid credentials for {user} {password}")
        return "OK", [b"logged in"]

    def list(self, directory, pattern):
        self.sent.append("LIST")
        lines = [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasChildren \\Noselect) "/" "[Gmail]"']
        if self.all_mail:
            lines.append(b'(\\All \\HasNoChildren) "/" "[Gmail]/All Mail"')
        return "OK", lines

    def select(self, mailbox, readonly=False):
        self.sent.append("EXAMINE" if readonly else "SELECT")
        self.mailbox = mailbox
        return "OK", [str(len(self.messages)).encode()]

    def response(self, code):
        return code, [str(self.uidvalidity).encode()]

    def uid(self, command, *args):
        self.sent.append(f"UID {command}")
        if command == "SEARCH":
            self.search_args = args
            return "OK", [" ".join(str(u) for u in sorted(self.messages)).encode()]
        uids = [int(x) for x in args[0].split(",")]
        self.fetch_sets.append((uids, args[1]))
        out = []
        for u in uids:
            raw = self.messages[u]
            if "HEADER.FIELDS" in args[1]:
                mid = [ln for ln in raw.splitlines() if ln.startswith(b"Message-ID")][0]
                out += [(f"{u} (UID {u} BODY[HEADER.FIELDS (MESSAGE-ID)] {{40}}".encode(), mid + b"\r\n\r\n"), b")"]
            else:
                out += [(f'{u} (UID {u} INTERNALDATE "12-Nov-2026 08:30:00 +0000" BODY[] {{{len(raw)}}}'.encode(),
                         raw), b")"]
        return "OK", out

    def logout(self):
        self.sent.append("LOGOUT")
        return "BYE", [b""]

    # Commands the reader must never send.
    def store(self, *a):
        self.sent.append("STORE")

    def expunge(self):
        self.sent.append("EXPUNGE")


def _run(tmp_path, fake, user=ALERTS, conn=None):
    conn = conn or open_store(store_path(tmp_path))
    result = fetch(conn, tmp_path, user, date(2026, 11, 1), date(2026, 11, 25), T0, connect=lambda: fake,
                   password_reader=lambda u: SECRET)
    return conn, result


def test_only_allowed_commands_are_sent(tmp_path):
    fake = FakeImap({1: _eml(1), 2: _eml(2)})
    conn, result = _run(tmp_path, fake)
    assert set(fake.sent) <= set(ALLOWED)
    assert fake.sent[0] == "LOGIN" and fake.sent[-1] == "LOGOUT" and "EXAMINE" in fake.sent
    for bad in ("SELECT", "STORE", "COPY", "MOVE", "EXPUNGE"):
        assert bad not in fake.sent
    assert all("BODY.PEEK" in parts for _, parts in fake.fetch_sets)
    assert fake.debug == 0
    assert result.fetched == 2 and fake.search_args == (
        "FROM", '"scholaralerts-noreply@google.com"', "SINCE", "01-Nov-2026", "BEFORE", "26-Nov-2026")


@pytest.mark.parametrize("name", ["SELECT", "STORE", "COPY", "MOVE", "EXPUNGE", "UID STORE", "APPEND"])
def test_the_wrapper_refuses_other_commands(name):
    fake = FakeImap({})
    with pytest.raises(ImapRefused):
        ReadOnlyImap(fake).command(name, "1", "+FLAGS (\\Seen)")
    assert fake.sent == []


def test_a_fetch_without_peek_is_refused():
    fake = FakeImap({1: _eml(1)})
    with pytest.raises(ImapRefused):
        ReadOnlyImap(fake).command("UID FETCH", "1", "(BODY[] INTERNALDATE)")
    assert fake.sent == []


def test_two_accounts_with_the_same_uids_stay_apart_and_hold_no_address(tmp_path):
    conn, a = _run(tmp_path, FakeImap({1: _eml(1)}))
    conn, b = _run(tmp_path, FakeImap({1: _eml(9)}), user=MAIN, conn=conn)
    assert a.msg_uids != b.msg_uids
    assert a.msg_uids == [f"{account_tag(ALERTS)}-7-1"] and b.msg_uids == [f"{account_tag(MAIN)}-7-1"]
    rows = conn.execute("SELECT * FROM alert_messages").fetchall()
    paths = {r["path"] for r in rows}
    assert len(paths) == 2
    for row in rows:
        assert "example.org" not in " ".join(str(v) for v in tuple(row))
    for p in (tmp_path / "discovery" / "alerts_raw").rglob("*"):
        assert "example.org" not in str(p.relative_to(tmp_path))


def test_all_mail_is_chosen_and_inbox_fallback_warns(tmp_path):
    fake = FakeImap({1: _eml(1)})
    _, result = _run(tmp_path, fake)
    assert result.mailbox == "[Gmail]/All Mail" and fake.mailbox == '"[Gmail]/All Mail"' and not result.warnings
    fake = FakeImap({1: _eml(1)}, all_mail=False)
    _, result = _run(tmp_path / "b", fake)
    assert result.mailbox == "INBOX" and fake.mailbox == "INBOX" and "INBOX" in result.warnings[0]


def test_cached_uids_and_known_message_ids_are_not_fetched_again(tmp_path):
    conn, first = _run(tmp_path, FakeImap({1: _eml(1), 2: _eml(2)}))
    fake = FakeImap({1: _eml(1), 2: _eml(2), 3: _eml(3)})
    conn, again = _run(tmp_path, fake, conn=conn)
    # Headers first (Message-IDs are checked against every cached message), then the one new body.
    assert again.cached == 2 and again.fetched == 1 and fake.fetch_sets == [
        ([3], "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"), ([3], "(BODY.PEEK[] INTERNALDATE)")]
    # A UIDVALIDITY change renumbers everything: headers first, and only the new Message-ID is fetched.
    fake = FakeImap({11: _eml(1), 12: _eml(2), 13: _eml(3), 14: _eml(4)}, uidvalidity=8)
    conn, moved = _run(tmp_path, fake, conn=conn)
    assert moved.duplicates == 3 and moved.fetched == 1
    assert fake.fetch_sets[-1] == ([14], "(BODY.PEEK[] INTERNALDATE)")
    assert "HEADER.FIELDS" in fake.fetch_sets[0][1]


def test_chunks_of_25(tmp_path):
    fake = FakeImap({u: _eml(u) for u in range(1, 61)})
    _, result = _run(tmp_path, fake)
    assert [len(uids) for uids, _ in fake.fetch_sets] == [25, 25, 10] and result.fetched == 60


def test_cache_paths_and_write_once(tmp_path):
    conn, result = _run(tmp_path, FakeImap({5: _eml(5)}))
    tag = account_tag(ALERTS)
    path = tmp_path / "discovery" / "alerts_raw" / tag / "2026-11" / "7-5.eml"
    assert path.read_bytes() == _eml(5)
    row = conn.execute("SELECT * FROM alert_messages").fetchone()
    assert row["path"] == str(Path("discovery") / "alerts_raw" / tag / "2026-11" / "7-5.eml")
    assert row["status"] is None and row["message_id"] == "<msg5@google.com>" and row["account"] == tag
    assert row["alert_date"].startswith("2026-11-12")
    assert not list(path.parent.glob(".*.tmp"))
    # An existing file is never rewritten.
    path.write_bytes(b"kept")
    conn.execute("DELETE FROM alert_messages")
    _run(tmp_path, FakeImap({5: _eml(5)}), conn=conn)
    assert path.read_bytes() == b"kept"


def test_no_password_or_address_in_output_logs_or_errors(tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    _, result = _run(tmp_path, FakeImap({1: _eml(1)}))
    line = fetch_summary(result)
    with pytest.raises(AlertAccessError) as err:
        _run(tmp_path, FakeImap({}, refuse_login=True))
    out = capsys.readouterr()
    text = " ".join([line, str(err.value), repr(err.value), out.out, out.err, caplog.text])
    assert SECRET not in text and ALERTS not in text
    assert err.value.__cause__ is None and err.value.__suppress_context__


def test_authentication_failure_gives_the_fixed_line(tmp_path):
    with pytest.raises(AlertAccessError) as err:
        _run(tmp_path, FakeImap({}, refuse_login=True))
    assert str(err.value) == REFUSED
    assert "<alerts address>" in REFUSED


def test_keychain_missing_gives_the_fixed_line():
    def runner(args, **kw):
        # The new service first, then, while it is still read, the one from before the rename.
        assert args[:3] == ["security", "find-generic-password", "-s"] and args[4:] == ["-a", ALERTS, "-w"]
        assert args[3] in keychain_services("zotwise-scholar-imap")
        return subprocess.CompletedProcess(args, 44, stdout="", stderr="could not be found")
    with pytest.raises(AlertAccessError) as err:
        keychain_password(ALERTS, runner=runner)
    assert str(err.value) == MISSING and ALERTS not in MISSING

    def found(args, **kw):
        return subprocess.CompletedProcess(args, 0, stdout=SECRET + "\n", stderr="")
    assert keychain_password(ALERTS, runner=found) == SECRET


def test_mailbox_pick_reads_flags_case_insensitively():
    name, warn = imap_mod.pick_mailbox([b'(\\HasNoChildren \\all) "/" "[Google Mail]/Alle Nachrichten"'])
    assert name == "[Google Mail]/Alle Nachrichten" and warn is None


def test_the_default_connection_verifies_the_certificate_and_has_a_timeout(monkeypatch):
    import ssl
    seen = {}

    def fake_ssl(host, port, ssl_context=None, timeout=None):
        seen.update(host=host, port=port, ctx=ssl_context, timeout=timeout)
        return FakeImap({})
    monkeypatch.setattr(imap_mod.imaplib, "IMAP4_SSL", fake_ssl)
    imap_mod._default_connect()
    assert seen["host"] == "imap.gmail.com" and seen["port"] == 993
    assert seen["ctx"] is not None and seen["ctx"].verify_mode == ssl.CERT_REQUIRED and seen["ctx"].check_hostname
    assert seen["timeout"] and seen["timeout"] > 0


@pytest.mark.parametrize("parts", ["(RFC822)", "(RFC822.TEXT INTERNALDATE)", "(BINARY[])", "(BINARY.PEEK[1])",
                                   "(BINARY.SIZE[1])", "(rfc822)"])
def test_a_fetch_of_rfc822_or_binary_is_refused(parts):
    fake = FakeImap({1: _eml(1)})
    with pytest.raises(ImapRefused):
        ReadOnlyImap(fake).command("UID FETCH", "1", parts)
    assert fake.sent == []


def test_capability_is_allowed_and_read_only():
    class WithCapability(FakeImap):
        def capability(self):
            self.sent.append("CAPABILITY")
            return "OK", [b"IMAP4rev1 IDLE"]
    fake = WithCapability({})
    assert "CAPABILITY" in ALLOWED
    assert ReadOnlyImap(fake).command("CAPABILITY")[0] == "OK" and fake.sent == ["CAPABILITY"]


class DateAfterLiteral(FakeImap):
    """A server that sends INTERNALDATE after the message literal: imaplib hands it over as the closing bytes."""

    def uid(self, command, *args):
        typ, out = super().uid(command, *args)
        if command == "SEARCH" or "HEADER.FIELDS" in args[1]:
            return typ, out
        moved = []
        for item in out:
            if isinstance(item, tuple):
                head = item[0].replace(b' INTERNALDATE "12-Nov-2026 08:30:00 +0000"', b"")
                moved += [(head, item[1]), b' INTERNALDATE "12-Nov-2026 08:30:00 +0000")']
        return typ, moved


def test_an_internaldate_after_the_literal_is_read(tmp_path):
    fake = DateAfterLiteral({1: _eml(1), 2: _eml(2)})
    conn, result = _run(tmp_path, fake)
    assert result.fetched == 2
    dates = {r[0] for r in conn.execute("SELECT alert_date FROM alert_messages")}
    assert len(dates) == 1 and next(iter(dates)).startswith("2026-11-12"), dates
