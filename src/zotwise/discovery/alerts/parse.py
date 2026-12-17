"""Scholar Alert parser. Stdlib only; reads the raw cache, never the server.

Each listing in an alert's HTML is an `<h3>` holding an `a.gse_alrt_title` link (optionally after a `[PDF]`
style tag), then a `<div>` author and venue line, then a `div.gse_alrt_sni` snippet. The parser takes those
raw, unwraps Scholar's `scholar_url?url=` redirect, and splits the author line. It does not guess: a message
from the alerts sender whose markup it does not know is `unparsed`, a notice that is no alert is `not_alert`.
Before any of that, a message must pass the sender check (verify.py): one that fails is `rejected` with its
reason, writes no listings, and loses any sightings it gave (a candidate left with none is retired).

Raising ALERT_PARSER_VERSION makes `alerts parse` re-parse every message parsed under an older version.
"""

import email
import email.policy
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import Message
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qs, urlsplit

from .verify import GMAIL_HOST, verify

ALERT_PARSER_VERSION = 3       # 2: the sender and DKIM verdict check; 3: iCloud's verdict block
PARSED, UNPARSED, NOT_ALERT, REJECTED = "parsed", "unparsed", "not_alert", "rejected"
KINDS = ("rel", "art", "kw", "cit")
# Subject suffixes of the alert forms; a sender message with none of them and no listing markup is
# a notice (confirmation, account), not an alert.
SUBJECT_KINDS = (("new related research", "rel"), ("new articles", "art"), ("new results", "kw"),
                 ("new citations", "cit"), ("new citation", "cit"))
_TAG = re.compile(r"\[(PDF|HTML|BOOK|CITATION|B|C|DOC|PS)\]", re.I)
_SPACE = re.compile(r"\s+")
_YEAR = re.compile(r"(?:^|,\s*)((?:19|20)\d\d)$")
ELLIPSIS = "…"


@dataclass(frozen=True)
class AuthorLine:
    """An author and venue line, split: authors before the last ` - `, `venue, year` after."""

    authors: Tuple[str, ...]
    first_surname: Optional[str]
    first_initials: Optional[str]
    venue: Optional[str]
    venue_truncated: bool
    year: Optional[int]


@dataclass
class Listing:
    title: str
    format: Optional[str]
    url: Optional[str]
    authors_venue: str
    snippet: str
    kind: Optional[str]


@dataclass
class ParsedMessage:
    status: str
    date: Optional[str]
    subject: str
    kind: str
    alert_query: Optional[str]
    listings: List[Listing] = field(default_factory=list)
    reject_reason: Optional[str] = None
    authserv_id: Optional[str] = None
    dkim_domains: Tuple[str, ...] = ()


def _clean(text: str) -> str:
    return _SPACE.sub(" ", text.replace("\xa0", " ")).strip()


def split_author_line(line: str) -> AuthorLine:
    """Authors, first author surname and initials, venue (ellipsis dropped, flagged), year."""
    line = _clean(line)
    head, sep, tail = line.rpartition(" - ")
    if not sep:
        head, tail = line, ""
    names = [n.strip() for n in head.rstrip(ELLIPSIS).split(",") if n.strip().strip(ELLIPSIS)]
    surname = initials = None
    if names:
        tokens = names[0].split()
        # "Nass1a" -> "Nass": affiliation digits and the marks after them; then any trailing non-letters.
        last = re.sub(r"\d.*$", "", tokens[-1])
        last = re.sub(r"[^\w'-]+$|_+$", "", last)
        surname = last or None
        initials = " ".join(tokens[:-1]) or None
    year = None
    venue_part = tail.strip()
    m = _YEAR.search(venue_part)
    if m:
        year = int(m.group(1))
        venue_part = venue_part[:m.start()].strip()
    truncated = venue_part.endswith(ELLIPSIS)
    venue = venue_part.rstrip(ELLIPSIS).rstrip(" ,") or None
    return AuthorLine(tuple(names), surname, initials, venue, truncated, year)


