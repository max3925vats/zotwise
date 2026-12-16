"""`discovery backfill triage`: the backlog's runner over a window
of publication months, on the backlog triage tests' fakes."""

import contextlib
import io
import json

import pytest

from zotwise.discovery import command
from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.triage import inputs
from zotwise.discovery.triage.store import ensure_tables

from test_discovery_backlog_triage import _seed as alert_seed
from test_discovery_backlog_triage import _writer, env  # noqa: F401  (fixture)
from triage_fakes import NOW, VERSION, FakeClient, FakeTriage

RESULT = "backfill-triage-result: "
ALERT_RESULT = "backlog-triage-result: "


def _seed(cfg, n, months=("2024-03",), start=0):
    """n backfill-only candidates scored under VERSION (score falls with index), sighted by backfill runs of
    `months` (round robin). Returns cand_ids, best first."""
    conn = open_store(store_path(cfg.data_dir))
    conn.execute("INSERT OR REPLACE INTO bars (model_version, kind, bar_title_abstract, bar_title_only, "
                 "n_title_abstract, n_title_only, computed_at) VALUES (?,?,?,?,?,?,?)",
                 (VERSION, "cold", 0.5, 0.4, 10, 10, NOW.isoformat()))
    for m in months:
        conn.execute('INSERT OR IGNORE INTO runs (run_id, kind, start, "end", outcome, counts) VALUES '
                     "(?, 'backfill', 't', 't', 'ok', '{}')", (f"backfill-{m}-journal-20261126T090000Z",))
    ids = []
    for i in range(start, start + n):
        cur = conn.execute("INSERT INTO candidates (title, doi, abstract, abstract_source, title_only, authors, "
                           "in_library, venue, year) VALUES (?,?,?,?,?,?,?,?,?)",
                           (f"Fill {i}", f"10.8/f{i}", f"Abstract {i}.", "crossref", 0, "[]", 0, "J", 2024))
        cid = int(cur.lastrowid)
        month = months[(i - start) % len(months)]
        conn.execute("INSERT INTO sightings (cand_id, feed, detail, first_seen, run_id) VALUES (?,?,?,?,?)",
                     (cid, "journal", "0021-9673", "t", f"backfill-{month}-journal-20261126T090000Z"))
        conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                     "VALUES (?,?,?,?,?,?)", (cid, VERSION, "{}", 0.99 - i * 0.0001, 1, NOW.isoformat()))
        ids.append(cid)
    conn.commit()
    conn.close()
    return ids


def _run(argv, extractor=None, client=None, what="backfill", prefix=RESULT):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main([what, "triage", *argv], out, extractor=extractor or FakeTriage(write=_writer(())),
                                      client_factory=(lambda: client) if client else None)
    text = out.getvalue()      # the command's own lines; errors are on stderr
    line = [x for x in text.splitlines() if x.startswith(prefix)]
    assert len(line) == 1, text
    return code, text + err.getvalue(), json.loads(line[0][len(prefix):])


def _store(cfg):
    return open_store(store_path(cfg.data_dir))


def test_route_is_required_and_months_only(env):  # noqa: F811
    code, text, res = _run([])
    assert code == 2 and "--route subscription or --route batch_api is required" in text
    assert res["exit_reason"] == "error" and res["window_id"] is None
    code, text, _ = _run(["--route", "subscription", "--from", "2024-03-05"])
    assert code == 2 and "months of publication, YYYY-MM" in text


def test_window_membership_by_month(env):  # noqa: F811
    ids = _seed(env, 6, months=("2024-02", "2024-03", "2024-05"))
    fake = FakeTriage(write=_writer(()))
    code, text, res = _run(["--route", "subscription", "--from", "2024-03", "--to", "2024-05"], fake)
    assert code == 0, text
    assert {r["cand_id"] for r in fake.batches[0]} == {ids[1], ids[2], ids[4], ids[5]}
    assert res["window_status"] == "done" and res["triaged"] == 4
    conn = _store(env)
    assert [tuple(r) for r in conn.execute("SELECT date_from, date_to, source FROM backlog_windows")] == [
        ("2024-03-01", "2024-05-31", "backfill")]


def test_alert_and_backfill_windows_with_the_same_dates_are_two_and_never_mix(env):  # noqa: F811
    alerts = alert_seed(env, 2, months=("2024-03-10",))
    fills = _seed(env, 2, months=("2024-03",), start=100)
    fake = FakeTriage(write=_writer(()))
    _, _, res = _run(["--route", "subscription", "--from", "2024-03", "--to", "2024-03"], fake)
    assert {r["cand_id"] for r in fake.batches[0]} == set(fills)
    _, _, res = _run(["--route", "subscription", "--from", "2024-03", "--to", "2024-03"], fake, what="backlog",
                     prefix=ALERT_RESULT)
    assert {r["cand_id"] for r in fake.batches[1]} == set(alerts)
    conn = _store(env)
    rows = [tuple(r) for r in conn.execute("SELECT window_id, date_from, date_to, source FROM backlog_windows "
                                           "ORDER BY window_id")]
    assert rows == [(1, "2024-03-01", "2024-03-31", "backfill"), (2, "2024-03-01", "2024-03-31", "alerts")]


