"""Triage inputs and checks: the pinned skill, hubs.tsv, candidate records, the
few-shot examples, what is due, and the validation rules for output lines."""

import json

import numpy as np
import pytest

from zotwise.config import REPO_ROOT
from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.triage import examples as ex
from zotwise.discovery.triage import inputs
from zotwise.discovery.triage.context import TriageError, load_context
from zotwise.discovery.triage.store import ensure_tables, record_failures, write_verdicts, Provenance, Verdict
from zotwise.discovery.triage.subscription import TRIAGE_SKILL_DIR, skill_version
from zotwise.discovery.triage.validate import check_lines, check_reply, Checked

from triage_fakes import HUBS, VERSION, add_candidates, make_config, skill, write_hubs

# Pinning

def test_paper_triage_is_pinned_like_the_others():
    pinned = (TRIAGE_SKILL_DIR / "PINNED").read_text()
    # The pinned copy names its tag and commit; a public export's variant names them after "public variant of".
    words = pinned.removeprefix("public variant of ").replace("(", "").replace(")", "").split()
    assert words[0] == "paper-triage-v0.3.0" and len(words[1]) == 40
    assert skill_version(TRIAGE_SKILL_DIR) == "0.3.0"
    assert (REPO_ROOT / ".claude" / "skills" / "paper-triage").resolve() == TRIAGE_SKILL_DIR.resolve()


# hubs.tsv

def test_hubs_most_papers_first_without_citations(tmp_path):
    cfg = make_config(tmp_path)
    write_hubs(cfg)
    hubs = inputs.load_hubs(cfg)       # no render here: a hub's papers are those its summary was written from
    assert [h.name for h in hubs] == ["Ion exchange", "Hydrophobic interaction chromatography", "Protein adsorption"]
    assert hubs[0].papers == ("K1", "K2", "K3", "K4")
    text = inputs.hubs_tsv(hubs)
    assert text.splitlines()[0] == "Ion exchange\tSalt gradients for charge variants."
    assert "[@" not in text and len(text.splitlines()) == 3
    assert inputs.token_estimate(text) == (len(text) + 3) // 4
    assert inputs.paper_hubs(hubs)["K4"] == ["Ion exchange"]
    assert len(inputs.paper_hubs(hubs)["K2"]) == 3


def test_a_batch_hubs_file_is_the_union_of_its_candidates_options(tmp_path):
    cfg = make_config(tmp_path)
    write_hubs(cfg)
    hubs = inputs.load_hubs(cfg)
    recs = [{"cand_id": 1, "hub_options": ["Protein adsorption"]},
            {"cand_id": 2, "hub_options": ["Protein adsorption", "Ion exchange"]}]
    assert [h.name for h in inputs.batch_hubs(hubs, recs)] == ["Ion exchange", "Protein adsorption"]
    assert inputs.batch_hubs(hubs, [{"cand_id": 3, "hub_options": []}]) == []


def test_no_hub_summaries_stops_triage(tmp_path):
    cfg = make_config(tmp_path)
    add_candidates(cfg, 2)
    conn = open_store(store_path(cfg.data_dir))
    with pytest.raises(TriageError, match="no hub summaries"):
        load_context(cfg, conn, [], skill(tmp_path))


# Records and due

def test_record_has_the_fields_the_skill_names(tmp_path):
    cfg = make_config(tmp_path)
    add_candidates(cfg, 4)
    conn = open_store(store_path(cfg.data_dir))
    rows = conn.execute("SELECT * FROM candidates ORDER BY cand_id").fetchall()
    r = inputs.record(rows[0], {"topic", "journal"}, [{"title": "x", "abstract": None, "label": "library"}])
    assert set(r) == {"cand_id", "title", "abstract", "title_only", "venue", "year", "first_author", "last_author",
                      "feeds", "cites", "hub_options", "examples"}
    assert r["first_author"] == "Ann Lee" and r["last_author"] == "Bo Kim" and r["feeds"] == ["journal", "topic"]
    to = inputs.record(rows[3], set(), [])
    assert to["title_only"] is True and to["abstract"] is None


