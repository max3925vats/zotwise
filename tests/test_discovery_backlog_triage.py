"""`discovery backlog triage` by window, in ranked batches, with the stopping rule and the recall check.
Fake sessions and a fake Batch API only."""

import contextlib
import io
import json
import time
from datetime import timedelta

import pytest

from zotwise.discovery import command
from zotwise.discovery.backlog import triage as bt
from zotwise.discovery.backlog.stop import draw_sample, pooled, recall, rule_fires, wilson_upper
from zotwise.discovery.backlog.windows import WindowError, normalize
from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.triage import inputs
from zotwise.discovery.triage.store import ensure_tables

from triage_fakes import NOW, VERSION, FakeClient, FakeTriage, give_options, make_config, verdict_line, write_hubs

RESULT = "backlog-triage-result: "


# The stopping rule's numbers.

def test_wilson_upper_bounds_match_known_values():
    assert wilson_upper(0, 200) == pytest.approx(0.0188, abs=5e-5)
    assert wilson_upper(0, 400) == pytest.approx(0.0095, abs=5e-5)
    assert wilson_upper(1, 400) > 0.01            # one hit in 400 keeps ranking going
    assert wilson_upper(10, 100) == pytest.approx(0.1744, abs=5e-4)
    assert wilson_upper(0, 0) == 1.0


def test_the_rule_needs_two_empty_batches_of_200_pooled():
    # A single empty batch of 200 can never fire (0.0188 > 0.01); two pooled (0 of 400) do.
    assert not rule_fires([(0, 200)])
    assert rule_fires([(5, 200), (0, 200), (0, 200)])
    assert not rule_fires([(0, 200), (1, 200)])
    assert pooled([(3, 200), (1, 200), (0, 200)])[:2] == (1, 400)


def test_recall_estimate():
    assert recall(90, 3, 300, 3000) == pytest.approx(90 / (90 + 30))
    assert recall(0, 0, 300, 5000) == 1.0
    assert recall(5, 0, 0, 10) is None
    assert draw_sample(range(1000), 7) == draw_sample(range(1000), 7) and len(draw_sample(range(1000), 7)) == 300
    assert draw_sample([3, 1, 2], 7) == [1, 2, 3]


def test_window_dates():
    assert normalize("2026-01", "2026-04") == ("2026-01-01", "2026-04-30")
    assert normalize("2025-07-15", None) == ("2025-07-15", "9999-12-31")
    assert normalize(None, None) == ("0001-01-01", "9999-12-31")
    with pytest.raises(WindowError):
        normalize("2026-05", "2026-04")
    with pytest.raises(WindowError):
        normalize("26-01", None)


# The command, end to end on fakes.

def _seed(cfg, n, months=("2026-03-10",), below_bar=(), in_library=(), title_only_every=0):
    """n backlog-only candidates, scored under VERSION (score falls with index), sighted by a backlog run from
    messages dated by `months` (round robin). Returns cand_ids, best first."""
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    conn.execute("INSERT OR REPLACE INTO bars (model_version, kind, bar_title_abstract, bar_title_only, "
                 "n_title_abstract, n_title_only, computed_at) VALUES (?,?,?,?,?,?,?)",
                 (VERSION, "cold", 0.5, 0.4, 10, 10, NOW.isoformat()))
    conn.execute('INSERT OR IGNORE INTO runs (run_id, kind, start, "end", outcome, counts) VALUES '
                 "('backlog-1', 'backlog', 't', 't', 'ok', '{}')")
    for i, day in enumerate(months):
        conn.execute("INSERT OR IGNORE INTO alert_messages (msg_uid, account, status, alert_date) VALUES (?,?,?,?)",
                     (f"m{i}", "a", "parsed", f"{day}T08:00:00+00:00"))
    ids = []
    for i in range(n):
        cur = conn.execute("INSERT INTO candidates (title, doi, abstract, abstract_source, title_only, authors, "
                           "in_library, venue, year) VALUES (?,?,?,?,?,?,?,?,?)",
                           (f"Paper {i}", f"10.9/b{i}", f"Abstract {i}.", "crossref", 0, "[]",
                            int(i in in_library), "J", 2026))
        cid = int(cur.lastrowid)
        conn.execute("INSERT INTO sightings (cand_id, feed, detail, first_seen, run_id) VALUES (?,?,?,?,?)",
                     (cid, "scholar_alert", f"m{i % len(months)}", "t", "backlog-1"))
        conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                     "VALUES (?,?,?,?,?,?)", (cid, VERSION, "{}", 0.99 - i * 0.0001, int(i not in below_bar),
                                              NOW.isoformat()))
        ids.append(cid)
    conn.commit()
    conn.close()
    return ids


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    write_hubs(cfg)
    give_options(monkeypatch)
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": []}')
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(bt, "SESSION_BATCH", 200)        # one fake session per ranked batch
    monkeypatch.setattr(time, "sleep", lambda s: None)   # the Batch API's polling
    return cfg


