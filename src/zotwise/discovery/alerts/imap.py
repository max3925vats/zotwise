"""Read-only IMAP reader for Scholar Alerts: Gmail, and iCloud Mail for the backlog.

One account at a time, on the host config names for it (`[scholar_imap_hosts]`; Gmail when unnamed). The
password is an app password read from the macOS Keychain (service `zotwise-scholar-imap`, account the
address) and held in memory only. Gmail's mailbox is the one LIST flags `\\All` (All Mail, whatever its local
name), else INBOX with a warning; iCloud has no All Mail, so its mailboxes come from `[scholar_imap_mailboxes]`,
else INBOX with a warning. Each is opened with EXAMINE and messages are fetched with BODY.PEEK, so nothing is
marked read, moved or deleted.

`ReadOnlyImap` is the only way this module talks to the server, and it sends exactly CAPABILITY, LOGIN, LIST,
EXAMINE, UID SEARCH, UID FETCH (BODY.PEEK only; never RFC822 or BINARY) and LOGOUT: any other command raises
ImapRefused before it is sent. CAPABILITY is read-only; imaplib also sends it by itself on connect.

A message whose Message-ID is already cached from any account or mailbox is not fetched again (its headers are
read first with BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]), so a copy in Gmail and iCloud is one message.

No address, password or server text reaches an exception, a log line or output: failures become fixed lines,
raised `from None` so nothing from imaplib is chained.
"""

import email.parser
import email.policy
import imaplib
import logging
import re
import sqlite3
import ssl
import subprocess
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ...config import account_tag
from ...legacy_names import keychain_services, resave_line
from . import cache
from .verify import GMAIL_HOST, ICLOUD_HOST

logger = logging.getLogger(__name__)

KEYCHAIN_SERVICE = "zotwise-scholar-imap"
STORE_COMMAND = f"security add-generic-password -U -s {KEYCHAIN_SERVICE} -a <alerts address> -w"
HOST, PORT = GMAIL_HOST, 993
SENDER = "scholaralerts-noreply@google.com"
CHUNK = 25
TIMEOUT_S = 60     # a stalled handshake or read fails the feed instead of holding the run's lock forever
ALLOWED = ("CAPABILITY", "LOGIN", "LIST", "EXAMINE", "UID SEARCH", "UID FETCH", "LOGOUT")
# Where each host's app password is made, for the fixed error lines.
SETUP = {
    GMAIL_HOST: "make a new Google app password at myaccount.google.com/apppasswords",
    ICLOUD_HOST: "make a new app-specific password at account.apple.com (Sign-In and Security, App-Specific "
                 "Passwords)",
}
MISSING = (f"No Gmail app password in the Keychain for this alerts account (service {KEYCHAIN_SERVICE}): store it "
           f"with `{STORE_COMMAND}`")
REFUSED = (f"Gmail refused the app password for the alerts account: make a new one and store it with "
           f"`{STORE_COMMAND}`")
UNREACHABLE = f"Could not reach {HOST}: check the network and try again"
INBOX_WARNING = "no mailbox flagged \\All (All Mail): reading INBOX, which misses alerts filtered into labels"
NO_MAILBOX_WARNING = ("no mailbox set in [scholar_imap_mailboxes] for this account: reading INBOX, which misses "
                      "alerts a rule files into a folder (`alerts mailboxes --account backlog` lists them)")
THROTTLE_CODES = (b"THROTTLED", b"OVERQUOTA")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_LIST_LINE = re.compile(rb'^\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$')
_UID = re.compile(rb"\bUID (\d+)")
_INTERNALDATE = re.compile(rb'INTERNALDATE "([^"]+)"')


class AlertAccessError(Exception):
    """The Keychain has no password, the server refused it, or the server could not be used. str() is one line."""


class Throttled(AlertAccessError):
    """Gmail answered [THROTTLED] or [OVERQUOTA]: this account stops for today; others go on."""


class ImapRefused(Exception):
    """A command outside ALLOWED (or a FETCH without BODY.PEEK) was about to be sent; it was not."""


