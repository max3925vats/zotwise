"""The raw alert cache: one .eml per message, written once, and its row.

`<data_dir>/discovery/alerts_raw/<account tag>/YYYY-MM/<uidvalidity>-<uid>.eml`, the month of the message's
INTERNALDATE. A file is written atomically (temp file, then rename) and never rewritten, so a parser fix
re-parses from disk without asking Gmail again.

A message from a mailbox other than the account's default (Gmail's All Mail, or a single INBOX) adds a mailbox
tag, the first 6 hex digits of the sha256 of the mailbox name, to its key and file name
(`<account tag>-<mailbox tag>-<uidvalidity>-<uid>`), so UIDs of two mailboxes never collide and existing Gmail
keys and paths do not change.
"""

import hashlib
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional, Set

ALERTS_RAW = "alerts_raw"

# The rematch cache (`alert_resolve`, aliased `r`) and its listing (`alert_listings`, aliased `l`) often hold the
# same match record twice. The tidy clears the cache's copy where the two are equal and the cache names a DOI
# (CLEARABLE_RECORD); every reader then takes the cache's record through RESOLVE_RECORD, which gives the listing's
# copy back for such a row. A record the resolver did not find is NULL with no DOI too (the DOI comes from the
# record), so a NULL record beside a DOI can only be one the tidy cleared.
CLEARABLE_RECORD = "r.record IS NOT NULL AND r.doi IS NOT NULL AND r.record = l.record"
RESOLVE_RECORD = "(CASE WHEN r.record IS NULL AND r.doi IS NOT NULL THEN l.record ELSE r.record END)"


def mailbox_tag(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:6]


def msg_uid(tag: str, uidvalidity: int, uid: int, mtag: Optional[str] = None) -> str:
    """The message's key in alert_messages and alert_listings: "<account tag>-<uidvalidity>-<uid>", with the
    mailbox tag after the account tag for a mailbox other than the account's default."""
    return f"{tag}-{mtag}-{uidvalidity}-{uid}" if mtag else f"{tag}-{uidvalidity}-{uid}"


def alerts_raw_dir(data_dir: Path) -> Path:
    return data_dir / "discovery" / ALERTS_RAW


def cache_path(data_dir: Path, tag: str, uidvalidity: int, uid: int, internaldate: datetime,
               mtag: Optional[str] = None) -> Path:
    name = f"{mtag}-{uidvalidity}-{uid}.eml" if mtag else f"{uidvalidity}-{uid}.eml"
    return alerts_raw_dir(data_dir) / tag / internaldate.strftime("%Y-%m") / name


def write_once(path: Path, raw: bytes) -> bool:
    """Writes `raw` to `path` unless the file exists. Returns True when it wrote."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, path)
    return True


def cached_uids(conn: sqlite3.Connection, tag: str, uidvalidity: int, mailbox: Optional[str] = None) -> Set[int]:
    """UIDs cached for the account's mailbox under this UIDVALIDITY (any mailbox when `mailbox` is None)."""
    if mailbox is None:
        rows = conn.execute("SELECT uid FROM alert_messages WHERE account = ? AND uidvalidity = ?",
                            (tag, uidvalidity))
    else:
        rows = conn.execute("SELECT uid FROM alert_messages WHERE account = ? AND uidvalidity = ? AND mailbox = ?",
                            (tag, uidvalidity, mailbox))
    return {int(r[0]) for r in rows}


def known_message_ids(conn: sqlite3.Connection) -> Set[str]:
    """Every cached Message-ID, from every account and mailbox: a copy of one is not fetched again (a forwarded
    alert in iCloud and its Gmail copy, a UIDVALIDITY change, the same alert in two accounts)."""
    rows = conn.execute("SELECT message_id FROM alert_messages WHERE message_id IS NOT NULL")
    return {str(r[0]) for r in rows}


def record(conn: sqlite3.Connection, *, tag: str, uidvalidity: int, uid: int, mailbox: str,
           message_id: Optional[str], internaldate: datetime, path: Path, data_dir: Path, now: datetime,
           host: Optional[str] = None, mailbox_tag: Optional[str] = None) -> str:
    """Inserts the message's row (status NULL until parsed). `alert_date` starts as INTERNALDATE; the parser
    replaces it with the Date header. `host` is the IMAP host it was read from, from config (the sender check
    trusts that host's receiving server)."""
    key = msg_uid(tag, uidvalidity, uid, mailbox_tag)
    conn.execute("INSERT OR IGNORE INTO alert_messages (msg_uid, account, uidvalidity, uid, mailbox, message_id, "
                 "alert_date, path, fetched_at, host) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (key, tag, uidvalidity, uid, mailbox, message_id, internaldate.isoformat(),
                  str(path.relative_to(data_dir)), now.isoformat(), host))
    conn.commit()
    return key