@pytest.mark.parametrize("column, value, link", [
    ("isbn", "9780123456789", None),
    ("arxiv_id", "2601.01234", None),
    ("pmid", "41234567", None),
    ("pmcid", "PMC1234567", None),
    (None, None, "https://pubmed.ncbi.nlm.nih.gov/41234567/"),
])
def test_the_no_identifier_flag_needs_every_identifier_missing(tmp_path, monkeypatch, column, value, link):
    # A paper with no DOI but any identifier the no-identifier cut accepts (on the candidate or in a matched
    # alert listing's link) is never sent as having none.
    cfg = make_config(tmp_path)
    write_hubs(cfg)
    ids = add_candidates(cfg, 3)
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    conn.execute("UPDATE candidates SET doi = NULL WHERE cand_id IN (?, ?)", (ids[0], ids[1]))
    if column:
        conn.execute(f"UPDATE candidates SET {column} = ? WHERE cand_id = ?", (value, ids[0]))
    if link:
        conn.execute("INSERT INTO alert_listings (msg_uid, idx, resolved_url, cand_id) VALUES ('m1', 0, ?, ?)",
                     (link, ids[0]))
    conn.commit()
    monkeypatch.setattr(ex.Examples, "for_rows", lambda self, rows: {int(r["cand_id"]): ([], []) for r in rows})
    ctx = load_context(cfg, conn, [], skill(tmp_path))
    rows = conn.execute("SELECT * FROM candidates ORDER BY cand_id").fetchall()
    flags = {r["cand_id"]: r.get("no_identifier", False) for r in ctx.records(rows)}
    assert flags == {ids[0]: False, ids[1]: True, ids[2]: False}


def test_due_is_above_the_bar_untriaged_not_failed_twice_best_first(tmp_path):
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 6, below=(5,))
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    phash = inputs.prompt_hash("abc")
    write_verdicts(conn, [Verdict(ids[0], "close", "r")], Provenance("m", "e", "subscription", "0.1.0", phash, "r1"),
                   "b", {}, "t")
    record_failures(conn, [ids[1]], phash, "no valid line", "t")
    record_failures(conn, [ids[2]], phash, "no valid line", "t")
    record_failures(conn, [ids[2]], phash, "no valid line", "t")
    due = [int(r["cand_id"]) for r in inputs.due_rows(conn, VERSION, phash, {ids[3]})]
    assert due == [ids[1], ids[4]]
    # Under another prompt hash (a new skill version) a verdict stands: the triaged one is not due again, while
    # failure counts start over.
    again = [int(r["cand_id"]) for r in inputs.due_rows(conn, VERSION, inputs.prompt_hash("other", "0.3.0"), set())]
    assert again == [ids[1], ids[2], ids[3], ids[4]]


def test_prompt_hash_follows_the_skill_not_the_hubs():
    assert inputs.prompt_hash("a") == inputs.prompt_hash("a") != inputs.prompt_hash("b")


# Examples

def _pool(vectors, label):
    pool = ex.Pool()
    for i, v in enumerate(vectors):
        pool.add(np.array(v, dtype=float) / np.linalg.norm(v), {"title": f"{label}{i}", "abstract": None,
                                                                 "label": label})
    return pool


def test_examples_nearest_four_saved_four_passed():
    x = np.array([1.0, 0.0])
    saved = _pool([[1, 0.1 * i] for i in range(6)], "saved")
    passed = _pool([[1, 0.2 * i] for i in range(6)], "passed")
    lib = _pool([[1, 0]], "library")
    got = ex.pick(x, saved, passed, lib)
    assert [g["title"] for g in got] == ["saved0", "saved1", "saved2", "saved3", "passed0", "passed1", "passed2",
                                         "passed3"]


def test_examples_fill_from_the_other_label_then_the_library():
    x = np.array([1.0, 0.0])
    saved = _pool([[1, 0.1 * i] for i in range(5)], "saved")
    passed = _pool([[1, 0.5]], "passed")
    lib = _pool([[1, 0.3], [0, 1], [1, 0.05]], "library")
    got = [g["title"] for g in ex.pick(x, saved, passed, lib)]
    assert got == ["saved0", "saved1", "saved2", "saved3", "passed0", "saved4", "library2", "library0"]


def test_examples_before_any_label_are_eight_library_papers():
    x = np.array([0.0, 1.0])
    lib = _pool([[1, 0.1 * i] for i in range(12)], "library")
    got = ex.pick(x, ex.Pool(), ex.Pool(), lib)
    assert len(got) == 8 and {g["label"] for g in got} == {"library"}
    assert got[0]["title"] == "library11"