def _writer(relevant):
    def write(records):
        return "".join(verdict_line(r, "read" if r["cand_id"] in relevant else "not",
                                    hubs=(), reason="r") + "\n" for r in records)
    return write


def _run(argv, extractor=None, client=None):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main(["backlog", "triage", *argv], out, extractor=extractor or FakeTriage(write=_writer(())),
                                      client_factory=(lambda: client) if client else None)
    text = out.getvalue()      # the command's own lines; errors are on stderr
    line = [x for x in text.splitlines() if x.startswith(RESULT)]
    # The last line of the command's own output; the run console adds only its log path after it.
    lines = [x for x in text.splitlines() if not x.startswith("Log: ")]
    assert len(line) == 1 and lines[-1] == line[0], text
    return code, text + err.getvalue(), json.loads(line[0][len(RESULT):])


def _store(cfg):
    return open_store(store_path(cfg.data_dir))


def test_route_is_required(env):
    code, text, res = _run([])
    assert code == 2 and "--route subscription or --route batch_api is required" in text
    assert res["exit_reason"] == "error" and res["window_id"] is None


def test_queue_order_filters_and_the_bar_ignored(env):
    ids = _seed(env, 6, below_bar=(1, 4), in_library=(2,))
    fake = FakeTriage(write=_writer(()))
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0, text
    seen = [r["cand_id"] for b in fake.batches for r in b]
    assert seen == [ids[0], ids[1], ids[3], ids[4], ids[5]]     # best first, below-bar ones in, library out
    assert res == {"window_id": 1, "route": "subscription", "triaged": 5, "usd_spent": 0.0, "queue_left": 0,
                   "window_status": "done", "exit_reason": "done", "waiting_rerank": 0}


def test_window_membership_from_alone_and_overlaps(env):
    ids = _seed(env, 4, months=("2025-12-20", "2026-02-03"))
    fake = FakeTriage(write=_writer(()))
    _, _, res = _run(["--route", "subscription", "--from", "2026-01", "--to", "2026-01"], fake)
    assert res["triaged"] == 0 and fake.batches == []
    _, _, res = _run(["--route", "subscription", "--from", "2026-02"], fake)
    assert res["triaged"] == 2 and {r["cand_id"] for r in fake.batches[0]} == {ids[1], ids[3]}
    # The whole backlog overlaps it: what the first window triaged is skipped.
    _, _, res = _run(["--route", "subscription"], fake)
    assert res["triaged"] == 2 and {r["cand_id"] for r in fake.batches[1]} == {ids[0], ids[2]}
    conn = _store(env)
    assert [tuple(r) for r in conn.execute("SELECT date_from, date_to FROM backlog_windows ORDER BY window_id")] == [
        ("2026-01-01", "2026-01-31"), ("2026-02-01", "9999-12-31"), ("0001-01-01", "9999-12-31")]


def test_the_same_window_continues_one_batch_at_a_time(env):
    ids = _seed(env, 500)
    fake = FakeTriage(write=_writer(set(ids[:3])))
    _, _, res = _run(["--route", "subscription", "--limit", "200"], fake)
    assert (res["triaged"], res["exit_reason"], res["queue_left"], res["window_id"]) == (200, "limit", 300, 1)
    _, _, res = _run(["--route", "subscription", "--limit", "200"], fake)
    assert (res["triaged"], res["window_id"]) == (200, 1)
    assert [len(b) for b in fake.batches] == [200, 200]
    assert [r["cand_id"] for r in fake.batches[1]] == ids[200:400]
    conn = _store(env)
    rows = conn.execute("SELECT batch_no, kind, size, close, not_, done_at FROM backlog_batches").fetchall()
    assert [(r[1], r[2], r[3], r[4]) for r in rows] == [("ranked", 200, 3, 197), ("ranked", 200, 0, 200)]
    assert all(r["done_at"] for r in rows)


