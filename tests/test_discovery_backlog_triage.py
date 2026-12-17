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
                   "window_status": "done", "exit_reason": "done", "waiting_rerank": 0,
                   "could_not_score": 0}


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


def test_a_model_with_no_price_is_counted_at_the_dearest_known_price_never_free():
    # A batch submitted under an older prices table can come back from a model the table no longer lists. Its
    # requests still cost money, so the window's and the source's spend take the highest known price, not $0.
    from zotwise.discovery.backlog.triage import _usd
    from zotwise.discovery.triage.prices import CACHE_WRITE_MULTIPLIER_1H, PRICES, cost
    from zotwise.discovery.triage.run import BATCH_API, Totals
    from zotwise.discovery.triage.store import Usage
    use = {"input_tokens": 10_000, "output_tokens": 2_000}
    t = Totals()
    t.cache_for(BATCH_API, "claude-unpriced-9", "medium").add(Usage(**use))
    dearest = max(cost(m, use, write_multiplier=CACHE_WRITE_MULTIPLIER_1H) for m in PRICES)
    assert dearest > 0 and _usd(t) == pytest.approx(dearest)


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


def test_a_member_a_rank_tried_and_could_not_score_is_counted_and_the_window_finishes(env):
    # The rank under VERSION tried every member; one had nothing to score (no text), so it has no VERSION score.
    # It is never triaged, the window finishes without it, and triage, status and the notes line count it.
    from zotwise.discovery.backlog import notes as backlog_notes
    from zotwise.discovery.backlog.windows import mark_unscored
    ids = _seed(env, 4)
    conn = _store(env)
    conn.execute("DELETE FROM scores WHERE cand_id = ?", (ids[3],))
    mark_unscored(conn, [ids[3]], VERSION, NOW)
    conn.commit()
    conn.close()
    fake = FakeTriage(write=_writer({ids[0]}))
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0, text
    assert [r["cand_id"] for b in fake.batches for r in b] == ids[:3]
    assert res["window_status"] == "done" and res["exit_reason"] == "done", res
    assert res["waiting_rerank"] == 0 and res["could_not_score"] == 1, res
    assert "1 could not be scored" in text and "waiting for a re-rank" not in text, text
    status = "\n".join(command_status(env))
    assert "1 could not be scored" in status and "waiting for a re-rank" not in status, status
    conn = _store(env)
    line = backlog_notes.write_backlog_notes(env, conn, NOW)
    conn.close()
    assert "1 backlog candidates could not be scored, so no note lists them" in line, line
    # The source's catch-all note carries the count too, under its header, as the one line notes ever update.
    other = (backlog_notes.notes_folder(env) / "Other.md").read_text(encoding="utf-8")
    assert f"{backlog_notes.UNSCORED_PREFIX} 1 " in other, other


def test_the_unscored_line_in_the_note_follows_the_count_and_leaves_every_other_line(env):
    # Created with its header when there is a count; updated in place; gone at 0; nothing else touched, a hand
    # edit included. No count and no note: no note is made.
    from zotwise.discovery.backlog import notes as backlog_notes
    from zotwise.discovery.backlog.windows import mark_unscored
    path = backlog_notes.notes_folder(env) / "Other.md"
    ids = _seed(env, 4)
    _run(["--route", "subscription"], FakeTriage(write=_writer(set())))
    conn = _store(env)
    assert backlog_notes.write_backlog_notes(env, conn, NOW) == "" and not path.exists()
    # A member loses its score and the rank marks it; a second one later.
    conn.execute("DELETE FROM triage WHERE cand_id IN (?, ?)", (ids[2], ids[3]))
    conn.execute("DELETE FROM scores WHERE cand_id IN (?, ?)", (ids[2], ids[3]))
    mark_unscored(conn, [ids[3]], VERSION, NOW)
    conn.commit()
    backlog_notes.write_backlog_notes(env, conn, NOW)
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\ntype: discovery-backlog\n") and text.count(backlog_notes.UNSCORED_PREFIX) == 1
    path.write_text(text + "\nMy own line.\n", encoding="utf-8")
    mark_unscored(conn, [ids[2]], VERSION, NOW)
    conn.commit()
    backlog_notes.write_backlog_notes(env, conn, NOW)
    text = path.read_text(encoding="utf-8")
    assert f"{backlog_notes.UNSCORED_PREFIX} 2 " in text and text.count(backlog_notes.UNSCORED_PREFIX) == 1
    assert "My own line." in text
    conn.execute("DELETE FROM rank_unscored")
    conn.commit()
    backlog_notes.write_backlog_notes(env, conn, NOW)
    after = path.read_text(encoding="utf-8")
    assert backlog_notes.UNSCORED_PREFIX not in after and "My own line." in after
    conn.close()


