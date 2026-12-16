"""`discovery backlog harvest`, against a fake IMAP that
honours SINCE and BEFORE."""

import io
import logging
import re
from datetime import date, datetime, timezone

import pytest

from zotwise.config import Config, account_tag
from zotwise.discovery import command
from zotwise.discovery.alerts import imap as imap_mod
from zotwise.discovery.alerts.imap import ALLOWED
from zotwise.discovery.backlog.harvest import harvest, month_bounds, months_back
from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.backlog import command as backlog_command

NOW = datetime(2026, 11, 25, 6, tzinfo=timezone.utc)
ALERTS = "alerts@example.com"
MAIN = "main@example.com"
SECRET = "app password"
_MON = {m: i + 1 for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov",
                                        "Dec"))}


def _eml(tag: str, n: int) -> bytes:
    return ("Authentication-Results: mx.google.com; dkim=pass header.i=@google.com\r\n"
            "From: Google Scholar Alerts <scholaralerts-noreply@google.com>\r\n"
            f"Message-ID: <{tag}{n}@google.com>\r\nSubject: A Author - new articles\r\n"
            "Content-Type: text/html\r\n\r\n<html>" + "x" * 2000 + "</html>\r\n").encode()


def _imap_day(text: str) -> date:
    d, m, y = text.split("-")
    return date(int(y), _MON[m], int(d))