def _missing(host: str) -> str:
    if host == GMAIL_HOST:
        return MISSING
    return (f"No app password in the Keychain for this {host} account (service {KEYCHAIN_SERVICE}): "
            f"{SETUP.get(host, 'make an app password')} and store it with `{STORE_COMMAND}`")


def _refused(host: str) -> str:
    if host == GMAIL_HOST:
        return REFUSED
    return f"{host} refused the app password for this account: {SETUP.get(host, 'make a new one')} and store it " \
           f"with `{STORE_COMMAND}`"


def _unreachable(host: str) -> str:
    return f"Could not reach {host}: check the network and try again"


def _server_error(host: str) -> str:
    return f"{host} IMAP answered with an error; nothing was changed. Try again later"


def keychain_password(user: str, runner: Callable[..., Any] = subprocess.run, host: str = GMAIL_HOST) -> str:
    """The account's app password, read with `security find-generic-password -w`; never echoed anywhere."""
    for service in keychain_services(KEYCHAIN_SERVICE):
        try:
            done = runner(["security", "find-generic-password", "-s", service, "-a", user, "-w"],
                          capture_output=True, text=True, check=False)
        except OSError:
            raise AlertAccessError(_missing(host)) from None
        password = (done.stdout or "").strip()
        if done.returncode == 0 and password:
            if service != KEYCHAIN_SERVICE:
                # The address is never printed: the account is named by its tag.
                logger.warning("alerts account %s: app password %s", account_tag(user),
                               resave_line(KEYCHAIN_SERVICE, STORE_COMMAND, "<alerts address>"))
            return password
    raise AlertAccessError(_missing(host))


def _quote(mailbox: str) -> str:
    """A mailbox name as an IMAP astring: quoted when it holds a space or a special character."""
    if mailbox.startswith('"'):
        return mailbox
    if re.search(r'[\s(){%*"\\\]]', mailbox):
        return '"' + mailbox.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return mailbox


class ReadOnlyImap:
    """Wraps an imaplib.IMAP4-like client; sends only the ALLOWED commands."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self._client.debug = 0   # imaplib's debug output would print the LOGIN line

    def _check(self, name: str) -> None:
        if name not in ALLOWED:
            raise ImapRefused(f"IMAP command {name} is not allowed (read-only reader)")

    def command(self, name: str, *args: Any) -> Any:
        """The one door to the server: refuses anything outside ALLOWED before it is sent."""
        name = name.upper()
        self._check(name)
        if name == "CAPABILITY":
            return self._client.capability()
        if name == "LOGIN":
            return self._client.login(*args)
        if name == "LIST":
            return self._client.list('""', "*")
        if name == "EXAMINE":
            # imaplib sends EXAMINE (never SELECT) for readonly=True.
            return self._client.select(_quote(args[0]), readonly=True)
        if name == "UID SEARCH":
            return self._client.uid("SEARCH", *args)
        if name == "UID FETCH":
            parts = str(args[1]).upper()
            if "BODY[" in parts.replace("BODY.PEEK[", ""):
                raise ImapRefused("UID FETCH without BODY.PEEK would mark messages read")
            # RFC822 and RFC822.TEXT set \Seen; BINARY is outside the allowlist whatever its form.
            if re.search(r"\b(RFC822|BINARY)\b", parts):
                raise ImapRefused("UID FETCH of RFC822 or BINARY is not allowed (BODY.PEEK only)")
            return self._client.uid("FETCH", *args)
        return self._client.logout()

    def response(self, code: str) -> Any:
        """A code from the last server response (UIDVALIDITY); sends nothing."""
        return self._client.response(code)


@dataclass(frozen=True)
class Source:
    """One alert account as config gives it: the address (never shown), its host and its mailboxes."""

    user: str = field(repr=False)
    host: str = GMAIL_HOST
    mailboxes: Tuple[str, ...] = ()

    @property
    def tag(self) -> str:
        return account_tag(self.user)


@dataclass
class Session:
    """A logged-in, read-only connection to one source, reused for every month of a harvest."""

    imap: ReadOnlyImap
    source: Source
    host: str


@dataclass
class FetchResult:
    """One account's fetch. Names the account by tag only."""

    account: str
    mailbox: str = ""
    found: int = 0           # UIDs the search returned
    cached: int = 0          # already in the cache by msg_uid
    duplicates: int = 0      # copies skipped: the Message-ID is cached from any account or mailbox
    fetched: int = 0
    bytes: int = 0           # message bytes downloaded
    stopped: Optional[str] = None     # "max_mb" when the byte budget ran out
    msg_uids: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def _imap_date(d: date) -> str:
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"