def target_url(href: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """(target URL, folt kind) from a listing link: Scholar's redirect is unwrapped and percent-decoded once."""
    if not href:
        return None, None
    parts = urlsplit(href)
    if "scholar.google." in parts.netloc and parts.path.endswith("/scholar_url"):
        query = parse_qs(parts.query)
        url = (query.get("url") or [""])[0] or None
        return url, (query.get("folt") or [""])[0] or None
    return href, None


class _AlertHTML(HTMLParser):
    """Walks the alert HTML once, collecting listings and the footer's followed author."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.listings: List[Dict[str, object]] = []
        self.has_markup = False
        self._cur: Optional[Dict[str, object]] = None
        self._in_h3 = self._in_title = False
        self._grab: Optional[str] = None       # "authors" or "snippet" while inside that div
        self._depth = 0                        # div nesting inside the grabbed div
        self._text: List[str] = []             # all text, for the footer
        self._anchor: Optional[List[str]] = None
        self._anchor_before = ""
        self.anchors: List[Tuple[str, str]] = []   # (text before, anchor text)

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if any(c.startswith("gse_alrt") for c in classes):
            self.has_markup = True
        if tag == "h3":
            self._in_h3 = True
            self._cur = {"title": [], "prefix": [], "href": None, "authors": [], "snippet": [], "linked": False}
            self.listings.append(self._cur)
        elif tag == "a":
            if self._in_h3 and self._cur is not None and "gse_alrt_title" in classes:
                self._in_title = True
                self._cur["href"], self._cur["linked"] = a.get("href"), True
            elif not self._in_h3:
                self._anchor, self._anchor_before = [], "".join(self._text)[-300:]
        elif tag == "div":
            if self._grab:
                self._depth += 1
            elif self._cur is not None and not self._in_h3:
                if "gse_alrt_sni" in classes:
                    self._grab, self._depth = "snippet", 0
                elif not self._cur["authors"] and not self._cur["snippet"]:
                    self._grab, self._depth = "authors", 0
        elif tag == "br" and self._grab == "snippet":
            self._buf().append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag == "h3":
            self._in_h3 = self._in_title = False
        elif tag == "a":
            self._in_title = False
            if self._anchor is not None:
                self.anchors.append((self._anchor_before, "".join(self._anchor)))
                self._anchor = None
        elif tag == "div" and self._grab:
            if self._depth:
                self._depth -= 1
            else:
                if self._grab == "snippet":
                    self._cur = None    # a listing ends with its snippet
                self._grab = None

    def _buf(self) -> List[str]:
        assert self._cur is not None
        key = self._grab if self._grab else ("title" if self._in_title else "prefix")
        buf = self._cur[key]
        assert isinstance(buf, list)
        return buf

    def handle_data(self, data: str) -> None:
        self._text.append(data)
        if self._anchor is not None:
            self._anchor.append(data)
        if self._cur is not None and (self._in_h3 or self._grab):
            self._buf().append(data)


def _html_part(msg: Message) -> Optional[str]:
    for part in msg.walk():
        if part.get_content_type() == "text/html":
            payload = part.get_payload(decode=True)
            if isinstance(payload, bytes):
                try:
                    return payload.decode(part.get_content_charset() or "utf-8", "replace")
                except LookupError:
                    # An unknown charset: read as UTF-8 rather than fail the whole run on one message.
                    return payload.decode("utf-8", "replace")
    return None


def _subject_kind(subject: str) -> Optional[str]:
    low = subject.lower()
    for suffix, kind in SUBJECT_KINDS:
        if low.endswith(suffix):
            return kind
    return None


def _listing(raw: Dict[str, object]) -> Optional[Listing]:
    def joined(key: str) -> str:
        value = raw[key]
        return "".join(value) if isinstance(value, list) else ""
    prefix = _clean(joined("prefix"))
    tags = _TAG.findall(prefix)
    if raw["linked"]:
        title = _clean(_TAG.sub("", joined("title")))
        tags += _TAG.findall(joined("title"))
    elif any(t.upper() == "CITATION" for t in tags):
        title = _clean(_TAG.sub("", prefix))    # a [CITATION] with no link: the h3 text is the title
    else:
        return None
    if not title:
        return None
    href = raw["href"] if isinstance(raw["href"], str) else None
    url, kind = target_url(href)
    return Listing(title=title, format=tags[0].upper() if tags else None, url=url,
                   authors_venue=_clean(joined("authors")), snippet=_clean(joined("snippet")), kind=kind)


def _followed(anchors: List[Tuple[str, str]]) -> Optional[str]:
    """The footer link after "... research by" or "... articles by": the followed author."""
    for before, text in anchors:
        if _clean(before).lower().endswith(" by") and _clean(text):
            return _clean(text)
    return None


def parse_message(raw: bytes, host: str = GMAIL_HOST) -> ParsedMessage:
    """One message read from `host` (the account's IMAP host). A message failing the sender check is
    `rejected` before its HTML is read."""
    verdict = verify(raw, host)
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    subject = _clean(str(msg.get("Subject") or ""))
    when = None
    try:
        dt = parsedate_to_datetime(str(msg.get("Date")))
        when = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, IndexError):
        pass
    if not verdict.ok:
        return ParsedMessage(status=REJECTED, date=when, subject=subject, kind="unknown", alert_query=None,
                             reject_reason=verdict.reason, authserv_id=verdict.authserv_id,
                             dkim_domains=verdict.dkim_domains)
    html = _html_part(msg)
    walker = _AlertHTML()
    if html:
        walker.feed(html)
        walker.close()
    listings = [x for x in (_listing(r) for r in walker.listings) if x is not None]
    folts = Counter(x.kind for x in listings if x.kind in KINDS)
    kind = folts.most_common(1)[0][0] if folts else (_subject_kind(subject) or "unknown")
    if kind in ("rel", "art"):
        query = _followed(walker.anchors) or subject.rpartition(" - ")[0] or subject
    elif kind == "kw":
        query = subject.rpartition(" - ")[0] or subject
    else:
        query = subject
    if listings:
        status = PARSED
    elif not walker.has_markup and _subject_kind(subject) is None:
        status = NOT_ALERT
    else:
        status = UNPARSED
    return ParsedMessage(status=status, date=when, subject=subject, kind=kind if status != NOT_ALERT else "unknown",
                         alert_query=query or None, listings=listings, authserv_id=verdict.authserv_id,
                         dkim_domains=verdict.dkim_domains)


@dataclass
class ParseReport:
    parsed: int = 0
    unparsed: int = 0
    not_alert: int = 0
    rejected: int = 0
    listings: int = 0
    missing: int = 0
    # Of the missing, the files the tidy deleted (`raw_removed_at` set), and the range of their alert dates, for the
    # `alerts fetch --again` that brings them back.
    removed: int = 0
    removed_from: str = ""
    removed_to: str = ""
    retired: int = 0          # candidates left with no sighting after a newly rejected message lost its own
    unparsed_ids: List[str] = field(default_factory=list)
    rejected_by: Counter = field(default_factory=Counter)


def _due(conn: sqlite3.Connection, reparse: bool, version: int,
         only: Optional[Sequence[str]] = None) -> List[sqlite3.Row]:
    if only is not None:
        # Just these messages, whatever their state: `alerts fetch --again` parses what it fetched back.
        rows: List[sqlite3.Row] = []
        for start in range(0, len(only), 500):
            chunk = list(only[start:start + 500])
            rows += conn.execute(f"SELECT * FROM alert_messages WHERE msg_uid IN ({', '.join('?' * len(chunk))})",
                                 chunk).fetchall()
        return sorted(rows, key=lambda r: r["msg_uid"])
    if reparse:
        return conn.execute("SELECT * FROM alert_messages ORDER BY msg_uid").fetchall()
    return conn.execute("SELECT * FROM alert_messages WHERE parsed_at IS NULL OR parser_version IS NULL "
                        "OR parser_version < ? ORDER BY msg_uid", (version,)).fetchall()


def _drop_sightings(conn: sqlite3.Connection, key: str) -> Set[int]:
    """A rejected message's sightings go; returns the candidates that had one."""
    cands = {int(r[0]) for r in conn.execute(
        "SELECT cand_id FROM sightings WHERE feed = 'scholar_alert' AND detail = ?", (key,))}
    conn.execute("DELETE FROM sightings WHERE feed = 'scholar_alert' AND detail = ?", (key,))
    return cands


# The columns parsing writes, in this order; every other column of a listing is matching's.
_PARSE_COLUMNS = ("msg_uid", "idx", "alert_date", "alert_query", "raw_title", "raw_authors_venue", "raw_snippet",
                  "resolved_url")


def _columns(conn: sqlite3.Connection) -> List[str]:
    return [r[1] for r in conn.execute("PRAGMA table_info(alert_listings)")]


def _write(conn: sqlite3.Connection, row: sqlite3.Row, parsed: ParsedMessage, now: datetime, version: int) -> Set[int]:
    """Writes the message's listings and row; returns the candidates that lost a sighting (rejected only)."""
    key = row["msg_uid"]
    lost: Set[int] = set()
    if parsed.status == REJECTED:
        lost = _drop_sightings(conn, key)
    # A re-parse keeps everything matching wrote for a listing with the same title and URL (the candidate, method,
    # score, DOI, record, note, where it was resolved from, confidence), so matching is not paid again and nothing
    # it found is lost. Every column the parser does not write counts as matching's, so a new one is kept too.
    match_cols = [c for c in _columns(conn) if c not in _PARSE_COLUMNS]
    kept = {(r["raw_title"], r["resolved_url"]): tuple(r[c] for c in match_cols)
            for r in conn.execute("SELECT * FROM alert_listings WHERE msg_uid = ?", (key,))}
    conn.execute("DELETE FROM alert_listings WHERE msg_uid = ?", (key,))
    date = parsed.date or row["alert_date"]
    cols = list(_PARSE_COLUMNS) + match_cols
    insert = f"INSERT INTO alert_listings ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
    for idx, x in enumerate(parsed.listings):
        matched = kept.get((x.title, x.url), (None,) * len(match_cols))
        conn.execute(insert, (key, idx, date, parsed.alert_query, x.title, x.authors_venue, x.snippet, x.url)
                     + tuple(matched))
    conn.execute("UPDATE alert_messages SET alert_date = ?, subject = ?, kind = ?, alert_query = ?, parsed_at = ?, "
                 "parser_version = ?, listings = ?, status = ?, reject_reason = ?, authserv_id = ?, "
                 "dkim_domains = ? WHERE msg_uid = ?",
                 (date, parsed.subject, parsed.kind, parsed.alert_query, now.isoformat(), version,
                  len(parsed.listings), parsed.status, parsed.reject_reason, parsed.authserv_id,
                  ",".join(parsed.dkim_domains) or None, key))
    return lost


def parse_cached(conn: sqlite3.Connection, data_dir: Path, now: datetime, reparse: bool = False,
                 version: int = ALERT_PARSER_VERSION, only: Optional[Sequence[str]] = None) -> ParseReport:
    """Parses every cached message not parsed yet or parsed under an older version (all with `reparse`; just
    `only` when given)."""
    report = ParseReport()
    lost: Set[int] = set()
    for row in _due(conn, reparse, version, only):
        try:
            raw = (data_dir / row["path"]).read_bytes()
        except OSError:
            report.missing += 1
            if "raw_removed_at" in row.keys() and row["raw_removed_at"]:
                day = (row["alert_date"] or "")[:10]
                report.removed += 1
                report.removed_from = min(report.removed_from or day, day)
                report.removed_to = max(report.removed_to, day)
            continue
        # The host the message was read from comes from its row (set at fetch from config), never the message;
        # rows cached before the column existed were all read from Gmail.
        parsed = parse_message(raw, row["host"] or GMAIL_HOST)
        lost |= _write(conn, row, parsed, now, version)
        if parsed.status == PARSED:
            report.parsed += 1
            report.listings += len(parsed.listings)
        elif parsed.status == UNPARSED:
            report.unparsed += 1
            report.unparsed_ids.append(row["msg_uid"])
        elif parsed.status == REJECTED:
            report.rejected += 1
            report.rejected_by[parsed.reject_reason or "?"] += 1
        else:
            report.not_alert += 1
    report.retired = sum(1 for c in lost if conn.execute(
        "SELECT 1 FROM sightings WHERE cand_id = ? LIMIT 1", (c,)).fetchone() is None)
    conn.commit()
    return report