def test_hub_options_from_the_twenty_nearest_library_papers_most_shared_first():
    x = np.array([1.0, 0.0])
    lib = ex.Pool()
    hubs_of = {}
    # 25 papers, nearest first: the 21st and later are too far to count.
    for i in range(25):
        v = np.array([1.0, 0.02 * i])
        lib.add(v / np.linalg.norm(v), {"title": f"L{i}"}, key=f"K{i}")
        hubs_of[f"K{i}"] = ["Far hub"] if i >= 20 else (["Common"] + (["Near"] if i == 0 else [])
                                                         + (["Twice"] if i in (5, 6) else []))
    got = ex.hub_options(x, lib, hubs_of)
    assert got == ["Common", "Twice", "Near"]                  # 20, 2, then 1 (the nearest paper's)
    many = {f"K{i}": [f"Hub {i}"] for i in range(25)}
    got = ex.hub_options(x, lib, many)
    assert got == [f"Hub {i}" for i in range(15)]              # all tied at one: nearer first, at most 15


def test_options_and_examples_from_real_vectors(tmp_path):
    """The whole path with the fake embedder: library and candidate vectors cached, the bar's means, options."""
    from zotwise.discovery.bars import current_bar
    from zotwise.discovery.features import candidate_text
    from zotwise.discovery.vectors import embed_library, embed_texts, separator_for
    from related_fakes import FAKE_MODEL, FAKE_REVISION, FakeFactory
    cfg = make_config(tmp_path, embedding_model=FAKE_MODEL, embedding_revision=FAKE_REVISION)
    items = [{"item_key": f"K{i}", "title": t, "abstract": a} for i, (t, a) in
             enumerate([("Ion exchange of antibodies", "Salt gradients on resins."),
                        ("Hydrophobic interaction resins", "Aggregates and salts."),
                        ("Water near surfaces", "Density fluctuations."),
                        ("Untitled", None)], 1)]
    embed_library(cfg, items, FakeFactory())
    add_candidates(cfg, 2)
    conn = open_store(store_path(cfg.data_dir))
    rows = conn.execute("SELECT * FROM candidates ORDER BY cand_id").fetchall()
    embed_texts(cfg, {f"c{r['cand_id']}": candidate_text(r, separator_for(FAKE_MODEL)) for r in rows},
                FakeFactory())
    hubs = [inputs.Hub("Ion exchange", "x", ("K1", "K2")), inputs.Hub("Water", "y", ("K3",))]
    examples = ex.load_examples(cfg, conn, items, current_bar(conn), inputs.paper_hubs(hubs))
    got = examples.for_rows(rows)
    shown, options = got[int(rows[0]["cand_id"])]
    assert len(shown) == 3 and {s["label"] for s in shown} == {"library"}       # papers with an abstract
    assert sorted(options) == ["Ion exchange", "Water"] and options[0] == "Ion exchange"