def _unquote(name: str) -> str:
    name = name.strip()
    if name.startswith('"') and name.endswith('"'):
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return name


def list_mailboxes(lines: Sequence[Any]) -> List[Tuple[str, Tuple[str, ...]]]:
    """(name, flags) per LIST line."""
    out = []
    for line in lines:
        if not isinstance(line, bytes):
            continue
        m = _LIST_LINE.match(line.strip())
        if m:
            flags = tuple(f.decode("utf-8", "replace") for f in m.group("flags").split())
            out.append((_unquote(m.group("name").decode("utf-8", "replace")), flags))
    return out


def pick_mailbox(lines: Sequence[Any]) -> Tuple[str, Optional[str]]:
    """The mailbox flagged \\All, else INBOX with the warning line."""
    for name, flags in list_mailboxes(lines):
        if "\\all" in (f.lower() for f in flags):
            return name, None
    return "INBOX", INBOX_WARNING


def _records(data: Sequence[Any]) -> List[Tuple[bytes, bytes]]:
    """(metadata, literal) per message from an imaplib FETCH answer; metadata after the literal is joined on."""
    out: List[Tuple[bytes, bytes]] = []
    for item in data or []:
        if isinstance(item, tuple):
            out.append((bytes(item[0]), bytes(item[1])))
        elif isinstance(item, bytes) and out:
            out[-1] = (out[-1][0] + b" " + item, out[-1][1])
    return out


def _throttled(data: Any) -> bool:
    text = b" ".join(x if isinstance(x, bytes) else str(x).encode() for x in (data or []) if x is not None)
    return any(code in text.upper() for code in THROTTLE_CODES)


def _ok(answer: Any, host: str = GMAIL_HOST) -> List[Any]:
    typ, data = answer
    if typ != "OK":
        if _throttled(data):
            raise Throttled(f"{host} is limiting this account ([THROTTLED] or [OVERQUOTA]); it stops here, run "
                            "again tomorrow")
        raise AlertAccessError(_server_error(host))
    return list(data or [])


def _message_id(raw: bytes) -> Optional[str]:
    headers = email.parser.BytesHeaderParser(policy=email.policy.compat32).parsebytes(raw)
    value = headers.get("Message-ID")
    return str(value).strip() or None if value else None


def _internaldate(meta: bytes) -> Optional[datetime]:
    m = _INTERNALDATE.search(meta)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1).decode().strip(), "%d-%b-%Y %H:%M:%S %z")
    except ValueError:
        return None


def _default_connect(host: str = GMAIL_HOST) -> Any:
    # A verifying context: Python 3.11's imaplib default checks neither the certificate nor the host name, and
    # LOGIN sends the app password.
    return imaplib.IMAP4_SSL(host, PORT, ssl_context=ssl.create_default_context(), timeout=TIMEOUT_S)


def open_session(source: Source, connect: Optional[Callable[[], Any]] = None,
                 password_reader: Optional[Callable[[str], str]] = None) -> Session:
    """Logs in once. `connect` (tests) is called with no argument; the default connects to the source's host."""
    host = source.host
    if password_reader is None:
        password = keychain_password(source.user, host=host)
    else:
        password = password_reader(source.user)
    try:
        imap = ReadOnlyImap(connect() if connect is not None else _default_connect(host))
    except (OSError, imaplib.IMAP4.error):
        raise AlertAccessError(_unreachable(host)) from None
    try:
        imap.command("LOGIN", source.user, password)
    except imaplib.IMAP4.error:
        raise AlertAccessError(_refused(host)) from None
    except OSError:
        raise AlertAccessError(_unreachable(host)) from None
    finally:
        del password
    return Session(imap, source, host)