def test_stop_after_two_empty_batches_then_the_check_accepts(env):
    ids = _seed(env, 900)
    fake = FakeTriage(write=_writer(set(ids[:20])))
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0, text
    # Batch 1 has the 20 hits; batches 2 and 3 are empty (one empty batch is not enough); then 300 checked.
    assert [len(b) for b in fake.batches][:3] == [200, 200, 200]
    assert "Stopping rule" in text and text.index("Stopping rule") > text.index("batch 3 (ranked")
    conn = _store(env)
    kinds = [r[0] for r in conn.execute("SELECT kind FROM backlog_batches ORDER BY batch_no")]
    assert kinds == ["ranked", "ranked", "ranked", "check", "check"]
    w = conn.execute("SELECT * FROM backlog_windows").fetchone()
    assert w["status"] == "done" and json.loads(w["recall"]) == [1.0] and w["check_seed"] == 1001
    assert w["stop_score"] == pytest.approx(0.99 - 599 * 0.0001)
    assert res["window_status"] == "done" and res["triaged"] == 900


def test_the_check_rejects_and_ranking_resumes(env):
    ids = _seed(env, 1000)
    relevant = set(ids[:5]) | set(ids[600:1000:4])          # 100 relevant far below the stop point
    fake = FakeTriage(write=_writer(relevant))
    code, text, res = _run(["--route", "subscription", "--limit", "900"], fake)
    conn = _store(env)
    w = conn.execute("SELECT * FROM backlog_windows").fetchone()
    assert json.loads(w["recall"])[0] < 0.9 and "ranked triage resumes" in text
    assert w["status"] == "open" and res["exit_reason"] == "limit"


def test_subscription_usage_limit_stops_without_the_api_and_the_open_batch_is_finished_next(env):
    ids = _seed(env, 200)
    client = FakeClient()
    fake = FakeTriage(modes=["ok", "limit"], write=_writer(()))
    # Two sessions per ranked batch here.
    import zotwise.discovery.backlog.triage as btm
    btm.SESSION_BATCH = 100
    try:
        code, text, res = _run(["--route", "subscription"], fake, client)
        assert code == 3 and res["exit_reason"] == "usage_limit" and res["triaged"] == 100
        assert client.created == [] and client.counted == []         # no API call without --fallback
        again = FakeTriage(write=_writer(()))
        code, text, res = _run(["--route", "subscription"], again, client)
        assert code == 0 and res["triaged"] == 100
        assert [r["cand_id"] for r in again.batches[0]] == ids[100:]   # only the open batch's rest
    finally:
        btm.SESSION_BATCH = 200
    conn = _store(env)
    assert conn.execute("SELECT COUNT(*) FROM backlog_batches").fetchone()[0] == 1


def test_fallback_sends_the_rest_to_the_api(env):
    _seed(env, 200)
    client = FakeClient()
    import zotwise.discovery.backlog.triage as btm
    btm.SESSION_BATCH = 100
    try:
        code, text, res = _run(["--route", "subscription", "--fallback", "batch_api", "--usd-cap", "5"],
                               FakeTriage(modes=["ok", "limit"], write=_writer(())), client)
    finally:
        btm.SESSION_BATCH = 200
    assert code == 0, text
    assert len(client.created) == 1 and len(client.created[0][1]) == 100
    conn = _store(env)
    modes = dict(conn.execute("SELECT mode, COUNT(*) FROM triage GROUP BY mode").fetchall())
    assert modes == {"subscription": 100, "batch_api": 100}
    # Each fake answer: 200 input tokens, 4,000 read from cache, 150 out, all on the triage model.
    from zotwise.discovery.triage.prices import CACHE_WRITE_MULTIPLIER_1H, cost
    want = cost(env.triage_model, {"input_tokens": 200 * 100, "cache_read_input_tokens": 4000 * 100,
                                   "output_tokens": 150 * 100}, write_multiplier=CACHE_WRITE_MULTIPLIER_1H)
    assert res["usd_spent"] == pytest.approx(want, abs=0.005) and want > 0