class DatedImap:
    """Gmail-like, one \\All mailbox; messages {uid: (date, raw)}; SEARCH honours SINCE and BEFORE."""

    def __init__(self, messages, name, log, throttle_after=None):
        self.messages = messages
        self.name = name
        self.log = log                 # shared: (account name, command) in order
        self.throttle_after = throttle_after
        self.bodies = 0
        self.debug = 4

    def _note(self, cmd):
        self.log.append((self.name, cmd))

    def login(self, user, password):
        self._note("LOGIN")
        return "OK", [b""]

    def list(self, directory, pattern):
        self._note("LIST")
        return "OK", [b'(\\All \\HasNoChildren) "/" "[Gmail]/All Mail"']

    def select(self, mailbox, readonly=False):
        self._note("EXAMINE" if readonly else "SELECT")
        return "OK", [b"1"]

    def response(self, code):
        return code, [b"7"]

    def uid(self, cmd, *args):
        self._note(f"UID {cmd}")
        if cmd == "SEARCH":
            crit = list(args)
            since = _imap_day(crit[crit.index("SINCE") + 1]) if "SINCE" in crit else date.min
            before = _imap_day(crit[crit.index("BEFORE") + 1]) if "BEFORE" in crit else date.max
            uids = [u for u, (d, _) in self.messages.items() if since <= d < before]
            self.log.append((self.name, f"SEARCH {since.isoformat()[:7] if since != date.min else 'all'}"))
            return "OK", [" ".join(map(str, sorted(uids))).encode()]
        uids = [int(x) for x in args[0].split(",")]
        out = []
        for u in uids:
            d, raw = self.messages[u]
            stamp = f'INTERNALDATE "{d.day:02d}-{list(_MON)[d.month - 1]}-{d.year} 08:00:00 +0000"'
            if args[1] == "(INTERNALDATE)":
                out.append(f"{u} (UID {u} {stamp})".encode())
            elif "HEADER.FIELDS" in args[1]:
                mid = [ln for ln in raw.splitlines() if ln.startswith(b"Message-ID")][0]
                out += [(f"{u} (UID {u} BODY[HEADER.FIELDS (MESSAGE-ID)] {{40}}".encode(), mid + b"\r\n\r\n"), b")"]
            else:
                self.bodies += 1
                if self.throttle_after is not None and self.bodies > self.throttle_after:
                    return "NO", [b"[THROTTLED] slow down"]
                out += [(f"{u} (UID {u} {stamp} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
        return "OK", out

    def logout(self):
        self._note("LOGOUT")
        return "BYE", [b""]


def _cfg(tmp_path, backlog=(MAIN,)):
    return Config(vault_root=tmp_path / "v", data_dir=tmp_path / "d", scholar_imap_user=ALERTS,
                  scholar_imap_backlog_users=tuple(backlog))


def _fakes(log, throttle_main=None):
    alerts = {i + 1: (d, _eml("a", i)) for i, d in enumerate([date(2026, 11, 2), date(2026, 10, 5),
                                                              date(2026, 9, 9), date(2026, 9, 20)])}
    main = {i + 1: (d, _eml("m", i)) for i, d in enumerate([date(2026, 10, 1), date(2026, 8, 3), date(2026, 8, 4)])}
    return {account_tag(ALERTS): DatedImap(alerts, "alerts", log),
            account_tag(MAIN): DatedImap(main, "main", log, throttle_after=throttle_main)}


def _harvest(tmp_path, fakes, conn=None, **kw):
    cfg = _cfg(tmp_path)
    conn = conn or open_store(store_path(cfg.data_dir))
    report = harvest(conn, cfg, NOW, connect=lambda source: fakes[source.tag], password_reader=lambda u: SECRET, **kw)
    return conn, report


def test_months_helpers():
    assert months_back("2026-02", "2025-11") == ["2026-02", "2026-01", "2025-12", "2025-11"]
    assert month_bounds("2024-02") == (date(2024, 2, 1), date(2024, 2, 29))
    assert month_bounds("2026-12") == (date(2026, 12, 1), date(2026, 12, 31))


def test_newest_first_across_accounts_alerts_account_first_one_login_each(tmp_path):
    log = []
    conn, report = _harvest(tmp_path, _fakes(log))
    searches = [(n, c[7:]) for n, c in log if c.startswith("SEARCH ") and c != "SEARCH all"]
    # The main account's oldest month is August, the alerts account's September: each starts at its own.
    assert searches == [("alerts", "2026-11"), ("main", "2026-11"), ("alerts", "2026-10"), ("main", "2026-10"),
                        ("alerts", "2026-09"), ("main", "2026-09"), ("main", "2026-08")]
    assert [n for n, c in log if c == "LOGIN"] == ["alerts", "main"]
    assert [n for n, c in log if c == "LOGOUT"] == ["alerts", "main"]
    assert {c for _, c in log if not c.startswith("SEARCH")} <= set(ALLOWED)
    assert conn.execute("SELECT COUNT(*) FROM alert_messages").fetchone()[0] == 7
    accts = {a.role: a for a in report.accounts}
    assert (accts["weekly"].oldest, accts["weekly"].months_done, accts["weekly"].months_left) == ("2026-09", 2, 1)
    assert (accts["backlog"].oldest, accts["backlog"].months_done) == ("2026-08", 3)
    assert report.parse is not None and report.parse.not_alert + report.parse.unparsed == 7


def test_done_months_are_skipped_the_current_month_is_not(tmp_path):
    log = []
    conn, _ = _harvest(tmp_path, _fakes(log))
    log.clear()
    _harvest(tmp_path, _fakes(log), conn=conn)
    months = [c[7:] for _, c in log if c.startswith("SEARCH 2")]
    assert months == ["2026-11", "2026-11"]                   # only the current month, once per account
    assert not any(c == "SEARCH all" for _, c in log)         # the oldest month is stored
    log.clear()
    _harvest(tmp_path, _fakes(log), conn=conn, redo_month="2026-09")
    assert [c[7:] for _, c in log if c.startswith("SEARCH 2")] == ["2026-11", "2026-11", "2026-09", "2026-09"]


def test_an_interrupted_month_resumes_with_only_its_missing_uids(tmp_path, monkeypatch):
    from zotwise.discovery.backlog import harvest as hv
    # 1 "MB" is 1000 bytes here, so --max-mb 1 stops after the first message (about 2,200 bytes).
    monkeypatch.setattr(hv, "MB", 1000)
    conn, first = _harvest(tmp_path, _fakes([]), max_mb=1)
    assert first.budget_stop is True
    assert conn.execute("SELECT COUNT(*) FROM alert_messages").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM backlog_months WHERE done_at IS NOT NULL").fetchone()[0] == 0
    monkeypatch.setattr(hv, "MB", 1024 * 1024)
    fakes = _fakes([])
    conn, again = _harvest(tmp_path, fakes, conn=conn)
    assert again.budget_stop is False
    assert conn.execute("SELECT COUNT(*) FROM alert_messages").fetchone()[0] == 7
    # The message cached before the stop is not fetched again.
    assert fakes[account_tag(ALERTS)].bodies == 3


def test_a_throttled_account_stops_alone(tmp_path):
    log = []
    conn, report = _harvest(tmp_path, _fakes(log, throttle_main=0))
    accts = {a.role: a for a in report.accounts}
    assert accts["backlog"].stopped and "THROTTLED" in accts["backlog"].stopped
    assert accts["weekly"].stopped is None and accts["weekly"].fetched == 4
    assert conn.execute("SELECT COUNT(*) FROM alert_messages").fetchone()[0] == 4


class _FrozenClock(datetime):
    """The command reads the clock itself; months done and left depend on which month it is."""

    @classmethod
    def now(cls, tz=None):
        return NOW


def test_command_output_has_no_address_and_status_shows_the_months(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(backlog_command, "datetime", _FrozenClock)
    cfg = _cfg(tmp_path)
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": []}')
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(imap_mod, "keychain_password", lambda u, **k: SECRET)
    fakes = _fakes([])
    hosts = {}

    def connect(host="imap.gmail.com"):
        # The default factory gets only the host; hand out the accounts in login order.
        n = len(hosts)
        hosts[n] = host
        return list(fakes.values())[n]
    monkeypatch.setattr(imap_mod, "_default_connect", connect)
    out = io.StringIO()
    code = command.discovery_main(["backlog", "harvest"], out)
    text = out.getvalue()
    assert code == 0, text
    assert f"account {account_tag(ALERTS)} (weekly, imap.gmail.com): months done 2, left 1" in text
    assert ALERTS not in text and MAIN not in text and SECRET not in text
    out = io.StringIO()
    command.discovery_main(["backlog", "status"], out)
    status = out.getvalue()
    assert f"account {account_tag(MAIN)}: 3 done, 1 not done (2026-11)" in status
    out = io.StringIO()
    command.discovery_main(["alerts", "status"], out)
    assert "backlog harvest months:" in out.getvalue()
    # The addresses' own domain, so the checks can fire: no address in a cached file's path, a log or a record.
    for p in (cfg.data_dir / "discovery" / "alerts_raw").rglob("*"):
        assert "example.com" not in str(p) and ALERTS not in str(p) and MAIN not in str(p)
    log_text = "".join(p.read_text() for p in (cfg.data_dir / "logs").rglob("*.log"))
    assert ALERTS not in log_text and MAIN not in log_text and not re.search(r"[\w.]+@example\.com", caplog.text)


@pytest.mark.parametrize("argv,msg", [(["--max-mb", "0"], "--max-mb must be at least 1"),
                                      (["--redo-month", "2026-13"], "--redo-month takes YYYY-MM")])
def test_bad_options(tmp_path, monkeypatch, capsys, argv, msg):
    cfg = _cfg(tmp_path)
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": []}')
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    assert command.discovery_main(["backlog", "harvest", *argv], out) == 2 and msg in capsys.readouterr().err


def test_an_account_empty_at_the_first_harvest_is_searched_again_at_the_next(tmp_path):
    log = []
    fakes = _fakes(log)
    main = fakes[account_tag(MAIN)]
    kept, main.messages = main.messages, {}
    conn, report = _harvest(tmp_path, fakes)
    assert {a.role: a.oldest for a in report.accounts}["backlog"] is None
    main.messages = kept                     # the alerts arrive (or the filter is fixed) after the first harvest
    log.clear()
    conn, report = _harvest(tmp_path, fakes, conn=conn)
    assert ("main", "SEARCH all") in log
    assert {a.role: a.oldest for a in report.accounts}["backlog"] == "2026-08"
    log.clear()
    _harvest(tmp_path, fakes, conn=conn)
    assert ("main", "SEARCH all") not in log            # found once, stored, never asked again