@pytest.mark.parametrize("first", ["backlog", "backfill"])
def test_a_candidate_judged_in_one_source_is_skipped_in_the_other(env, first):  # noqa: F811
    alert_seed(env, 1, months=("2024-03-10",))
    conn = _store(env)
    both = int(conn.execute("SELECT cand_id FROM candidates").fetchone()[0])
    conn.execute("INSERT INTO runs (run_id, kind, start, \"end\", outcome, counts) VALUES "
                 "('backfill-2024-03-topic-20261126T090000Z', 'backfill', 't', 't', 'ok', '{}')")
    conn.execute("INSERT INTO sightings (cand_id, feed, detail, first_seen, run_id) VALUES "
                 "(?, 'topic', 'T1', 't', 'backfill-2024-03-topic-20261126T090000Z')", (both,))
    conn.commit()
    second = "backfill" if first == "backlog" else "backlog"
    prefix = {"backlog": ALERT_RESULT, "backfill": RESULT}
    fake = FakeTriage(write=_writer(()))
    _, _, res = _run(["--route", "subscription", "--from", "2024-03", "--to", "2024-03"], fake, what=first,
                     prefix=prefix[first])
    assert res["triaged"] == 1
    _, _, res = _run(["--route", "subscription", "--from", "2024-03", "--to", "2024-03"], fake, what=second,
                     prefix=prefix[second])
    assert res["triaged"] == 0 and len(fake.batches) == 1


def test_stopping_rule_and_check(env):  # noqa: F811
    ids = _seed(env, 900)
    fake = FakeTriage(write=_writer(set(ids[:20])))
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0, text
    assert "Stopping rule" in text and "backfill triage" in text
    conn = _store(env)
    kinds = [r[0] for r in conn.execute("SELECT kind FROM backlog_batches ORDER BY batch_no")]
    assert kinds == ["ranked", "ranked", "ranked", "check", "check"]
    w = conn.execute("SELECT * FROM backlog_windows").fetchone()
    assert w["status"] == "done" and w["source"] == "backfill" and json.loads(w["recall"]) == [1.0]
    assert res["window_status"] == "done" and res["triaged"] == 900


def test_batch_api_cap_stop_and_continue(env):  # noqa: F811
    _seed(env, 450)
    client = FakeClient()
    _, text, first = _run(["--route", "batch_api", "--usd-cap", "5"], None, client)
    assert first["exit_reason"] == "cap" and 0 < first["triaged"] < 450 and "backfill triage: the $5.00 cap" in text
    code, text, res = _run(["--route", "batch_api", "--usd-cap", "25"], None, client)
    assert code == 0, text
    assert first["triaged"] + res["triaged"] == 450 and res["window_status"] == "done"
    assert "all backfill runs $" in text


def _weekly_due(conn, cid=None):
    """The weekly queue; with `cid`, as it would be were that paper also sighted by a weekly run (rolled back)."""
    if cid is not None:
        conn.execute("INSERT INTO sightings (cand_id, feed, detail, first_seen, run_id) VALUES (?, 'journal', 'x', "
                     "'t', 'weekly-run')", (cid,))
    try:
        return [int(r["cand_id"]) for r in inputs.due_rows(conn, VERSION, inputs.prompt_hash("x"), set())]
    finally:
        conn.rollback()


def test_weekly_due_rows_unaffected_and_the_lock(env):  # noqa: F811
    ids = _seed(env, 3)
    conn = _store(env)
    ensure_tables(conn)                       # as triage leaves them
    # Before any triage a backfill sighting alone makes none due; a weekly sighting would.
    assert _weekly_due(conn) == [] and _weekly_due(conn, ids[0]) == [ids[0]]
    conn.close()
    _run(["--route", "subscription"])
    conn = _store(env)
    assert _weekly_due(conn) == []
    from zotwise.lock import DISCOVERY_LOCK as LOCK_NAME, lock
    with lock(env.data_dir / LOCK_NAME, "someone else", lambda m: None):
        code, _, res = _run(["--route", "subscription"])
    assert code == 5 and res["exit_reason"] == "error"


def test_status_lists_backfill_windows(env):  # noqa: F811
    _seed(env, 3)
    _run(["--route", "subscription", "--from", "2024-03", "--to", "2024-03"])
    out = io.StringIO()
    assert command.discovery_main(["backfill", "status"], out) == 0
    assert "window 1 2024-03-01 to 2024-03-31: done; batches 1, triaged 3" in out.getvalue()
    out = io.StringIO()
    assert command.discovery_main(["backlog", "status"], out) == 0
    assert "window 1" not in out.getvalue()


@pytest.mark.parametrize("what", ["missing", "refused"])
def test_a_missing_or_refused_api_key_exits_2_as_not_signed_in(env, what):  # noqa: F811
    from test_discovery_backlog_triage import _no_key_in_keychain
    from zotwise.discovery.triage.apikey import MISSING, REJECTED
    _seed(env, 3)
    if what == "missing":
        factory = _no_key_in_keychain
    else:
        client = FakeClient(fail=("count_tokens", 401))
        factory = lambda: client       # noqa: E731
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main(["backfill", "triage", "--route", "batch_api"], out,
                                      extractor=FakeTriage(), client_factory=factory)
    text = out.getvalue() + err.getvalue()
    assert code == 2, text
    assert (MISSING if what == "missing" else REJECTED) in text
    res = json.loads([x for x in out.getvalue().splitlines() if x.startswith(RESULT)][0][len(RESULT):])
    assert res["exit_reason"] == "error" and res["triaged"] == 0, res