def close_session(session: Session) -> None:
    try:
        session.imap.command("LOGOUT")
    except (OSError, imaplib.IMAP4.error):
        pass


def mailboxes_to_read(session: Session) -> Tuple[List[Tuple[str, bool]], List[str]]:
    """([(mailbox, is the account's default)], warnings). The default mailbox (Gmail's \\All, or a single INBOX)
    keeps the short msg_uid form; any other gets a mailbox tag."""
    names = list_mailboxes(_ok(session.imap.command("LIST"), session.host))
    if session.source.mailboxes:
        chosen = list(session.source.mailboxes)
        single_inbox = chosen == ["INBOX"]
        return [(m, single_inbox) for m in chosen], []
    if session.host == GMAIL_HOST:
        for name, flags in names:
            if "\\all" in (f.lower() for f in flags):
                return [(name, True)], []
        return [("INBOX", True)], [INBOX_WARNING]
    return [("INBOX", True)], [NO_MAILBOX_WARNING]


def mailbox_names(session: Session) -> List[Tuple[str, Tuple[str, ...]]]:
    """`alerts mailboxes`: every mailbox and its flags (read-only LIST). A server error or a dropped connection
    is an AlertAccessError, one line naming the host, as a fetch says it."""
    try:
        return list_mailboxes(_ok(session.imap.command("LIST"), session.host))
    except imaplib.IMAP4.error:
        raise AlertAccessError(_server_error(session.host)) from None
    except OSError:
        raise AlertAccessError(_unreachable(session.host)) from None


def examine(session: Session, mailbox: str) -> int:
    _ok(session.imap.command("EXAMINE", mailbox), session.host)
    _, values = session.imap.response("UIDVALIDITY")
    return int((values or [b"0"])[0] or 0)


def _search(session: Session, *criteria: str) -> List[int]:
    try:
        found = _ok(session.imap.command("UID SEARCH", "FROM", f'"{SENDER}"', *criteria), session.host)
    except imaplib.IMAP4.error:
        # A server answering BAD to the search (no fallback search is built): this account stops.
        raise AlertAccessError(f"{session.host} refused the alert search (FROM, SINCE, BEFORE); this account "
                               "stops here") from None
    return sorted({int(x) for chunk in found if chunk for x in bytes(chunk).split()})


def search_range(session: Session, since: date, until: date) -> List[int]:
    """UIDs of alert messages in the examined mailbox from `since` to `until`, both inclusive."""
    return _search(session, "SINCE", _imap_date(since), "BEFORE", _imap_date(until + timedelta(days=1)))


def oldest_date(session: Session, mailbox: str, probe: int = CHUNK) -> Optional[date]:
    """The oldest INTERNALDATE among the mailbox's lowest UIDs from the sender, searched over all time (one
    search, one INTERNALDATE fetch); None when the mailbox holds no alert."""
    examine(session, mailbox)
    uids = _search(session)
    if not uids:
        return None
    answer = _ok(session.imap.command("UID FETCH", ",".join(map(str, uids[:probe])), "(INTERNALDATE)"), session.host)
    dates = [d for d in (_internaldate(item if isinstance(item, bytes) else bytes(item[0])) for item in answer
                         if isinstance(item, (bytes, tuple))) if d is not None]
    return min(dates).date() if dates else None


