"""`zotwise discovery alerts fetch|parse|match|status|fixture|...`: Google Scholar Alerts by read-only IMAP.

- `fetch [--account weekly|backlog|all] [--since D] [--until D]`: read-only IMAP into the raw cache (network).
- `fetch --again --since D --until D [--account weekly|backlog|all]`: fetches back, read-only, the messages of
  those dates whose cached file the tidy deleted, from the account that holds each, and parses them (network).
- `parse [--reparse]`: the parser over the cache (local).
- `match [--limit N]`: listings to DOIs through OpenAlex and Crossref (network).
- `match-sample [--n 100] [--exclude FILE ...] [--out NAME] [--seed S]`: a stratified sample of stored Crossref
  title matches to label, scored under the title rule, written to `<data_dir>/discovery/NAME`
  (default `match_sample.tsv`; local, the store read-only; alerts/sample.py).
- `rematch ...` and `review-sheet [--sample N]`: the rematch and its review (rematch_command.py).
- `confidence --fill|--dry-run`: the match confidence flag on listings matched before it (confidence_fill.py).
- `sample-score FILE ...`: labelled sample files scored, re-scored under the title rule from the store when
  there is one (read-only; alerts/score.py).
- `status`: per account tag, what the cache and the store hold. No address is printed.
- `mailboxes [--account weekly|backlog|all]`: each account's mailbox names and flags (read-only LIST), so the
  folder an iCloud rule files alerts into can be set in `[scholar_imap_mailboxes]` (network).
- `fixture --msg-uid U`: a scrubbed copy of one cached message in `<data_dir>/discovery/alert_fixtures/`, for the
  local real-fixture test; refuses a destination inside the repo that git does not ignore. `fixture --refresh`
  rewrites every file there from its cached message under the current scrub rules.

Every action takes `-n`/`--dry-run`: it reads the store read-only and says what a real run would do, sending
nothing and writing nothing but its run log (dry.py).

Accounts are always shown by tag (config.account_tag), never by address.
"""

import argparse
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, TextIO, Tuple

from ...lock import DISCOVERY, run_locked
from ...config import Config, account_tag
from ...console import alert, is_verbose, say
from ...net.services import crossref_client, openalex_client
from ..store import open_store, open_store_readonly, store_path
from ..backlog.harvest import month_table
from .imap import (AgainResult, AlertAccessError, Source, close_session, fetch, fetch_again, fetch_summary,
                   mailbox_names, open_session)
from .confidence_fill import confidence_command, tiers_line
from .dry import dry_run
from ..cuts import alerts_feed_on
from .match import IGNORED, MATCHED_KINDS, UNMATCHED, TitleRule
from .matching import KINDS, match_listings, more_clients
from .rematch import (REDO_STEPS)
from .rematch_command import kinds_text, rematch, rematch_status, review_sheet
from .parse import parse_cached
from .sample import EXCLUDE_SEED, SAMPLE_FILE, SAMPLE_SEED, Excluded, SampleError, write_sample
from .score import LabelError, score_files
from .scrub import FixtureError, refresh_fixtures, write_fixture
from .verify import GMAIL_HOST, REASONS

ACTIONS = ("fetch", "parse", "match", "match-sample", "rematch", "review-sheet", "sample-score", "status", "fixture",
           "mailboxes", "confidence")
REFRESH_FIXTURES = "fixtures"    # `alerts fixture --refresh`: the shared --refresh option with no value
ACCOUNTS = ("weekly", "backlog", "all")
FETCH_DAYS = 14          # `alerts fetch` without --since: the last two weeks


def accounts_for(cfg: Config, which: str) -> List[Tuple[str, str]]:
    """(role, address) for the accounts `--account` names, the weekly one first."""
    out: List[Tuple[str, str]] = []
    if which in ("weekly", "all") and cfg.scholar_imap_user:
        out.append(("weekly", cfg.scholar_imap_user))
    if which in ("backlog", "all"):
        out += [("backlog", u) for u in cfg.scholar_imap_backlog_users]
    return out


AGAIN = "discovery alerts fetch --again"


def _again_range(args: argparse.Namespace, out: Optional[TextIO]) -> Optional[Tuple[date, date]]:
    """--since and --until, both required with --again, so a fetch back is always a range asked for."""
    if args.since is None or args.until is None or args.since > args.until:
        alert(f"{AGAIN}: give the range, --since YYYY-MM-DD --until YYYY-MM-DD (since not after until)", out)
        return None
    return args.since, args.until