def test_a_member_with_no_score_waits_until_a_rank_under_the_window_version_has_tried_it(env):
    # A mark under another version (an older rank) says nothing about this one: the member still waits.
    from zotwise.discovery.backlog.windows import mark_unscored
    ids = _seed(env, 2)
    conn = _store(env)
    conn.execute("DELETE FROM scores WHERE cand_id = ?", (ids[1],))
    mark_unscored(conn, [ids[1]], "cold-older-0000abcd", NOW)
    conn.commit()
    conn.close()
    code, text, res = _run(["--route", "subscription"])
    assert code == 0, text
    assert res["waiting_rerank"] == 1 and res["could_not_score"] == 0, res
    assert res["exit_reason"] == "waiting_rerank" and res["window_status"] != "done", res


def test_a_schema_16_store_with_windows_moves_to_17_keeping_its_data(env):
    # A store from before the rank marks: its table dropped and its version set back, with windows, members,
    # scores and verdicts in it. Opening it adds the empty table, leaves every row, and a member with no score
    # waits for a re-rank (no mark yet), as it did before.
    from zotwise.discovery.backlog.windows import (could_not_score, open_window, ranked_version, waiting_rerank,
                                                   windows)
    from zotwise.discovery.store import SCHEMA_VERSION, open_store_readonly
    ids = _seed(env, 3)
    conn = _store(env)
    open_window(conn, *normalize("2026-03", "2026-03"), NOW)
    conn.execute("DELETE FROM scores WHERE cand_id = ?", (ids[2],))
    conn.execute("DROP TABLE rank_unscored")
    conn.execute("PRAGMA user_version = 16")
    conn.commit()
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("candidates", "scores", "backlog_windows", "sightings", "alert_messages")}
    conn.close()
    # Read-only, before the step: the missing table reads as no marks.
    ro = open_store_readonly(store_path(env.data_dir))
    (w,) = windows(ro)
    v = ranked_version(ro, w, set())
    assert waiting_rerank(ro, w, v, set()) == 1 and could_not_score(ro, w, v, set()) == 0
    ro.close()
    conn = _store(env)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 17
    assert conn.execute("SELECT COUNT(*) FROM rank_unscored").fetchone()[0] == 0
    assert {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in counts} == counts
    (w,) = windows(conn)
    assert waiting_rerank(conn, w, ranked_version(conn, w, set()), set()) == 1
    conn.close()


def test_a_mark_lapses_when_the_member_gains_text_so_it_waits_for_a_rank_again(env):
    # A member marked for having nothing to embed that later gets a title or abstract (a rematch, a merge) could
    # now be scored: it waits for the next rank and keeps the window open, instead of counting as unscorable.
    from zotwise.discovery.backlog.windows import mark_unscored, open_window, unscored_split, windows
    ids = _seed(env, 2)
    conn = _store(env)
    open_window(conn, *normalize("2026-03", "2026-03"), NOW)
    conn.execute("DELETE FROM scores WHERE cand_id = ?", (ids[1],))
    mark_unscored(conn, [ids[1]], VERSION, NOW)
    conn.commit()
    (w,) = windows(conn)
    assert unscored_split(conn, w, VERSION, set()) == (0, 1)
    conn.execute("UPDATE candidates SET abstract = 'Now there is text to embed.' WHERE cand_id = ?", (ids[1],))
    conn.commit()
    assert unscored_split(conn, w, VERSION, set()) == (1, 0)
    conn.close()


NEWER = "cold-newer-0000abcd"


