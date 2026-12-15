"""`discovery backlog harvest`: every alert account, month by month, newest
first, into the raw cache; then parse.

Accounts: `scholar_imap_user`, then every `scholar_imap_backlog_users` entry (Gmail or iCloud); within a month the
alerts account goes first. Each account logs in once per harvest and keeps its read-only session for every month
(alerts/imap.py, unchanged allowlist). Its oldest month is found once, with one search over all time, and stored
in `backlog_state`; months before it are never searched. An account with no alerts at all is searched over all
time again at the next harvest, until one is found.

A month is done when every UID its search returned is cached (or skipped as a copy of a cached message); done
months are not searched again, and `--redo-month YYYY-MM` clears one. The current month is never marked done, since
alerts still arrive in it. An interrupted month is searched again and only its missing UIDs are fetched.

Limits: Gmail caps IMAP downloads at about 2,500 MB a day per account, so a harvest stops cleanly once it has
fetched `--max-mb` (default 1500) and says to run again tomorrow. A [THROTTLED] or [OVERQUOTA] answer stops that
account only. Output names accounts by tag, never by address.
"""

import imaplib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ...config import Config
from ..alerts.imap import (AlertAccessError, FetchResult, Session, Source, close_session, examine,
                           fetch_uids, mailboxes_to_read, oldest_date, open_session, search_range)
from ..alerts.parse import ParseReport, parse_cached

DEFAULT_MAX_MB = 1500
MB = 1024 * 1024
WEEKLY, BACKLOG_ROLE = "weekly", "backlog"
Connect = Callable[[Source], Any]      # tests: a fake IMAP client per source


@dataclass
class AccountReport:
    """One account's harvest, by tag."""

    tag: str
    role: str
    host: str
    oldest: Optional[str] = None        # YYYY-MM
    newest: Optional[str] = None
    months_done: int = 0
    months_left: int = 0
    fetched: int = 0
    copies: int = 0
    bytes: int = 0
    stopped: Optional[str] = None       # why this account stopped early (one line)
    warnings: List[str] = field(default_factory=list)

    def line(self) -> str:
        span = f"{self.oldest} to {self.newest}" if self.oldest else "no alerts found"
        return (f"account {self.tag} ({self.role}, {self.host}): months done {self.months_done}, left "
                f"{self.months_left} ({span}); fetched {self.fetched} messages ({self.bytes / MB:.1f} MB), "
                f"copies skipped {self.copies}")


@dataclass
class HarvestReport:
    accounts: List[AccountReport] = field(default_factory=list)
    budget_stop: bool = False
    parse: Optional[ParseReport] = None


def sources(cfg: Config) -> List[Tuple[str, Source]]:
    """(role, source) for every configured account, the alerts account first."""
    out: List[Tuple[str, Source]] = []
    if cfg.scholar_imap_user:
        u = cfg.scholar_imap_user
        out.append((WEEKLY, Source(u, cfg.imap_host(u), cfg.imap_mailboxes(u))))
    for u in cfg.scholar_imap_backlog_users:
        out.append((BACKLOG_ROLE, Source(u, cfg.imap_host(u), cfg.imap_mailboxes(u))))
    return out


def month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def month_bounds(month: str) -> Tuple[date, date]:
    """First and last day of YYYY-MM."""
    first = date(int(month[:4]), int(month[5:7]), 1)
    nxt = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


def months_back(newest: str, oldest: str) -> List[str]:
    """YYYY-MM from `newest` back to `oldest`, inclusive, newest first."""
    out = []
    d, _ = month_bounds(newest)
    stop, _ = month_bounds(oldest)
    while d >= stop:
        out.append(month_key(d))
        d = (d - timedelta(days=1)).replace(day=1)
    return out


