"""`discovery alerts ... -n`: what each action would do, read from the store opened read-only, with nothing sent
and nothing written but the run log.

No lock is taken (it only reads, and SQLite lets a reader in while a writer works), no store or table is created,
no IMAP session is opened and no request goes to OpenAlex, Crossref or the other resolvers. The actions that
already only read (`status`, `sample-score`, `rematch --status`, `confidence --dry-run`) run as they are. Accounts
are named by tag, never by address.
"""

import argparse
import csv
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, TextIO

from ...config import Config, account_tag
from ...console import alert, result, say
from ..store import open_store_readonly, store_path
from .match import TitleRule
from .parse import ALERT_PARSER_VERSION, _due as parse_due
from .rematch import _PENDING, _ROWS, OVERRIDE_COLUMNS, _changed_rows, counts as resolve_counts
from .review import REPORT_FILE, SHEET_FILE, sheet_rows
from .sample import EXCLUDE_SEED, SAMPLE_FILE, SAMPLE_SEED, Excluded, draw_sample, has_labels
from .scrub import FIXTURE_DIR

NOTHING = "dry run: nothing sent, nothing written"
FETCH_DAYS = 14          # as `alerts fetch` without --since


def _end(text: str, out: Optional[TextIO]) -> None:
    say(text, out)
    result(text, out)


def _accounts(cfg: Config, which: str) -> List[tuple]:
    from .command import accounts_for      # imported late: command imports this module
    return accounts_for(cfg, which)