@pytest.mark.parametrize("left_by", ["library", "cut"])
def test_a_re_rank_moves_a_window_whose_members_left_play_to_the_newest_version(env, monkeypatch, left_by):
    # Ranked under VERSION, then two of three members left play: saved to the library, or removed by a cut that is
    # on. A real re-rank scores only members still in play, so the newer version scores just the third. Members out
    # of play no longer count toward a version, so the re-rank moves the window to the newest one, as a re-rank
    # always should.
    from dataclasses import replace
    ids = _seed(env, 3)
    conn = _store(env)
    if left_by == "library":
        conn.execute(f"UPDATE candidates SET in_library = 1 WHERE cand_id IN ({ids[0]}, {ids[1]})")
    else:
        conn.execute(f"UPDATE candidates SET doi = NULL WHERE cand_id IN ({ids[0]}, {ids[1]})")
        monkeypatch.setattr(command, "load_config", lambda: replace(env, discovery_cuts=("no_identifier",)))
    conn.commit()
    conn.close()
    _refit(env, NEWER, NOW + timedelta(days=1), scored=[ids[2]])
    fake = FakeTriage(write=_writer(()))
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0, text
    assert [r["cand_id"] for b in fake.batches for r in b] == [ids[2]]
    conn = _store(env)
    assert {r[0] for r in conn.execute("SELECT model_version FROM backlog_batches")} == {NEWER}
    assert res["waiting_rerank"] == 0 and res["window_status"] == "done", res


def test_a_version_tie_among_members_in_play_goes_to_the_newer_version(env):
    from zotwise.discovery.backlog.windows import open_window, ranked_version, windows
    ids = _seed(env, 3)
    _refit(env, NEWER, NOW + timedelta(days=1), scored=[ids[2]])
    conn = _store(env)
    open_window(conn, *normalize("2026-03", "2026-03"), NOW)
    (w,) = windows(conn)
    assert ranked_version(conn, w, set()) == VERSION                  # 3 against 1
    assert ranked_version(conn, w, {ids[0], ids[1]}) == NEWER         # 1 against 1: the newer
    conn.close()


def _wait_for_rerank(cfg, cid):
    """`cid` keeps no score under VERSION and gets one under a newer bar only: it waits for a re-rank."""
    conn = _store(cfg)
    conn.execute("DELETE FROM scores WHERE cand_id = ? AND model_version = ?", (cid, VERSION))
    conn.commit()
    conn.close()
    _refit(cfg, NEWER, NOW + timedelta(days=1), scored=[cid])


def test_the_recall_check_keeps_a_window_open_while_a_member_waits_for_a_re_rank(env):
    # 900 members ranked and checked as in the plain stop test, and one more scored only under a newer bar. The
    # check alone would end the window, but a member waiting may score above the stop point: the window is not
    # done, the run ends with waiting_rerank (exit 0) and names the rank, and running it again spends nothing.
    ids = _seed(env, 901)
    _wait_for_rerank(env, ids[900])
    fake = FakeTriage(write=_writer(set(ids[:20])))
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0, text
    assert "Recall check 1" in text and sum(len(b) for b in fake.batches) == 900, text
    assert res["window_status"] != "done" and res["exit_reason"] == "waiting_rerank", res
    assert res["waiting_rerank"] == 1, res
    assert "1 waiting for a re-rank (`zotwise discovery backlog rank`)" in text, text
    status = "\n".join(command_status(env))
    assert "1 waiting for a re-rank (`zotwise discovery backlog rank`)" in status, status
    seen = len(fake.batches)
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0 and len(fake.batches) == seen, text
    assert res["window_status"] != "done" and res["exit_reason"] == "waiting_rerank", res
    # The re-rank scores every member in play under the newer bar; the one that waited lands above the stop
    # point, so it is triaged before the window is done.
    conn = _store(env)
    conn.execute("INSERT OR REPLACE INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "SELECT cand_id, ?, features, score, above_bar, scored_at FROM scores WHERE model_version = ?",
                 (NEWER, VERSION))
    conn.execute("UPDATE scores SET score = 0.995 WHERE cand_id = ? AND model_version = ?", (ids[900], NEWER))
    conn.commit()
    conn.close()
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0, text
    assert [r["cand_id"] for r in fake.batches[-1]] == [ids[900]], text
    assert res["window_status"] == "done" and res["waiting_rerank"] == 0, res