def _state(conn: sqlite3.Connection, key: str) -> Optional[Any]:
    row = conn.execute("SELECT value FROM backlog_state WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _set_state(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute("INSERT OR REPLACE INTO backlog_state (key, value) VALUES (?, ?)", (key, json.dumps(value)))
    conn.commit()


def _oldest_month(conn: sqlite3.Connection, session: Session) -> Optional[str]:
    """The account's oldest alert month: stored after the first search over all time that finds one. An account
    found empty is searched again at the next harvest: its alerts may arrive, or its filter be fixed, later."""
    key = f"oldest_month:{session.source.tag}"
    stored = _state(conn, key)
    if stored:
        return str(stored)
    boxes, _ = mailboxes_to_read(session)
    dates = [d for d in (oldest_date(session, mailbox) for mailbox, _ in boxes) if d is not None]
    oldest = month_key(min(dates)) if dates else ""
    _set_state(conn, key, oldest)
    return oldest or None


def _done_months(conn: sqlite3.Connection, tag: str) -> set:
    return {r[0] for r in conn.execute("SELECT month FROM backlog_months WHERE account = ? AND done_at IS NOT NULL",
                                       (tag,))}


def _harvest_month(conn: sqlite3.Connection, data_dir: Path, session: Session, month: str, now: datetime,
                   current: str, budget_left: int, report: AccountReport) -> Tuple[int, bool]:
    """Searches and fetches one month of one account. Returns (bytes fetched, stopped on the byte budget)."""
    first, last = month_bounds(month)
    boxes, warnings = mailboxes_to_read(session)
    for w in warnings:
        if w not in report.warnings:
            report.warnings.append(w)
    result = FetchResult(account=session.source.tag)
    for mailbox, default in boxes:
        uidvalidity = examine(session, mailbox)
        uids = search_range(session, first, last)
        result.found += len(uids)
        fetch_uids(session, conn, data_dir, mailbox, default, uidvalidity, uids, now, result, budget_left)
        if result.stopped:
            break
    have = result.cached + result.fetched + result.duplicates
    done = now.isoformat() if (have >= result.found and not result.stopped and month != current) else None
    conn.execute("INSERT OR REPLACE INTO backlog_months (account, month, found, cached, done_at) VALUES (?,?,?,?,?)",
                 (session.source.tag, month, result.found, have, done))
    conn.commit()
    report.fetched += result.fetched
    report.copies += result.duplicates
    report.bytes += result.bytes
    return result.bytes, bool(result.stopped)


def _bound(connect: Optional[Connect], source: Source) -> Optional[Callable[[], Any]]:
    """The test connect factory bound to one source; None leaves the default (the source's host)."""
    if connect is None:
        return None
    return lambda: connect(source)


def _months(conn: sqlite3.Connection, data_dir: Path, sessions: Dict[str, Session], by_tag: Dict[str, AccountReport],
            oldest: Dict[str, str], current: str, now: datetime, budget: int) -> bool:
    """Every month newest first, the accounts in config order within it. True when the byte budget ran out."""
    for month in months_back(current, min(oldest.values())):
        for tag, session in sessions.items():
            acct = by_tag[tag]
            if acct.stopped or tag not in oldest or month < oldest[tag] or month in _done_months(conn, tag):
                continue
            try:
                used, hit = _harvest_month(conn, data_dir, session, month, now, current, budget, acct)
            except AlertAccessError as exc:          # Throttled among them: this account stops, others go on
                acct.stopped = str(exc)
                continue
            except (imaplib.IMAP4.error, OSError):
                acct.stopped = f"{session.host} failed during the harvest; run again to resume"
                continue
            budget -= used
            if hit or budget <= 0:
                return True
    return False


def harvest(conn: sqlite3.Connection, cfg: Config, now: datetime, max_mb: int = DEFAULT_MAX_MB,
            redo_month: Optional[str] = None, connect: Optional[Connect] = None,
            password_reader: Optional[Callable[[str], str]] = None) -> HarvestReport:
    """The harvest proper (module docstring)."""
    report = HarvestReport()
    if redo_month:
        conn.execute("UPDATE backlog_months SET done_at = NULL WHERE month = ?", (redo_month,))
        conn.commit()
    current = month_key(now.date())
    sessions: Dict[str, Session] = {}
    oldest: Dict[str, str] = {}
    by_tag: Dict[str, AccountReport] = {}
    for role, source in sources(cfg):
        acct = AccountReport(source.tag, role, source.host)
        report.accounts.append(acct)
        by_tag[source.tag] = acct
        try:
            session = open_session(source, _bound(connect, source), password_reader)
        except AlertAccessError as exc:
            acct.stopped = str(exc)
            continue
        sessions[source.tag] = session
        try:
            first = _oldest_month(conn, session)
        except (AlertAccessError, imaplib.IMAP4.error, OSError) as exc:
            acct.stopped = str(exc) if isinstance(exc, AlertAccessError) else "the server failed; try again later"
            continue
        if first:
            oldest[source.tag] = first
            acct.oldest, acct.newest = first, current
    try:
        if oldest:
            report.budget_stop = _months(conn, cfg.data_dir, sessions, by_tag, oldest, current, now, max_mb * MB)
    finally:
        for session in sessions.values():
            close_session(session)
    for tag, acct in by_tag.items():
        if tag in oldest:
            months = months_back(current, oldest[tag])
            done = _done_months(conn, tag)
            acct.months_done = sum(1 for m in months if m in done)
            acct.months_left = len(months) - acct.months_done
    report.parse = parse_cached(conn, cfg.data_dir, now)
    return report


def month_table(conn: Optional[sqlite3.Connection], verbose: bool) -> List[str]:
    """`alerts status`: the backlog month table per account tag (left months always; every month with --verbose)."""
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT * FROM backlog_months ORDER BY account, month DESC").fetchall()
    except sqlite3.OperationalError:
        return []
    if not rows:
        return []
    lines = ["  backlog harvest months:"]
    for tag in sorted({r["account"] for r in rows}):
        mine = [r for r in rows if r["account"] == tag]
        left = [r for r in mine if r["done_at"] is None]
        lines.append(f"    account {tag}: {len(mine) - len(left)} done, {len(left)} not done"
                     + (f" ({', '.join(r['month'] for r in left[:12])}{' ...' if len(left) > 12 else ''})"
                        if left else ""))
        if verbose:
            lines += [f"      {r['month']}: found {r['found']}, cached {r['cached']}"
                      + (" (done)" if r["done_at"] else "") for r in mine]
    return lines


__all__ = ["DEFAULT_MAX_MB", "HarvestReport", "harvest", "month_bounds", "month_table", "months_back", "sources"]