def test_an_explore_listing_never_makes_a_saved_example(tmp_path):
    """Explore looks back more widely than the weekly run, so a paper's explore listing cannot date a save and
    turn it into a `saved` example; a save from a weekly note still does."""
    from datetime import timedelta
    from zotwise.discovery.bars import current_bar
    from zotwise.discovery.features import candidate_text
    from zotwise.discovery.labels import sync_labels
    from zotwise.discovery.vectors import embed_texts, separator_for
    from related_fakes import FAKE_MODEL, FAKE_REVISION, FakeFactory
    from triage_fakes import NOW
    cfg = make_config(tmp_path, embedding_model=FAKE_MODEL, embedding_revision=FAKE_REVISION)
    explored, weekly = add_candidates(cfg, 2)
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)

    def day(n: int) -> str:
        return (NOW - timedelta(days=n)).date().isoformat()

    conn.executemany("INSERT INTO shown (cand_id, note_date, section) VALUES (?,?,?)",
                     [(explored, day(20), "explore"), (explored, day(5), "read"), (weekly, day(5), "read")])
    conn.commit()
    added = (NOW - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # The explored paper matches a library item by title and first author only, added between its explore
    # listing and its weekly one: an older item of that title is another paper.
    items = [{"item_key": "K1", "title": "Paper 0 on chromatography", "doi": None, "first_author": {"last": "Lee"},
              "collections": [], "date_added": added},
             {"item_key": "K2", "title": "Paper 1 on chromatography", "doi": "10.9/p1", "first_author": {"last": "Lee"},
              "collections": [], "date_added": added}]
    sync_labels(conn, items, NOW)
    rows = conn.execute("SELECT * FROM candidates ORDER BY cand_id").fetchall()
    embed_texts(cfg, {f"c{r['cand_id']}": candidate_text(r, separator_for(FAKE_MODEL)) for r in rows},
                FakeFactory())
    examples = ex.load_examples(cfg, conn, [], current_bar(conn))
    assert [r["title"] for r in examples.saved.shown] == ["Paper 1 on chromatography"]


def test_short_abstract():
    assert ex.short(" ".join(["w"] * 70)).endswith(" ...") and ex.short(None) is None


# Validation

BATCH = {1, 2, 3}
HUB_NAMES = {c: frozenset(h[0] for h in HUBS) for c in range(1, 10)}


def _line(cid, verdict="close", reason="fits", hubs=("Protein adsorption",)):
    return json.dumps({"cand_id": cid, "verdict": verdict, "reason": reason, "hubs": list(hubs)})


def test_valid_lines_are_kept():
    got = check_lines(_line(1) + "\n" + _line(2, "not", hubs=()) + "\n", BATCH, HUB_NAMES)
    assert set(got.verdicts) == {1, 2} and got.missing == [3] and not got.dropped


def test_unparsable_line_and_foreign_cand_id_and_bad_verdict_are_dropped():
    text = "\n".join(["{not json", _line(9), _line(2, "maybe"), _line(3)])
    got = check_lines(text, BATCH, HUB_NAMES)
    assert set(got.verdicts) == {3} and got.missing == [1, 2] and len(got.dropped) == 3
    assert any("not in the batch" in d for d in got.dropped) and any("'maybe'" in d for d in got.dropped)


def test_a_hub_outside_the_candidates_options_drops_just_that_name():
    options = {1: frozenset({"Protein adsorption"}), 2: frozenset({"Ion exchange"})}
    got = check_lines(_line(1, hubs=("Protein adsorption", "Ion exchange", "Made up hub")), BATCH, options)
    assert got.verdicts[1].hubs == ("Protein adsorption",)
    assert got.unknown_hubs == ["1: Ion exchange", "1: Made up hub"]     # Ion exchange is 2's option, not 1's


def test_long_reason_is_kept_and_flagged():
    got = check_lines(_line(1, reason=" ".join(["word"] * 30)), BATCH, HUB_NAMES)
    assert 1 in got.verdicts and got.long_reasons == ["1: 30 words"]
    assert any("over 25 words" in w for w in got.warnings())


def test_second_line_for_a_candidate_keeps_the_first():
    got = check_lines(_line(1) + "\n" + _line(1, "not"), BATCH, HUB_NAMES)
    assert got.verdicts[1].verdict == "close" and len(got.dropped) == 1


def test_wrong_types_drop_the_line():
    got = check_lines(json.dumps({"cand_id": 1, "verdict": "close", "reason": 3, "hubs": []}), BATCH, HUB_NAMES)
    assert not got.verdicts and got.missing == [1, 2, 3]


def test_one_batch_api_reply():
    out = Checked()
    assert check_reply(_line(5), 5, HUB_NAMES, out) and out.verdicts[5].verdict == "close"
    other = Checked()
    assert not check_reply(_line(6), 5, HUB_NAMES, other) and other.dropped == ["cand_id 6 is not in the batch"]
    assert not check_reply("not json", 7, HUB_NAMES, other)


def test_the_output_schema_follows_the_skill_version():
    assert inputs.output_schema(inputs.verdicts_for("0.3.0"))["properties"]["verdict"]["enum"] == ["read", "not"]
    assert inputs.OUTPUT_SCHEMA["properties"]["verdict"]["enum"] == ["close", "adjacent", "not"]
    assert inputs.prompt_hash("a", "0.3.0") != inputs.prompt_hash("a", "0.2.1") == inputs.prompt_hash("a")


def test_old_verdicts_count_close_as_read_and_adjacent_as_not(tmp_path):
    from zotwise.discovery.backlog.windows import verdict_counts
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 5)
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    prov = Provenance("m", "e", "subscription", "0.2.1", "old", "r1")
    write_verdicts(conn, [Verdict(ids[0], "close", "r"), Verdict(ids[1], "adjacent", "r"),
                          Verdict(ids[2], "not", "r")], prov, "b", {}, "t1")
    new = Provenance("m", "e", "subscription", "0.3.0", "new", "r2")
    write_verdicts(conn, [Verdict(ids[3], "read", "r")], new, "b", {}, "t2")
    assert verdict_counts(conn, ids, "new") == (2, 0, 2, 1)


def test_a_read_reply_from_skill_0_3_0_is_kept_on_the_batch_api():
    # paper-triage 0.3.0 answers read or not; the Batch API's reply check must take the verdicts of the skill
    # that ran, or every read is lost as "no valid reply".
    out = Checked()
    assert check_reply(_line(5, "read"), 5, HUB_NAMES, out, verdicts=inputs.verdicts_for("0.3.0"))
    assert out.verdicts[5].verdict == "read" and not out.dropped
    old = Checked()
    assert not check_reply(_line(6, "adjacent"), 6, HUB_NAMES, old, verdicts=inputs.verdicts_for("0.3.0"))