def _hold_for_rerank(cfg, n):
    """`n` members ranked under VERSION with one more waiting for a re-rank; run until the recall check holds the
    window. Ranked batches take the top 600 (20 read in the first, two empty), so the stop point sits after the
    600th of the n - 1 members in play scored under VERSION. Returns (ids, fake)."""
    ids = _seed(cfg, n)
    _wait_for_rerank(cfg, ids[-1])
    fake = FakeTriage(write=_writer(set(ids[:20])))
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0 and res["exit_reason"] == "waiting_rerank", text
    return ids, fake


def _re_rank(cfg, scale, offset=0.0, moved=None):
    """A re-rank under NEWER: every member in play gets its VERSION score times `scale` plus `offset`, a new scale
    with the same order; `moved` maps members to the NEWER score the re-rank gave them instead."""
    conn = _store(cfg)
    conn.execute("INSERT OR REPLACE INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "SELECT cand_id, ?, features, score * ? + ?, above_bar, scored_at FROM scores "
                 "WHERE model_version = ?", (NEWER, scale, offset, VERSION))
    for cid, score in (moved or {}).items():
        conn.execute("UPDATE scores SET score = ? WHERE cand_id = ? AND model_version = ?", (score, cid, NEWER))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("scale", [1.0, 0.5])
def test_a_version_change_that_keeps_the_ranks_resumes_the_same_members_whatever_the_scale(env, scale):
    # The stop point is a share of the window's ranking, not a score: scores of another cold version are on another
    # scale. A re-rank that halves every score but keeps the order (the waiting member now first) resumes exactly
    # the members it would at the old scale.
    ids, fake = _hold_for_rerank(env, 901)
    top = 0.99 * scale + 0.0001
    _re_rank(env, scale, moved={ids[900]: top})
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0, text
    assert "put 1 still to triage above the stop point" in text, text
    assert [r["cand_id"] for r in fake.batches[-1]] == [ids[900]], text
    assert res["window_status"] == "done" and res["waiting_rerank"] == 0, res


@pytest.mark.parametrize("direction", ["up", "down"])
def test_a_version_change_that_moves_a_member_across_the_share(env, direction):
    # 1201 members: 600 ranked above the stop point, 300 of the 600 below it checked, 300 below still to triage,
    # and one waiting. The stop point is half the ranking. Under the new version (scores on another scale):
    # up: one member still to triage moves from below the share to the top, the waiting one to the bottom, so
    #     ranked triage resumes with that member first;
    # down: nothing still to triage ranks above the share (the waiting one goes to the bottom), though on the new
    #     scale many of them score above the old stop point's score: the window is done.
    ids, fake = _hold_for_rerank(env, 1201)
    conn = _store(env)
    triaged = {int(r[0]) for r in conn.execute("SELECT cand_id FROM triage")}
    conn.close()
    below = [c for c in ids[600:1200] if c not in triaged]
    assert len(below) == 300
    if direction == "up":
        _re_rank(env, 0.5, moved={below[-1]: 0.9, ids[1200]: 0.0})
    else:
        _re_rank(env, 1.0, offset=0.1, moved={ids[1200]: 0.0})
    seen = len(fake.batches)
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0, text
    if direction == "up":
        assert "put 1 still to triage above the stop point" in text, text
        assert fake.batches[seen][0]["cand_id"] == below[-1], text
    else:
        assert "window done" in text and len(fake.batches) == seen, text
        assert res["window_status"] == "done", res


def test_a_stop_point_stored_as_a_score_alone_gets_its_share_once(env):
    # A window held at its recall check before the stop point was kept as a share: its check record has no share.
    # The first run that needs it works the share out from the stop point's own ranked batch, under that batch's
    # version, and stores it; later runs read the stored share.
    from zotwise.discovery.backlog.windows import state, set_state
    ids, fake = _hold_for_rerank(env, 901)
    conn = _store(env)
    key = "check:1:1"
    check = state(conn, key)
    assert check["share"] == pytest.approx(600 / 900), check
    old = {k: v for k, v in check.items() if k != "share"}
    set_state(conn, key, old)
    conn.close()
    _re_rank(env, 0.5, moved={ids[900]: 0.9})
    code, text, res = _run(["--route", "subscription"], fake)
    assert code == 0 and "put 1 still to triage above the stop point" in text, text
    conn = _store(env)
    assert state(conn, key)["share"] == pytest.approx(600 / 900)
    conn.close()


