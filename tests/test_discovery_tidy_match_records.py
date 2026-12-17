"""The tidy's match-record part: the rematch cache's copy of a record equal to the listing's is cleared, and every
reader of the cache (confidence fill, the review sheet, matching's earlier titles, the rematch and its apply) reads
the listing's copy instead, so each gives what it gave before the clear."""

import zipfile
import contextlib
import io
from argparse import Namespace
from datetime import datetime, timezone

from zotwise.config import Config
from zotwise.discovery.alerts.confidence_fill import confidence_command, fill
from zotwise.discovery.alerts.match import candidate_json
from zotwise.discovery.alerts.matching import earlier_titles
from zotwise.discovery.alerts.rematch import _changed_rows, apply
from zotwise.discovery.alerts.review import write_sheet
from zotwise.discovery.store import Candidate, open_store, store_path
from zotwise.discovery.tidy import tidy

from test_discovery_alerts_confidence import _rec, _stored

NOW = datetime(2026, 12, 17, 6, tzinfo=timezone.utc)


def _cfg(tmp_path) -> Config:
    # Only the match-record part has anything to do: no bar, no alert files, slimming off.
    return Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", discovery_slim_after_days=0)


def _store(cfg):
    conn = open_store(store_path(cfg.data_dir))
    _stored(conn)
    # A third listing whose rematch found another paper, not applied yet: its record differs and stays.
    old = _rec("Depth filtration of harvest", doi="10.1/old")
    new = _rec("Depth filtration of harvest material", doi="10.1/new")
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue, match, doi, "
                 "record, match_note) VALUES ('m1', 2, '2026-11-20', 'Depth filtration of harvest material', "
                 "'J Holloway - Biotechnol Prog, 2026', 'crossref', ?, ?, 'title rank 1')", (old.doi, candidate_json(old)))
    conn.execute("INSERT INTO alert_resolve (msg_uid, idx, match, doi, record, match_note, rank) VALUES ('m1', 2, "
                 "'crossref', ?, ?, 'title rank 1', 1)", (new.doi, candidate_json(new)))
    conn.commit()
    return conn


def _confidence_dry(cfg) -> str:
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()):
        assert confidence_command(cfg, Namespace(fill=False, dry_run=True), out) == 0
    return out.getvalue()


def _readers(cfg, conn, tmp_path):
    """What every reader of the cache gives, as comparable values (the sheet as each zipped part's bytes: the zip's
    own headers carry the time it was written, and the document properties may too)."""
    path, _ = write_sheet(conn, tmp_path / "sheet")
    with zipfile.ZipFile(path) as z:
        sheet = {n: z.read(n) for n in sorted(z.namelist()) if not n.startswith("docProps/")}
    titles = {k: (r.match, candidate_json(r.cand) if r.cand else None, r.note, r.resolved_from, r.score)
              for k, r in earlier_titles(conn, "alert_resolve").items()}
    changed = [tuple(r) for r in _changed_rows(conn)]
    return fill(conn, write=False), _confidence_dry(cfg), sheet, titles, changed


def test_only_equal_copies_are_cleared_and_every_reader_gives_the_same(tmp_path):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    before = _readers(cfg, conn, tmp_path)
    report = tidy(cfg, conn, [], NOW)
    assert report.parts[1].line.startswith("2 rematch cache copies")
    records = [r[0] for r in conn.execute("SELECT record FROM alert_resolve ORDER BY idx")]
    assert records[:2] == [None, None] and records[2] is not None
    after = _readers(cfg, conn, tmp_path)
    assert after[0] == before[0]
    assert after[1] == before[1]                    # confidence fill's output, byte for byte
    assert after[2] == before[2]                    # the review sheet's contents, byte for byte
    assert after[3] == before[3] and after[4] == before[4]


def test_a_fill_after_the_clear_stores_the_same_flags(tmp_path):
    flags = []
    for name, cleared in (("plain", False), ("tidied", True)):
        cfg = _cfg(tmp_path / name)
        conn = _store(cfg)
        if cleared:
            tidy(cfg, conn, [], NOW)
        fill(conn, write=True)
        flags.append([tuple(r) for r in conn.execute("SELECT idx, confidence FROM alert_resolve ORDER BY idx")])
    assert flags[0] == flags[1] and all(tier for _, tier in flags[1])


def test_apply_after_the_clear_keeps_the_listings_records(tmp_path):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    kept = [r[0] for r in conn.execute("SELECT record FROM alert_listings WHERE idx < 2 ORDER BY idx")]
    for idx in range(3):
        cid = conn.execute("INSERT INTO candidates (title, first_seen, last_seen, in_library) VALUES ('x', ?, ?, 0)",
                           (NOW.isoformat(), NOW.isoformat())).lastrowid
        conn.execute("UPDATE alert_listings SET cand_id = ? WHERE idx = ?", (cid, idx))
    conn.commit()
    tidy(cfg, conn, [], NOW)
    report = apply(conn, [], NOW)
    assert report.updated == 1          # only the listing whose rematch found another paper
    assert [r[0] for r in conn.execute("SELECT record FROM alert_listings WHERE idx < 2 ORDER BY idx")] == kept
    assert conn.execute("SELECT doi FROM alert_listings WHERE idx = 2").fetchone()[0] == "10.1/new"


def test_a_cleared_row_is_never_taken_for_one_the_resolver_found_nothing_for(tmp_path):
    # A rematch result with no record has no DOI either, so it keeps reading as nothing found.
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    rec = Candidate(title="A work", doi="10.1/a", authors=({"family": "Holloway"},), year=2026)
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, raw_title, raw_authors_venue, match, doi, record, "
                 "match_note) VALUES ('m1', 0, 'A work', 'J Holloway - X, 2026', 'crossref', '10.1/a', ?, 'title rank 1')",
                 (candidate_json(rec),))
    conn.execute("INSERT INTO alert_resolve (msg_uid, idx, match, doi, record, match_note) VALUES ('m1', 0, 'unmatched', "
                 "NULL, NULL, 'no title match')")
    conn.commit()
    tidy(cfg, conn, [], NOW)
    rows = _changed_rows(conn)
    assert len(rows) == 1 and rows[0]["r_record"] is None and rows[0]["r_match"] == "unmatched"