def fetch_uids(session: Session, conn: sqlite3.Connection, data_dir: Path, mailbox: str, default: bool,
               uidvalidity: int, uids: Sequence[int], now: datetime, result: FetchResult,
               max_bytes: Optional[int] = None) -> None:
    """Caches the given UIDs of the examined mailbox that are not cached yet and are no copy of a cached
    message. Stops cleanly (`result.stopped = "max_mb"`) once `max_bytes` of messages were downloaded."""
    tag = session.source.tag
    mtag = None if default else cache.mailbox_tag(mailbox)
    have = cache.cached_uids(conn, tag, uidvalidity, mailbox)
    todo = [u for u in uids if u not in have]
    result.cached += len(uids) - len(todo)
    known = cache.known_message_ids(conn)
    if known and todo:
        todo = _drop_known(session, todo, known, result)
    for i in range(0, len(todo), CHUNK):
        if max_bytes is not None and result.bytes >= max_bytes:
            result.stopped = "max_mb"
            return
        chunk = todo[i:i + CHUNK]
        answer = _ok(session.imap.command("UID FETCH", ",".join(map(str, chunk)), "(BODY.PEEK[] INTERNALDATE)"),
                     session.host)
        for meta, raw in _records(answer):
            m = _UID.search(meta)
            when = _internaldate(meta)
            if not m or when is None:
                continue
            uid = int(m.group(1))
            path = cache.cache_path(data_dir, tag, uidvalidity, uid, when, mtag)
            cache.write_once(path, raw)
            key = cache.record(conn, tag=tag, uidvalidity=uidvalidity, uid=uid, mailbox=mailbox,
                               message_id=_message_id(raw), internaldate=when, path=path, data_dir=data_dir,
                               now=now, host=session.host, mailbox_tag=mtag)
            result.fetched += 1
            result.bytes += len(raw)
            result.msg_uids.append(key)


def _drop_known(session: Session, todo: List[int], known: Set[str], result: FetchResult) -> List[int]:
    """UIDs whose Message-ID is already cached (any account, mailbox or UIDVALIDITY) are not fetched again."""
    dup: set = set()
    for i in range(0, len(todo), CHUNK):
        chunk = todo[i:i + CHUNK]
        answer = _ok(session.imap.command("UID FETCH", ",".join(map(str, chunk)),
                                          "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"), session.host)
        for meta, raw in _records(answer):
            m = _UID.search(meta)
            if m and _message_id(raw) in known:
                dup.add(int(m.group(1)))
    result.duplicates += len(dup)
    return [u for u in todo if u not in dup]


def fetch_session(session: Session, conn: sqlite3.Connection, data_dir: Path, since: date, until: date,
                  now: datetime, result: FetchResult, max_bytes: Optional[int] = None) -> None:
    """Every mailbox of the source, `since` to `until`, on an open session."""
    boxes, warnings = mailboxes_to_read(session)
    result.warnings.extend(warnings)
    for mailbox, default in boxes:
        result.mailbox = ", ".join(x for x in (result.mailbox, mailbox) if x)
        uidvalidity = examine(session, mailbox)
        uids = search_range(session, since, until)
        result.found += len(uids)
        fetch_uids(session, conn, data_dir, mailbox, default, uidvalidity, uids, now, result, max_bytes)
        if result.stopped:
            return


def fetch(conn: sqlite3.Connection, data_dir: Path, user: str, since: date, until: date, now: datetime,
          connect: Optional[Callable[[], Any]] = None,
          password_reader: Optional[Callable[[str], str]] = None,
          host: str = GMAIL_HOST, mailboxes: Sequence[str] = ()) -> FetchResult:
    """Caches every alert message of one account from `since` to `until` (both inclusive) not cached yet."""
    source = Source(user, host, tuple(mailboxes))
    result = FetchResult(account=source.tag)
    session = open_session(source, connect, password_reader)
    try:
        fetch_session(session, conn, data_dir, since, until, now, result)
    except imaplib.IMAP4.error:
        raise AlertAccessError(_server_error(host)) from None
    except OSError:
        raise AlertAccessError(_unreachable(host)) from None
    finally:
        close_session(session)
    return result


@dataclass
class AgainResult:
    """One account's `alerts fetch --again`: the messages whose cached file the tidy deleted, fetched back.
    Names the account by tag only."""

    account: str
    wanted: int = 0
    fetched: int = 0
    not_found: int = 0       # no longer in the mailbox, or its Message-ID no longer matches
    bytes: int = 0
    msg_uids: List[str] = field(default_factory=list)


def _by_message_id(session: Session, uids: Sequence[int]) -> Dict[str, int]:
    """Message-ID -> UID for these UIDs of the examined mailbox (headers only, BODY.PEEK)."""
    out: Dict[str, int] = {}
    for i in range(0, len(uids), CHUNK):
        chunk = list(uids[i:i + CHUNK])
        answer = _ok(session.imap.command("UID FETCH", ",".join(map(str, chunk)),
                                          "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"), session.host)
        for meta, raw in _records(answer):
            m = _UID.search(meta)
            mid = _message_id(raw)
            if m and mid:
                out.setdefault(mid, int(m.group(1)))
    return out