def test_a_done_window_does_not_send_a_waiting_member_to_a_rank_but_status_counts_it(env):
    # A member that joined after the window was done, scored only under a newer bar: no rank reopens a done
    # window, so triage does not say to run one; status still shows the count on every window.
    ids = _seed(env, 3)
    code, text, res = _run(["--route", "subscription"])
    assert res["window_status"] == "done", res
    conn = _store(env)
    late = int(conn.execute("INSERT INTO candidates (title, doi, abstract, abstract_source, title_only, authors, "
                            "in_library, venue, year) VALUES ('Late', '10.9/late', 'Late.', 'crossref', 0, '[]', 0, "
                            "'J', 2026)").lastrowid)
    conn.execute("INSERT INTO sightings (cand_id, feed, detail, first_seen, run_id) VALUES "
                 "(?, 'scholar_alert', 'm0', 't', 'backlog-1')", (late,))
    conn.commit()
    conn.close()
    _refit(env, NEWER, NOW + timedelta(days=1), scored=[late])
    code, text, res = _run(["--route", "subscription"])
    assert code == 0 and res["exit_reason"] == "done", text
    assert "rank`)" not in text, text
    status = "\n".join(command_status(env))
    assert "1 waiting for a re-rank" in status and "rank`)" not in status, status
    assert ids


def test_overlapping_windows_count_a_member_that_could_not_be_scored_once(env):
    # Both windows hold the member; the note's line and the triage summary count papers, not window memberships.
    from zotwise.discovery.backlog import notes as backlog_notes
    from zotwise.discovery.backlog.windows import EARLIEST, LATEST, mark_unscored, open_window
    ids = _seed(env, 2)
    conn = _store(env)
    conn.execute("DELETE FROM scores WHERE cand_id = ?", (ids[1],))
    mark_unscored(conn, [ids[1]], VERSION, NOW)
    open_window(conn, *normalize("2026-03", "2026-03"), NOW)
    open_window(conn, EARLIEST, LATEST, NOW)
    conn.commit()
    assert backlog_notes.unscored_count(conn, "alerts", set()) == 1
    line = backlog_notes.write_backlog_notes(env, conn, NOW)
    conn.close()
    assert "1 backlog candidates could not be scored" in line, line
    # The Other note's line names the cause as it is: a candidate with no title has nothing to embed.
    other = (env.vault_root / env.discovery_dir / "Backlog" / "Other.md").read_text()
    assert "(no title to embed)" in other and "abstract" not in other.split("Could not be scored:")[1].splitlines()[0], other


def _no_key_in_keychain():
    """The production client with the Keychain answering as it does when no key is stored."""
    import subprocess
    from zotwise.discovery.triage.apikey import keychain_key
    from zotwise.discovery.triage.batch import default_client

    def security(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 44, stdout="", stderr="item not found")
    return default_client(lambda: keychain_key(runner=security))


@pytest.mark.parametrize("what", ["missing", "refused"])
def test_a_missing_or_refused_api_key_exits_2_as_not_signed_in(env, what):
    from zotwise.discovery.triage.apikey import MISSING, REJECTED
    _seed(env, 3)
    if what == "missing":
        factory = _no_key_in_keychain
    else:
        client = FakeClient(fail=("count_tokens", 401))
        factory = lambda: client       # noqa: E731
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main(["backlog", "triage", "--route", "batch_api"], out,
                                      extractor=FakeTriage(), client_factory=factory)
    text = out.getvalue() + err.getvalue()
    assert code == 2, text
    assert (MISSING if what == "missing" else REJECTED) in text
    res = json.loads([x for x in out.getvalue().splitlines() if x.startswith(RESULT)][0][len(RESULT):])
    assert res["exit_reason"] == "error" and res["triaged"] == 0, res