def test_batch_api_cap_stops_mid_queue_and_the_next_run_continues(env):
    _seed(env, 450)
    client = FakeClient()
    code, text, res = _run(["--route", "batch_api", "--usd-cap", "0"], None, client)
    assert res["exit_reason"] == "cap" and client.created == [] and "the $0.00 cap is reached" in text
    assert res["queue_left"] == 450
    # $5 fits part of the queue by the ceiling estimate: the run stops there, nothing lost.
    code, text, first = _run(["--route", "batch_api", "--usd-cap", "5"], None, client)
    assert first["exit_reason"] == "cap" and 0 < first["triaged"] < 450 and 0 < first["usd_spent"] <= 5
    assert first["queue_left"] == 450 - first["triaged"]
    code, text, res = _run(["--route", "batch_api", "--usd-cap", "25"], None, client)
    assert code == 0, text
    assert first["triaged"] + res["triaged"] == 450 and res["window_status"] == "done"
    conn = _store(env)
    assert conn.execute("SELECT SUM(usd) FROM backlog_batches").fetchone()[0] == pytest.approx(
        first["usd_spent"] + res["usd_spent"])
    assert conn.execute("SELECT COUNT(*) FROM triage").fetchone()[0] == 450
    # --usd-cap is the run's own cap, used as given: api_usd_cap_per_run is 20 by default, and $25 above went past
    # it while 0 stopped at once.


def _weekly_due(conn, cid=None):
    """The weekly queue; with `cid`, as it would be were that paper also sighted by a weekly run (rolled back)."""
    if cid is not None:
        conn.execute("INSERT INTO sightings (cand_id, feed, detail, first_seen, run_id) VALUES (?, 'journal', 'x', "
                     "'t', 'weekly-run')", (cid,))
    try:
        return [int(r["cand_id"]) for r in inputs.due_rows(conn, VERSION, inputs.prompt_hash("x"), set())]
    finally:
        conn.rollback()


def test_weekly_due_rows_are_unaffected(env):
    ids = _seed(env, 3)
    conn = _store(env)
    # Before any triage: above the bar and untriaged, yet a backlog sighting alone makes none due; a weekly
    # sighting would.
    assert _weekly_due(conn) == [] and _weekly_due(conn, ids[0]) == [ids[0]]
    conn.close()
    _run(["--route", "subscription"])
    conn = _store(env)
    assert _weekly_due(conn) == []


def test_a_held_lock_stops_at_once(env):
    from zotwise.lock import DISCOVERY_LOCK as LOCK_NAME, lock
    _seed(env, 3)
    with lock(env.data_dir / LOCK_NAME, "someone else", lambda m: None):
        code, text, res = _run(["--route", "subscription"])
    assert code == 5 and res["exit_reason"] == "error"


def test_the_usd_cap_help_says_it_may_go_above_the_config_cap():
    # --usd-cap is that run's own cap, used as given even above api_usd_cap_per_run; the help must say so.
    import argparse
    from zotwise.discovery.backlog.command import add_arguments
    parser = argparse.ArgumentParser()
    add_arguments(parser)
    text = " ".join(parser.format_help().split())
    assert "may be higher than api_usd_cap_per_run" in text


def test_the_spend_is_priced_at_the_model_that_answered():
    # A Batch API request answered by a refusal model is priced at that model, not at triage_model.
    from zotwise.discovery.backlog.triage import _usd
    from zotwise.discovery.triage.prices import CACHE_WRITE_MULTIPLIER_1H, cost
    from zotwise.discovery.triage.run import BATCH_API, Totals
    from zotwise.discovery.triage.store import Usage
    use = {"input_tokens": 10_000, "output_tokens": 2_000}
    t = Totals()
    t.usage[BATCH_API].add(use)
    t.cache_for(BATCH_API, "claude-haiku-5-5", "medium").add(Usage(**use))
    want = cost("claude-haiku-5-5", use, write_multiplier=CACHE_WRITE_MULTIPLIER_1H)
    assert want != cost("claude-opus-5-5", use, write_multiplier=CACHE_WRITE_MULTIPLIER_1H)
    assert _usd(t) == pytest.approx(want)