def _fetch(cfg: Config, conn: sqlite3.Connection, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    accounts = _accounts(cfg, args.account)
    if not accounts:
        alert(f"discovery alerts fetch: no {args.account} account set (scholar_imap_user, "
              "scholar_imap_backlog_users in config.toml)", out)
        return 1
    today = datetime.now(timezone.utc).date()
    since: date = args.since or today - timedelta(days=FETCH_DAYS)
    until: date = args.until or today
    say(f"discovery alerts fetch (dry run): {since.isoformat()} to {until.isoformat()}, {len(accounts)} account(s); "
        "a real run reads each by read-only IMAP (EXAMINE, BODY.PEEK) into the cache", out)
    for role, user in accounts:
        tag = account_tag(user)
        n, last = conn.execute("SELECT COUNT(*), MAX(fetched_at) FROM alert_messages WHERE account = ?",
                               (tag,)).fetchone()
        mailboxes = ", ".join(cfg.imap_mailboxes(user)) or "the host's default"
        say(f"  account {tag} ({role}, {cfg.imap_host(user)}): mailboxes {mailboxes}; {int(n or 0)} messages cached, "
            f"last fetch {(last or 'never')[:19]}", out)
    _end(NOTHING, out)
    return 0


def _parse(conn: sqlite3.Connection, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    due = parse_due(conn, bool(args.reparse), ALERT_PARSER_VERSION)
    total = int(conn.execute("SELECT COUNT(*) FROM alert_messages").fetchone()[0])
    say(f"discovery alerts parse{' (reparse)' if args.reparse else ''} (dry run): would parse {len(due)} of {total} "
        "cached messages", out)
    _end("dry run: nothing written", out)
    return 0


def _match(conn: sqlite3.Connection, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    left = int(conn.execute("SELECT COUNT(*) FROM alert_listings WHERE match IS NULL").fetchone()[0])
    n = left if args.limit is None else min(left, args.limit)
    say(f"discovery alerts match (dry run): would match {n} listings, newest first, of {left} not matched yet, "
        "through OpenAlex and Crossref (and DataCite, Europe PMC, arXiv, bioRxiv and article pages)", out)
    _end(NOTHING, out)
    return 0


def _match_sample(cfg: Config, conn: sqlite3.Connection, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    if args.n < 1:
        alert("discovery alerts match-sample: --n must be at least 1", out)
        return 2
    files = [Path(f) for f in (getattr(args, "exclude", None) or [])]
    missing = [str(f) for f in files if not f.is_file()]
    if missing:
        alert(f"discovery alerts match-sample: --exclude file not found: {', '.join(missing)}", out)
        return 2
    name = getattr(args, "out", None) or SAMPLE_FILE
    if Path(name).name != name:
        alert("discovery alerts match-sample: --out is a file name in <data_dir>/discovery/, not a path", out)
        return 2
    path = cfg.data_dir / "discovery" / name
    if has_labels(path):
        alert(f"discovery alerts match-sample: {path} has labels filled in; a real run would not overwrite it "
              "(pass another --out)", out)
        return 1
    seed = args.seed if getattr(args, "seed", None) is not None else EXCLUDE_SEED if files else SAMPLE_SEED
    rows = draw_sample(conn, TitleRule.from_config(cfg), args.n, Excluded.from_files(files), seed)
    say(f"discovery alerts match-sample (dry run): would write {len(rows)} stored Crossref matches to {path}", out)
    _end("dry run: nothing written", out)
    return 0


def _items_readable(cfg: Config) -> bool:
    from .rematch_command import _inventory
    return _inventory(cfg) is not None


def _rematch(cfg: Config, conn: sqlite3.Connection, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    name = "discovery alerts rematch"
    done, total = resolve_counts(conn)
    if getattr(args, "apply", False):
        if not _items_readable(cfg):
            alert(f"{name} --apply: the Zotero snapshot is unreadable; run `zotwise zotero inventory` first", out)
            return 1
        if done < total and not getattr(args, "partial", False):
            alert(f"{name} --apply (dry run): would apply nothing: {total - done:,} listings are not resolved yet; "
                  "run the pass to the end, or --partial", out)
            return 2
        say(f"{name} --apply (dry run): would apply the cache to {len(_changed_rows(conn)):,} listings whose cached "
            f"result differs ({done:,} of {total:,} resolved)", out)
        _end("dry run: nothing written", out)
        return 0
    sheet = getattr(args, "override", None)
    if sheet:
        return _override(Path(sheet), out)
    step = getattr(args, "redo", None)
    if step:
        n = int(conn.execute("SELECT COUNT(*) " + _ROWS[step]).fetchone()[0])
        say(f"{name} --redo {step} (dry run): would remove {n:,} cached listings, so the next pass resolves them "
            "again", out)
        _end("dry run: nothing written", out)
        return 0
    pending = len(conn.execute(_PENDING).fetchall())
    n = pending if args.limit is None else min(pending, args.limit)
    say(f"{name} (dry run): would resolve {n:,} listings into the cache ({done:,} of {total:,} resolved); a pass that "
        f"completes writes {REPORT_FILE} and {SHEET_FILE}", out)
    _end(NOTHING, out)
    return 0


def _override(path: Path, out: Optional[TextIO]) -> int:
    name = "discovery alerts rematch --override"
    try:
        with path.open(newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            missing = [c for c in OVERRIDE_COLUMNS if c not in (reader.fieldnames or [])]
            rows = list(reader)
    except OSError as exc:
        alert(f"{name}: cannot read {path}: {exc}", out)
        return 2
    if missing:
        alert(f"{name}: {path} has no column {', '.join(missing)}; it needs {', '.join(OVERRIDE_COLUMNS)}", out)
        return 2
    asks = sum(1 for r in rows if (r.get("action") or "").strip().startswith(("doi:", "title:")))
    say(f"{name} (dry run): would set up to {len(rows):,} listings from {path.name}; {asks} of them name a DOI or "
        f"title a real run looks up, then writes {SHEET_FILE} and {REPORT_FILE} again", out)
    _end(NOTHING, out)
    return 0


def _review_sheet(cfg: Config, conn: sqlite3.Connection, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    raw = str(getattr(args, "sample", "") or "")
    rows = sheet_rows(conn, int(raw) if raw.isdigit() else None)
    say(f"discovery alerts review-sheet (dry run): would write {len(rows):,} titles to "
        f"{cfg.data_dir / 'discovery' / SHEET_FILE}", out)
    _end("dry run: nothing written", out)
    return 0


def _fixture(cfg: Config, conn: sqlite3.Connection, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    from .command import REFRESH_FIXTURES
    folder = cfg.data_dir / "discovery" / FIXTURE_DIR
    if getattr(args, "refresh", None) == REFRESH_FIXTURES:
        n = len(list(folder.glob("*.eml"))) if folder.is_dir() else 0
        say(f"discovery alerts fixture --refresh (dry run): would rewrite {n} fixture{'s' if n != 1 else ''} in "
            f"{folder} from their cached messages", out)
        _end("dry run: nothing written", out)
        return 0
    if not args.msg_uid:
        alert("discovery alerts fixture: --msg-uid U (or --refresh) is required", out)
        return 2
    row = conn.execute("SELECT path FROM alert_messages WHERE msg_uid = ?", (args.msg_uid,)).fetchone()
    if row is None:
        alert(f"no cached message {args.msg_uid}; `discovery alerts status --verbose` lists unparsed ones", out)
        return 1
    if not (cfg.data_dir / row[0]).is_file():
        alert(f"the cache file of {args.msg_uid} is missing", out)
        return 1
    say(f"discovery alerts fixture (dry run): would write a scrubbed copy of {args.msg_uid} to {folder}", out)
    _end("dry run: nothing written", out)
    return 0


def _mailboxes(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    accounts = _accounts(cfg, args.account)
    if not accounts:
        alert(f"discovery alerts mailboxes: no {args.account} account set", out)
        return 1
    for role, user in accounts:
        chosen = ", ".join(cfg.imap_mailboxes(user)) or "not set"
        say(f"account {account_tag(user)} ({role}, {cfg.imap_host(user)}): a real run would list its mailboxes "
            f"(read-only LIST); [scholar_imap_mailboxes] {chosen}", out)
    _end(NOTHING, out)
    return 0


Handler = Callable[[Config, sqlite3.Connection, argparse.Namespace, Optional[TextIO]], int]
_BY_STORE: Dict[str, Handler] = {
    "fetch": _fetch,
    "parse": lambda cfg, conn, args, out: _parse(conn, args, out),
    "match": lambda cfg, conn, args, out: _match(conn, args, out),
    "match-sample": _match_sample,
    "rematch": _rematch,
    "review-sheet": _review_sheet,
    "fixture": _fixture,
}


def dry_run(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> Optional[int]:
    """The dry run of an action that would write or send; None for one that only reads anyway (the caller runs it
    as it is)."""
    action = args.what
    if action == "mailboxes":
        return _mailboxes(cfg, args, out)
    if action == "rematch" and getattr(args, "rematch_status", False):
        return None
    handler = _BY_STORE.get(action)
    if handler is None:
        return None
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert(f"discovery alerts {action}: no discovery store yet; a dry run creates nothing", out)
        return 1
    try:
        return handler(cfg, conn, args, out)
    finally:
        conn.close()


__all__ = ["dry_run"]
