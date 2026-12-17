"""Candidates are sent under 6-digit aliases unique
within their batch, seeded from the batch's id; a reply id that is not an alias of its batch is dropped, never
credited to a neighbour. Both routes; the Batch API's map is stored with the batch (store version 10)."""

import json

from zotwise.discovery.store import SCHEMA_VERSION, open_store, store_path
from zotwise.discovery.triage.batch import BatchRoute
from zotwise.discovery.triage.inputs import ALIAS_HIGH, ALIAS_LOW, aliased, aliases, output_schema, verdicts_for
from zotwise.discovery.triage.store import BatchRecord, ensure_tables, pending_batches, record_batch
from zotwise.discovery.triage.validate import check_lines, check_reply, Checked

from triage_fakes import FakeClient

HUB = "Ion exchange"
OPTIONS = {1: frozenset({HUB}), 2: frozenset({HUB}), 3: frozenset({HUB})}


def _line(cid, verdict="close"):
    return json.dumps({"cand_id": cid, "verdict": verdict, "reason": "fits", "hubs": [HUB]})


def test_aliases_are_six_digits_unique_and_the_same_for_the_same_batch_id():
    ids = list(range(1, 26))
    first = aliases("run1-3", ids)
    assert set(first) == set(ids) and len(set(first.values())) == 25
    assert all(ALIAS_LOW <= a <= ALIAS_HIGH for a in first.values())
    assert aliases("run1-3", ids) == first                 # a retry of the batch reuses them
    assert aliases("run1-4", ids) != first
    recs = [{"cand_id": 1, "title": "x"}]
    assert aliased(recs, {1: 123456}) == [{"cand_id": 123456, "title": "x"}] and recs[0]["cand_id"] == 1


def test_a_swapped_or_off_by_one_id_is_dropped_not_credited_to_a_neighbour():
    alias_of = aliases("b", [1, 2, 3])
    back = {a: c for c, a in alias_of.items()}
    a1, a2, a3 = alias_of[1], alias_of[2], alias_of[3]
    # Line for 1 answered with its own alias; 2 answered with a3+1 (off by one); the real id 3 (never sent).
    text = "\n".join([_line(a1), _line(a3 + 1 if a3 + 1 not in back else a3 - 1), _line(3)]) + "\n"
    got = check_lines(text, {1, 2, 3}, OPTIONS, back)
    assert set(got.verdicts) == {1} and got.missing == [2, 3]
    assert sum("is not an alias of this batch" in d for d in got.dropped) == 2
    # Swapped digits: 2's alias with two digits transposed names no candidate, so the line is dropped and 2 goes
    # to a later batch. (With real ids, 101 for 110 could have named a neighbour.)
    digits = str(a2)
    i = next(k for k in range(5) if digits[k] != digits[k + 1])
    swapped = int(digits[:i] + digits[i + 1] + digits[i] + digits[i + 2:])
    assert swapped not in back
    got = check_lines(_line(swapped, "not") + "\n", {1, 2, 3}, OPTIONS, back)
    assert not got.verdicts and got.missing == [1, 2, 3]
    assert got.dropped == [f"cand_id {swapped} is not an alias of this batch"]


def test_a_batch_api_reply_must_carry_its_own_requests_alias():
    out = Checked()
    assert check_reply(_line(500001), 2, OPTIONS, out, alias=500001) and out.verdicts[2].cand_id == 2
    other = Checked()
    assert not check_reply(_line(500002), 2, OPTIONS, other, alias=500001)
    assert other.dropped == ["cand_id 500002 is not an alias of this batch"]
    assert not check_reply(_line(2), 2, OPTIONS, Checked(), alias=500001)       # the real id, never sent


def test_a_resumed_batch_uses_its_stored_aliases_and_an_older_batch_its_real_ids(tmp_path):
    conn = open_store(store_path(tmp_path))
    ensure_tables(conn)
    rec = BatchRecord("msgbatch_001", "run1", "triage", "m", "medium", "h", "0.2.1", [1, 2], None,
                      {700001: 1, 700002: 2})
    record_batch(conn, rec, "t")
    record_batch(conn, BatchRecord("msgbatch_000", "run0", "triage", "m", "medium", "h", "0.2.1", [3]), "t")
    got = {r.batch_id: r for r in pending_batches(conn, "triage")}
    assert got["msgbatch_001"].aliases == {700001: 1, 700002: 2} and got["msgbatch_000"].aliases is None
    # The fake replies with the id its message carried; here a message with no candidates line, so the request's
    # custom_id id, which only an older batch (no map) accepts.
    client = FakeClient()
    route = BatchRoute(client, sleep=lambda s: None, clock=lambda: 0.0)
    system = BatchRoute.system("skill")
    read = verdicts_for("0.3.0")
    bid = route.submit("m", "medium", system, [(3, "a message")], output_schema(read))
    client.known[bid] = dict(client.created)[bid]
    assert set(route.collect(bid, [3], {3: frozenset({HUB})}, verdicts=read).checked.verdicts) == {3}
    assert route.collect(bid, [3], {3: frozenset({HUB})}, {900000: 3}, verdicts=read).failed == {3: "no valid reply"}


def test_a_version_9_store_gains_alias_map_with_its_batches_kept(tmp_path):
    path = store_path(tmp_path)
    conn = open_store(path)
    conn.execute("CREATE TABLE IF NOT EXISTS triage_batches (batch_id TEXT PRIMARY KEY, run_id TEXT, purpose TEXT, "
                 "sample TEXT, model TEXT, effort TEXT, prompt_hash TEXT, skill_version TEXT, cand_ids TEXT, "
                 "submitted_at TEXT, ended_at TEXT, status TEXT)")
    conn.execute("INSERT INTO triage_batches (batch_id, purpose, cand_ids, status) VALUES "
                 "('msgbatch_old', 'triage', '[4]', 'submitted')")
    conn.execute("PRAGMA user_version = 9")
    conn.commit()
    conn.close()
    conn = open_store(path)
    assert SCHEMA_VERSION == 18 and conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    row = conn.execute("SELECT * FROM triage_batches").fetchone()
    assert row["batch_id"] == "msgbatch_old" and row["cand_ids"] == "[4]" and row["alias_map"] is None