def _refit(cfg, version, later, scored=()):
    """A newer cold bar, as a cold refit makes; `scored`: candidates a re-rank scored under it."""
    conn = _store(cfg)
    conn.execute("INSERT INTO bars (model_version, kind, bar_title_abstract, bar_title_only, n_title_abstract, "
                 "n_title_only, computed_at) VALUES (?,?,?,?,?,?,?)",
                 (version, "cold", 0.5, 0.4, 10, 10, later.isoformat()))
    for i, cid in enumerate(scored):
        conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                     "VALUES (?,?,?,?,?,?)", (cid, version, "{}", 0.5 + i * 0.01, 1, later.isoformat()))
    conn.commit()
    conn.close()


def test_a_cold_refit_does_not_stall_a_window_ranked_under_the_older_version(env):
    ids = _seed(env, 3)
    _refit(env, "cold-newer-0000abcd", NOW + timedelta(days=1))
    fake = FakeTriage(write=_writer(()))
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0, text
    assert [r["cand_id"] for b in fake.batches for r in b] == ids      # in the order it was ranked under
    assert res["triaged"] == 3 and res["window_status"] == "done"


def test_a_re_rank_moves_the_window_to_the_newest_version(env):
    ids = _seed(env, 3)
    # The re-rank scored them under the newer version, in the reverse order.
    _refit(env, "cold-newer-0000abcd", NOW + timedelta(days=1), scored=ids)
    fake = FakeTriage(write=_writer(()))
    _, _, res = _run(["--route", "subscription"], fake)
    assert [r["cand_id"] for b in fake.batches for r in b] == ids[::-1]
    conn = _store(env)
    assert {r[0] for r in conn.execute("SELECT model_version FROM backlog_batches")} == {"cold-newer-0000abcd"}


def test_a_window_stays_on_the_version_it_was_ranked_under_and_counts_who_waits_for_a_re_rank(env):
    # The window was ranked under VERSION. Since then another path (an explore pull, say) scored one member under a
    # newer cold bar, and one member came in after the rank, scored only under the newer bar. The window stays on
    # VERSION: its members are queued by their VERSION scores alone, the newcomer waits for a re-rank and is
    # counted, and the window is not done while it waits.
    from zotwise.discovery.backlog import notes as backlog_notes
    ids = _seed(env, 4)
    _refit(env, "cold-newer-0000abcd", NOW + timedelta(days=1), scored=[ids[0], ids[3]])
    conn = _store(env)
    conn.execute("DELETE FROM scores WHERE cand_id = ? AND model_version = ?", (ids[3], VERSION))
    conn.commit()
    conn.close()
    fake = FakeTriage(write=_writer(set(ids)))
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0, text
    # Highest VERSION score first; the newer bar's scores play no part.
    assert [r["cand_id"] for b in fake.batches for r in b] == ids[:3]
    assert res["triaged"] == 3 and res["waiting_rerank"] == 1, res
    assert res["window_status"] != "done" and res["exit_reason"] == "waiting_rerank", res
    assert "1 waiting for a re-rank (`zotwise discovery backlog rank`)" in text, text
    conn = _store(env)
    assert {r[0] for r in conn.execute("SELECT model_version FROM backlog_batches")} == {VERSION}
    # The notes find each triaged member's score under the batch's version (their query, once the items are
    # unlisted again: the run already wrote them).
    conn.execute("DELETE FROM shown")
    got = {int(r["cand_id"]): r["score"] for r in conn.execute(backlog_notes._DUE, ("alerts",))}
    assert set(got) == set(ids[:3]) and all(v is not None for v in got.values()), got
    conn.close()
    # Status says the same.
    status = "\n".join(command_status(env))
    assert "1 waiting for a re-rank" in status, status


def command_status(cfg):
    from zotwise.discovery.backlog.command import status_lines
    return status_lines(cfg)


def test_a_run_that_fails_at_once_opens_no_window(env, monkeypatch):
    from zotwise.discovery.backlog import command as backlog_command
    from zotwise.discovery.triage.context import TriageError
    _seed(env, 3)

    def broken(*args, **kwargs):
        raise TriageError("no hubs to judge against")
    monkeypatch.setattr(backlog_command, "load_context", broken)
    code, text, res = _run(["--route", "subscription", "--from", "2026-03-01", "--to", "2026-03-31"])
    assert code == 1 and "no hubs to judge against" in text
    assert res["exit_reason"] == "error" and res["window_id"] is None
    conn = _store(env)
    assert conn.execute("SELECT COUNT(*) FROM backlog_windows").fetchone()[0] == 0