def removed_rows(conn: sqlite3.Connection, since: date, until: date) -> List[sqlite3.Row]:
    """The messages dated in the range whose cached file the tidy deleted, oldest first."""
    return conn.execute("SELECT * FROM alert_messages WHERE raw_removed_at IS NOT NULL AND substr(alert_date, 1, 10) "
                        "BETWEEN ? AND ? ORDER BY alert_date, msg_uid", (since.isoformat(), until.isoformat())).fetchall()


def _again_line(r: AgainResult, role: str) -> str:
    return (f"account {r.account} ({role}): {r.wanted} to fetch again, {r.fetched} fetched"
            + (f", {r.not_found} not found in the mailbox" if r.not_found else ""))


def _others_line(rows: List[sqlite3.Row], tags: List[str]) -> Optional[str]:
    """Messages in the range held by accounts this fetch does not read, counted by tag."""
    others = Counter(r["account"] for r in rows if r["account"] not in tags)
    if not others:
        return None
    return ("not fetched, other accounts (--account all reads every configured one): "
            + ", ".join(f"{tag} {n}" for tag, n in sorted(others.items())))


def _fetch_again(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    """`alerts fetch --again`: the tidied messages of the range, fetched back from the accounts --account names
    (each message from the account and mailbox it was cached from) and parsed again."""
    span = _again_range(args, out)
    if span is None:
        return 2
    accounts = accounts_for(cfg, args.account)
    if not accounts:
        alert(f"{AGAIN}: no {args.account} account set (scholar_imap_user, scholar_imap_backlog_users in "
              "config.toml)", out)
        return 1
    say(f"{AGAIN}: {span[0].isoformat()} to {span[1].isoformat()}, {len(accounts)} account(s); read-only "
        "(EXAMINE, BODY.PEEK)", out)
    conn = open_store(store_path(cfg.data_dir))
    code = 0
    try:
        rows = removed_rows(conn, *span)
        fetched: List[str] = []
        for role, user in accounts:
            mine = [r for r in rows if r["account"] == account_tag(user)]
            try:
                result = fetch_again(conn, cfg.data_dir, user, mine, host=cfg.imap_host(user))
            except AlertAccessError as exc:
                alert(f"account {account_tag(user)} ({role}): {exc}", out)
                code = 1
                continue
            say(_again_line(result, role), out)
            fetched += result.msg_uids
        others = _others_line(rows, [account_tag(u) for _, u in accounts])
        if others:
            say(others, out)
        report = parse_cached(conn, cfg.data_dir, datetime.now(timezone.utc), only=fetched)
    finally:
        conn.close()
    say(f"parsed again: parsed {report.parsed} ({report.listings} listings), unparsed {report.unparsed}, not an alert "
        f"{report.not_alert}, rejected {report.rejected}", out)
    return code


def _again_dry(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    """`alerts fetch --again -n`: what a real one would fetch, from the store opened read-only; sends nothing."""
    span = _again_range(args, out)
    if span is None:
        return 2
    accounts = accounts_for(cfg, args.account)
    conn = open_store_readonly(store_path(cfg.data_dir))
    rows = removed_rows(conn, *span) if conn is not None else []
    if conn is not None:
        conn.close()
    say(f"{AGAIN} (dry run): {span[0].isoformat()} to {span[1].isoformat()}; a real run fetches these back by "
        "read-only IMAP and parses them", out)
    for role, user in accounts:
        n = sum(1 for r in rows if r["account"] == account_tag(user))
        say(f"  account {account_tag(user)} ({role}): {n} to fetch again", out)
    others = _others_line(rows, [account_tag(u) for _, u in accounts])
    if others:
        say("  " + others, out)
    say("dry run: nothing sent, nothing written", out)
    return 0


def _fetch(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    if getattr(args, "again", False):
        return _fetch_again(cfg, args, out)
    accounts = accounts_for(cfg, args.account)
    if not accounts:
        alert(f"discovery alerts fetch: no {args.account} account set (scholar_imap_user, "
              "scholar_imap_backlog_users in config.toml)", out)
        return 1
    today = datetime.now(timezone.utc).date()
    since: date = args.since or today - timedelta(days=FETCH_DAYS)
    until: date = args.until or today
    say(f"discovery alerts fetch: {since.isoformat()} to {until.isoformat()}, {len(accounts)} account(s); "
        "read-only (EXAMINE, BODY.PEEK)", out)
    conn = open_store(store_path(cfg.data_dir))
    code = 0
    try:
        for role, user in accounts:
            try:
                result = fetch(conn, cfg.data_dir, user, since, until, datetime.now(timezone.utc),
                               host=cfg.imap_host(user), mailboxes=cfg.imap_mailboxes(user))
            except AlertAccessError as exc:
                alert(f"account {account_tag(user)} ({role}): {exc}", out)
                code = 1
                continue
            say(f"{fetch_summary(result)} ({role})", out)
            for warning in result.warnings:
                alert(f"account {result.account}: {warning}", out)
    finally:
        conn.close()
    return code


def _mailboxes(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    """Read-only LIST per account: mailbox names and flags, the account by tag."""
    accounts = accounts_for(cfg, args.account)
    if not accounts:
        alert(f"discovery alerts mailboxes: no {args.account} account set", out)
        return 1
    code = 0
    for role, user in accounts:
        source = Source(user, cfg.imap_host(user), cfg.imap_mailboxes(user))
        try:
            session = open_session(source)
            try:
                names = mailbox_names(session)
            finally:
                close_session(session)
        except AlertAccessError as exc:
            alert(f"account {source.tag} ({role}): {exc}", out)
            code = 1
            continue
        chosen = ", ".join(source.mailboxes) or "not set"
        say(f"account {source.tag} ({role}, {source.host}): {len(names)} mailboxes; [scholar_imap_mailboxes] "
            f"{chosen}", out)
        for name, flags in names:
            say(f"  {name}" + (f"  ({' '.join(flags)})" if flags else ""), out)
    return code


def _parse(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    conn = open_store(store_path(cfg.data_dir))
    try:
        report = parse_cached(conn, cfg.data_dir, datetime.now(timezone.utc), reparse=args.reparse)
    finally:
        conn.close()
    say(f"discovery alerts parse{' (reparse)' if args.reparse else ''}: parsed {report.parsed} "
        f"({report.listings} listings), unparsed {report.unparsed}, not an alert {report.not_alert}, "
        f"rejected {report.rejected}, cache file missing {report.missing}", out)
    if report.removed:
        # The tidy deleted these files after their parse; the originals are still in the mailboxes.
        say(f"  {report.removed} of the missing were removed by the tidy: `zotwise discovery alerts fetch --again "
            f"--since {report.removed_from} --until {report.removed_to}` fetches them back to parse", out)
    if report.rejected:
        say("  rejected by reason: " + ", ".join(f"{r} {report.rejected_by[r]}" for r in REASONS
                                                 if report.rejected_by.get(r)), out)
    if report.retired:
        say(f"  candidates retired (their only sightings came from rejected messages): {report.retired}", out)
    if report.unparsed_ids:
        say("  unparsed: " + (", ".join(report.unparsed_ids) if is_verbose() else
                              f"{len(report.unparsed_ids)} (their msg_uids with --verbose)"), out)
    return 0


def _match(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    conn = open_store(store_path(cfg.data_dir))
    try:
        report = match_listings(conn, crossref_client(cfg.crossref_mailto), openalex_client(cfg.openalex_api_key),
                                args.limit, rule=TitleRule.from_config(cfg), more=more_clients(cfg.alert_page_hosts, cfg.arxiv_mailto))
    finally:
        conn.close()
    say(f"discovery alerts match: {kinds_text(report)}, title copied {report.copied}; requests {report.requests}; "
        f"still to match {report.left}", out)
    if report.stopped:
        alert(f"Stopped: {report.stopped}; the rest is matched next time", out)
        return 1
    return 0


def _match_sample(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    if args.n < 1:
        alert("discovery alerts match-sample: --n must be at least 1", out)
        return 2
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert("discovery alerts match-sample: no discovery store yet", out)
        return 1
    files = [Path(f) for f in (getattr(args, "exclude", None) or [])]
    missing = [str(f) for f in files if not f.is_file()]
    if missing:
        conn.close()
        alert(f"discovery alerts match-sample: --exclude file not found: {', '.join(missing)}", out)
        return 2
    seed = args.seed if getattr(args, "seed", None) is not None else EXCLUDE_SEED if files else SAMPLE_SEED
    name = getattr(args, "out", None) or SAMPLE_FILE
    if Path(name).name != name:
        conn.close()
        alert("discovery alerts match-sample: --out is a file name in <data_dir>/discovery/, not a path", out)
        return 2
    try:
        path, counts = write_sample(conn, TitleRule.from_config(cfg), args.n, cfg.data_dir,
                                    Excluded.from_files(files), seed, name)
    except SampleError as exc:
        alert(f"discovery alerts match-sample: {exc}", out)
        return 1
    finally:
        conn.close()
    say(f"discovery alerts match-sample: {sum(counts.values())} stored Crossref matches (flip {counts['flip']}, "
        f"boundary {counts['boundary']}, above {counts['above']}; seed {seed}"
        + (f", {len(files)} file(s) excluded" if files else "") + f"), written to {path}", out)
    return 0


def _sample_score(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    """Read-only: labelled sample files, re-scored under the title rule from the discovery store (opened
    read-only) when there is one."""
    paths = [Path(f) for f in (getattr(args, "files", None) or [])]
    if not paths:
        alert("discovery alerts sample-score: name one or more labelled sample files", out)
        return 2
    missing = [str(p) for p in paths if not p.is_file()]
    if missing:
        alert(f"discovery alerts sample-score: file not found: {', '.join(missing)}", out)
        return 2
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        say("discovery alerts sample-score: no discovery store yet, so the files' own decisions only", out)
    try:
        lines = score_files(paths, TitleRule.from_config(cfg) if conn is not None else None, conn)
    except LabelError as exc:
        alert(f"discovery alerts sample-score: {exc}", out)
        return 2
    finally:
        if conn is not None:
            conn.close()
    for line in lines:
        say(line, out)
    return 0


def _roles(cfg: Config) -> Dict[str, str]:
    roles = {account_tag(u): "backlog" for u in cfg.scholar_imap_backlog_users}
    if cfg.scholar_imap_user:
        roles[account_tag(cfg.scholar_imap_user)] = "weekly"
    return roles


def status_lines(cfg: Config, conn: Optional[sqlite3.Connection]) -> List[str]:
    """`alerts status`: per account tag, messages by year, parse states, listings by match kind, last fetch."""
    lines = [f"Scholar Alerts: weekly account {'set' if cfg.scholar_imap_user else 'not set'}, "
             f"backlog accounts {len(cfg.scholar_imap_backlog_users)}"]
    if conn is None:
        return lines + ["  no store yet"]
    roles = _roles(cfg)
    tags = [r[0] for r in conn.execute("SELECT DISTINCT account FROM alert_messages ORDER BY account")]
    for tag in sorted(set(tags) | set(roles), key=lambda t: (roles.get(t) != "weekly", t)):
        rows = conn.execute("SELECT * FROM alert_messages WHERE account = ?", (tag,)).fetchall()
        years = Counter((r["alert_date"] or "?")[:4] for r in rows)
        states = Counter(r["status"] or "not parsed yet" for r in rows)
        mailboxes = sorted({r["mailbox"] for r in rows if r["mailbox"]})
        last = max((r["fetched_at"] or "" for r in rows), default="") or "never"
        lines.append(f"  account {tag} ({roles.get(tag, 'not in config')}): {len(rows)} messages cached"
                     + (" (" + ", ".join(f"{y} {n}" for y, n in sorted(years.items())) + ")" if years else ""))
        lines.append("    " + ", ".join(f"{k} {states.get(k, 0)}" for k in ("parsed", "unparsed", "not_alert",
                                                                              "rejected", "not parsed yet")))
        lines += _rejected_lines(rows)
        kinds = Counter(r[0] or "not matched yet" for r in conn.execute(
            "SELECT l.match FROM alert_listings l JOIN alert_messages m USING (msg_uid) WHERE m.account = ?", (tag,)))
        lines.append(f"    listings {sum(kinds.values())}: " + ", ".join(
            f"{k} {kinds.get(k, 0)}" for k in (*KINDS, "not matched yet")))
        lines.append("    " + tiers_line(conn, tag))
        lines.append(f"    last fetch {last[:19]}; mailbox {', '.join(mailboxes) or '-'}")
        unparsed = [r["msg_uid"] for r in rows if r["status"] == "unparsed"]
        if unparsed and is_verbose():
            lines.append("    unparsed: " + ", ".join(sorted(unparsed)))
    return lines + _verdict_lines(conn) + month_table(conn, is_verbose())


# A year is flagged when at least this share of its messages is rejected for a missing verdict header: the sign
# the receiving server did not add one then. It is left for review by hand; nothing is allowed here.
NO_AUTH_SHARE = 0.5


def _rejected_lines(rows: List[sqlite3.Row]) -> List[str]:
    """One account's rejected counts by year and reason, the no-verdict-header warning, and (verbose) msg_uids."""
    rejected = [r for r in rows if r["status"] == "rejected"]
    if not rejected:
        return []
    lines = []
    by_year: Dict[str, Counter] = {}
    for r in rejected:
        by_year.setdefault((r["alert_date"] or "?")[:4], Counter())[r["reject_reason"] or "?"] += 1
    totals = Counter((r["alert_date"] or "?")[:4] for r in rows)
    for year in sorted(by_year):
        reasons = by_year[year]
        lines.append(f"    rejected {year}: " + ", ".join(f"{k} {n}" for k, n in sorted(reasons.items())))
        if reasons.get("no_auth_results", 0) > NO_AUTH_SHARE * totals[year]:
            alert_text = (f"    WARNING {year}: most messages have no Authentication-Results header "
                          f"({reasons['no_auth_results']} of {totals[year]}); left for review by hand, nothing allowed")
            lines.append(alert_text)
    if is_verbose():
        lines.append("    rejected: " + ", ".join(sorted(r["msg_uid"] for r in rejected)))
    return lines


def _verdict_lines(conn: sqlite3.Connection) -> List[str]:
    """Per IMAP host: the authserv-ids seen on rejected messages, with counts, and the dkim=pass domains seen.
    Neither is personal; no other header content is shown."""
    lines: List[str] = []
    rows = conn.execute("SELECT COALESCE(host, ?) AS host, status, authserv_id, dkim_domains FROM alert_messages "
                        "WHERE status IS NOT NULL", (GMAIL_HOST,)).fetchall()
    for host in sorted({r["host"] for r in rows}):
        mine = [r for r in rows if r["host"] == host]
        ids = Counter(r["authserv_id"] or "(none)" for r in mine if r["status"] == "rejected")
        domains = Counter(d for r in mine for d in (r["dkim_domains"] or "").split(",") if d)
        if ids:
            lines.append(f"  {host}: authserv-ids on rejected messages: "
                         + ", ".join(f"{k} {n}" for k, n in ids.most_common()))
        if domains:
            lines.append(f"  {host}: dkim=pass domains seen: " + ", ".join(f"{k} {n}" for k, n in domains.most_common()))
    return lines


def status_line(cfg: Config, conn: Optional[sqlite3.Connection]) -> str:
    """The one Scholar Alerts line of `discovery status`. "on" means the weekly run reads alerts: the account is
    set and the feed is configured. The listings are counted every way they can end, so they add up."""
    if not cfg.scholar_imap_user:
        head = "Scholar Alerts: off (scholar_imap_user not set)"
    elif not alerts_feed_on(cfg):
        head = "Scholar Alerts: off (scholar_alert is not in discovery_feeds)"
    else:
        head = "Scholar Alerts: on"
    if conn is None:
        return head
    try:
        m = conn.execute("SELECT COUNT(*), SUM(status = 'unparsed') FROM alert_messages").fetchone()
        n = conn.execute("SELECT COUNT(*), SUM(match IS NULL), SUM(match IN (?, ?, ?, ?)), SUM(match = ?), "
                         "SUM(match = ?) FROM alert_listings", (*MATCHED_KINDS, UNMATCHED, IGNORED)).fetchone()
    except sqlite3.OperationalError:
        return head     # a store from before alert_messages, opened read-only
    return (f"{head}; {m[0]} messages cached ({int(m[1] or 0)} unparsed), {n[0]} listings (matched {int(n[2] or 0)}, "
            f"unmatched {int(n[3] or 0)}, ignored {int(n[4] or 0)}, not matched yet {int(n[1] or 0)})")


def alerts_command(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    action = args.what
    if action not in ACTIONS:
        alert(f"discovery alerts: the actions are {', '.join(ACTIONS)}", out)
        return 2
    if getattr(args, "dry_run", False) and action == "fetch" and getattr(args, "again", False):
        return _again_dry(cfg, args, out)
    if getattr(args, "dry_run", False) and action != "confidence":
        # A dry run reads and reports; the actions that only read anyway run as they are.
        got = dry_run(cfg, args, out)
        if got is not None:
            return got
    # The actions that write the store take the discovery lock.
    writer = {"fetch": _fetch, "parse": _parse, "match": _match}.get(action)
    if action == "rematch" and not getattr(args, "rematch_status", False):
        writer = rematch
    if writer is not None:
        chosen = writer
        return run_locked(cfg.data_dir, (DISCOVERY,), f"discovery alerts {action}", lambda: chosen(cfg, args, out),
                          lambda m: alert(m, out))
    if action == "mailboxes":
        return _mailboxes(cfg, args, out)
    if action == "confidence":
        return confidence_command(cfg, args, out)
    if action == "match-sample":
        return _match_sample(cfg, args, out)
    if action == "rematch":
        return rematch_status(cfg, out)
    if action == "review-sheet":
        return review_sheet(cfg, args, out)
    if action == "sample-score":
        return _sample_score(cfg, args, out)
    if action == "status":
        conn = open_store_readonly(store_path(cfg.data_dir))
        try:
            for line in status_lines(cfg, conn):
                say(line, out)
        finally:
            if conn is not None:
                conn.close()
        return 0
    if getattr(args, "refresh", None) == REFRESH_FIXTURES:
        done, failed = refresh_fixtures(cfg)
        say(f"discovery alerts fixture --refresh: rewrote {len(done)}, failed {len(failed)}", out)
        for line in failed:
            alert(f"  {line}", out)
        return 1 if failed else 0
    if not args.msg_uid:
        alert("discovery alerts fixture: --msg-uid U (or --refresh) is required", out)
        return 2
    try:
        path = write_fixture(cfg, args.msg_uid)
    except FixtureError as exc:
        alert(str(exc), out)
        return 1
    say(f"discovery alerts fixture: wrote {path.name} to {path.parent}", out)
    return 0


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--account", choices=ACCOUNTS, default="weekly", help="alerts fetch: which accounts [weekly]")
    parser.add_argument("--until", type=date.fromisoformat, help="alerts fetch: last day (YYYY-MM-DD) [today]")
    parser.add_argument("--again", action="store_true",
                        help="alerts fetch: fetch back the messages of --since to --until (both required) whose "
                             "cached file the tidy deleted, and parse them")
    parser.add_argument("--reparse", action="store_true", help="alerts parse: parse every cached message again")
    parser.add_argument("--msg-uid", help="alerts fixture: the cached message to copy, scrubbed")
    parser.add_argument("--n", type=int, default=100, help="alerts match-sample: rows to draw [100]")
    parser.add_argument("--apply", action="store_true", help="alerts rematch: apply the rematch cache to the listings")
    parser.add_argument("--fill", action="store_true",
                        help="alerts confidence: store the flag on the listings matched before it; no match changes")
    parser.add_argument("--partial", action="store_true",
                        help="alerts rematch --apply: apply what is resolved while some listings are not")
    parser.add_argument("--redo", choices=REDO_STEPS,
                        help="alerts rematch: remove the cached listings this step took part in, so the next pass "
                             "asks them again (arxiv: after arXiv refused its API; errors: the listings an "
                             "unexpected error left unmatched, once it is fixed), then stop")
    parser.add_argument("--override", metavar="FILE",
                        help="alerts rematch: set the cached result of the listings a reviewer judged (a CSV with "
                             "link, raw alert title, action, reason; action keep, unmatched, doi:<DOI> or "
                             "title:<title>), then write the report and review sheet again")
    parser.add_argument("--status", dest="rematch_status", action="store_true",
                        help="alerts rematch: how far the pass is, read-only")
    parser.add_argument("--exclude", nargs="+", metavar="FILE",
                        help="alerts match-sample: earlier sample files whose rows are never drawn")
    parser.add_argument("--out", metavar="NAME", help=f"alerts match-sample: file name in discovery/ [{SAMPLE_FILE}]")
    parser.add_argument("--seed", type=int, help=f"alerts match-sample: [{SAMPLE_SEED}; {EXCLUDE_SEED} with --exclude]")
    parser.add_argument("files", nargs="*", metavar="FILE", help="alerts sample-score: labelled sample files")


__all__ = ["ACTIONS", "REFRESH_FIXTURES", "add_arguments", "alerts_command", "status_line", "status_lines"]