def _again_mailbox(session: Session, conn: sqlite3.Connection, data_dir: Path, mailbox: str,
                   rows: Sequence[sqlite3.Row], result: AgainResult) -> None:
    """Fetches these rows' messages back from one mailbox into their own cache paths. A UID is the message's
    under the UIDVALIDITY it was cached under; after a UIDVALIDITY change it is found by its Message-ID among the
    alerts of its dates instead. A message whose Message-ID differs from the cached one is not taken."""
    uidvalidity = examine(session, mailbox)
    by_uid: Dict[int, sqlite3.Row] = {}
    moved = []
    for r in rows:
        if int(r["uidvalidity"] or 0) == uidvalidity:
            by_uid[int(r["uid"])] = r
        else:
            moved.append(r)
    if moved:
        days = [date.fromisoformat((r["alert_date"] or "")[:10]) for r in moved if (r["alert_date"] or "")[:10]]
        found = _by_message_id(session, search_range(session, min(days) - timedelta(days=1),
                                                     max(days) + timedelta(days=1))) if days else {}
        for r in moved:
            uid = found.get(r["message_id"] or "")
            if uid is not None and uid not in by_uid:
                by_uid[uid] = r
    uids = sorted(by_uid)
    for i in range(0, len(uids), CHUNK):
        chunk = uids[i:i + CHUNK]
        answer = _ok(session.imap.command("UID FETCH", ",".join(map(str, chunk)), "(BODY.PEEK[] INTERNALDATE)"),
                     session.host)
        for meta, raw in _records(answer):
            m = _UID.search(meta)
            row = by_uid.get(int(m.group(1))) if m else None
            if row is None or (row["message_id"] and _message_id(raw) != row["message_id"]):
                continue
            # Back to the path the row names, so every reader finds it where it was.
            cache.write_once(data_dir / row["path"], raw)
            conn.execute("UPDATE alert_messages SET raw_removed_at = NULL WHERE msg_uid = ?", (row["msg_uid"],))
            conn.commit()
            result.fetched += 1
            result.bytes += len(raw)
            result.msg_uids.append(row["msg_uid"])


def fetch_again(conn: sqlite3.Connection, data_dir: Path, user: str, rows: Sequence[sqlite3.Row],
                connect: Optional[Callable[[], Any]] = None, password_reader: Optional[Callable[[str], str]] = None,
                host: str = GMAIL_HOST) -> AgainResult:
    """Fetches back, read-only as every fetch, the messages of these `alert_messages` rows (all of this account)
    whose cached file the tidy deleted, each from the mailbox it was cached from, and clears their
    `raw_removed_at`."""
    source = Source(user, host)
    result = AgainResult(account=source.tag, wanted=len(rows))
    if not rows:
        return result
    session = open_session(source, connect, password_reader)
    try:
        boxes: Dict[str, List[sqlite3.Row]] = {}
        for r in rows:
            boxes.setdefault(r["mailbox"] or "INBOX", []).append(r)
        for mailbox, mine in sorted(boxes.items()):
            _again_mailbox(session, conn, data_dir, mailbox, mine, result)
    except imaplib.IMAP4.error:
        raise AlertAccessError(_server_error(host)) from None
    except OSError:
        raise AlertAccessError(_unreachable(host)) from None
    finally:
        close_session(session)
    result.not_found = result.wanted - result.fetched
    return result


def fetch_summary(r: FetchResult) -> str:
    """One output line; the account by tag, never the address."""
    return (f"account {r.account}: mailbox {r.mailbox or '-'}, {r.found} alert messages in range, {r.cached} "
            f"already cached, {r.duplicates} copies skipped, {r.fetched} fetched")


def as_dict(r: FetchResult) -> Dict[str, Any]:
    return {"account": r.account, "mailbox": r.mailbox, "found": r.found, "cached": r.cached,
            "duplicates": r.duplicates, "fetched": r.fetched}
