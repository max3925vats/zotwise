"""Related works in this library, with a fake embedding module. No test loads a model or
touches the network (conftest refuses sockets)."""

import dataclasses
import io
import json
from pathlib import Path

import numpy as np
import pytest

from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients
from zotwise.related import cache
from zotwise.related import compare as compare_mod
from zotwise.related.compare import REPORT_NAME, run_compare
from zotwise.related.embeddings import CANDIDATES
from zotwise.related.profile import profile_text
from zotwise.related.select import CAP, Thresholds, select_for, similarity_table
from zotwise.related.step import SKIPPED, embed_profiles, run_step
from zotwise.render.errors import RenderError
from zotwise.render.note_io import end, insert_related

from conftest import zotero_item
from ingest_fakes import FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex
from related_fakes import FAKE_MODEL, FAKE_REVISION, FakeFactory, fake_loader

TH = Thresholds(min_similarity=0.5, min_shared_refs=2, min_coupling=0.1)


# Profile

def test_profile_is_labelled_lines_title_from_zotero_in_fixed_order():
    record = {"bib": {"title": "JSON title"}, "core_finding": "Finds X.\nTwice.", "background_motivation": "Why.",
              "comparison_to_prior": "Better than Y.", "novelty": "not in the profile",
              "concepts": {"methods": [{"name": "SEC", "used_as": "a check"}], "topics": ["sec", "HIC"]}}
    snapshot = {"K1": zotero_item("K1", "Zotero <i>title</i>", [("A", "B")], 2020)}
    # Concepts without used_as, then core finding, relation, background last.
    assert profile_text("K1", record, snapshot) == (
        "Title: Zotero title\nConcept: SEC\nConcept: HIC\nCore finding: Finds X. Twice.\n"
        "Relation to prior work: Better than Y.\nBackground: Why.")


# Selection

def _vectors():
    return {"P": np.array([1.0, 0.0]), "A": np.array([0.9, 0.1]), "B": np.array([0.6, 0.8]),
            "C": np.array([0.0, 1.0]), "D": np.array([0.95, 0.05])}


def test_selection_signals_exclusions_and_order():
    sims = similarity_table(_vectors())
    refs = {"P": frozenset("abcdef"), "A": frozenset("abx"), "U": frozenset("abcdy"), "C": frozenset("a")}
    concepts = {"P": frozenset({"sec", "hic"}), "A": frozenset({"sec"})}
    cited = {frozenset(("P", "D"))}   # D is the most similar, but P cites it
    got = select_for("P", sims, refs, cited, concepts, TH)
    # A qualifies on both, U (unextracted, no vector) on coupling, B on content only; C on neither.
    assert [(n.key, n.signals) for n in got] == [
        ("A", ("content", "coupling")), ("U", ("coupling",)), ("B", ("content",))]
    assert got[0].shared_refs == 2 and got[0].shared_concepts == ("sec",) and got[1].similarity is None
    assert [n.rank for n in got] == [1, 2, 3]


def test_selection_keeps_at_most_five():
    vecs = {k: np.array([1.0, i / 100]) for i, k in enumerate("PABCDEFGH")}
    got = select_for("P", similarity_table(vecs), {}, set(), {}, TH)
    assert len(got) == CAP


def test_exclusions_happen_before_the_top_10_cut():
    # 12 others, P cites the most similar: the top 10 is taken from the 11 left, not from the raw 12.
    vecs = {"P": np.array([1.0, 0.0]), **{f"N{i:02d}": np.array([1.0, i / 100]) for i in range(12)}}
    got = select_for("P", similarity_table(vecs), {}, {frozenset(("P", "N00"))}, {}, dataclasses.replace(TH, cap=20))
    assert len(got) == 10 and "N00" not in {n.key for n in got}
    assert {n.key for n in got} == {f"N{i:02d}" for i in range(1, 11)}


# Embeddings cache and the embeddings step

def test_embed_once_per_model_revision_and_profile(tmp_path):
    path = tmp_path / "embeddings" / "embeddings.sqlite"
    factory = FakeFactory()
    first = embed_profiles({"K1": "alpha", "K2": "beta", "K3": "alpha"}, FAKE_MODEL, FAKE_REVISION, path, "tok", factory)
    assert (first.embedded, first.cached) == (2, 0) and factory.loads == [(FAKE_MODEL, FAKE_REVISION, "tok")]
    again = embed_profiles({"K1": "alpha", "K2": "beta"}, FAKE_MODEL, FAKE_REVISION, path, None, factory)
    assert (again.embedded, again.cached) == (0, 2) and len(factory.loads) == 1   # nothing missing: no load
    other = embed_profiles({"K1": "alpha"}, FAKE_MODEL, "1" * 40, path, None, factory)
    assert other.embedded == 1
    conn = cache.open_readonly(path)
    # Rows for the other revision are kept, never deleted.
    assert conn.execute("SELECT count(*) FROM vectors").fetchone()[0] == 3
    vec = cache.get_many(conn, FAKE_MODEL, FAKE_REVISION, [cache.profile_sha("alpha")])
    conn.close()
    assert list(vec.values())[0].tolist() == factory.embedder.embed("alpha")


def test_step_6c_skipped_while_no_model_is_configured(tmp_path):
    factory = FakeFactory()
    cfg = config(tmp_path)
    assert run_step(cfg, [], {}, factory) == [SKIPPED] and factory.loads == []
    assert not cfg.embeddings_path.exists()


def test_a_failed_step_logs_the_error_message_not_only_its_type(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr("zotwise.related.step.corpus_profiles", lambda paths, snapshot: {"K": "alpha"})
    class Broken(FakeFactory):
        def __call__(self, model, revision, token):
            raise OSError("download failed: connection reset")
    cfg = _with_model(config(tmp_path))
    assert run_step(cfg, [], {}, Broken()) == ["FAILED: OSError"]
    assert any("OSError" in r.getMessage() and "connection reset" in r.getMessage() for r in caplog.records)


# Rendering through a whole ingest run

@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    for key, added in (("KAAA", "2020-01-01"), ("KBBB", "2021-01-01"), ("KCCC", "2022-01-01")):
        z.item(key, added=added)
    return tmp_path, z


def _ingest(cfg, z, factory=None, **opts):
    out = io.StringIO()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=FakeExtractor(), out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()), embedder=factory or FakeFactory())
    return code, out.getvalue()


def _with_model(cfg, **th):
    return dataclasses.replace(cfg, embedding_model=FAKE_MODEL, embedding_revision=FAKE_REVISION,
                               related_min_similarity=th.get("sim", 0.5), related_min_shared_refs=2,
                               related_min_coupling=0.1)


def _notes(cfg):
    return {p.name: p.read_text() for p in (cfg.vault_root / "Literature" / "Extractions").glob("*.md")}


def test_no_model_no_related_block_and_6c_reported_skipped(env):
    tmp, z = env
    cfg = config(tmp)
    code, text = _ingest(cfg, z, limit=3)
    assert code == 0 and f"Embeddings: {SKIPPED}" in text
    assert all("MACHINE:BEGIN id=related" not in n for n in _notes(cfg).values())
    assert (cfg.data_dir / "corpus.sqlite").exists()


def test_model_configured_inserts_block_after_tail_then_reruns_unchanged(env):
    tmp, z = env
    plain = config(tmp)
    _ingest(plain, z, limit=3)
    before = _notes(plain)
    cfg = _with_model(plain)
    factory = FakeFactory()
    code, text = _ingest(cfg, z, factory, limit=3)
    assert code == 0 and "3 profiles, 0 cached, 3 embedded" in text and len(factory.loads) == 1
    after = _notes(cfg)
    for name, note in after.items():
        tail_end = note.index(end("tail"))
        related = note.index("<!-- MACHINE:BEGIN id=related -->")
        assert tail_end < related and note[tail_end:related] == end("tail") + "\n\n"
        assert "## Related in this library" in note and "Computed over" not in note
        # No footer: the block's last line is a neighbour line.
        block = note[related:note.index("<!-- MACHINE:END id=related -->")].rstrip().splitlines()
        assert block[-1].startswith("> - ")
        # Everything before the inserted block is byte-identical: persist zone untouched.
        assert note[:tail_end] == before[name][:before[name].index(end("tail"))]
    # The fake profiles are near-identical, so each paper lists the other two, as note links.
    related_block = after["Kaaa - 2001.md"].split("## Related in this library")[1]
    assert related_block.count("[[Literature/Extractions/") == 2
    assert "similar content" in after["Kaaa - 2001.md"]
    code, text = _ingest(cfg, z, factory, limit=3)
    assert _notes(cfg) == after and len(factory.loads) == 1   # all cached: no model loaded
    assert "Render: not needed" in text


class BrokenFactory(FakeFactory):
    def __call__(self, model, revision, token):
        raise OSError("download failed")


def test_failed_6c_keeps_the_render_owed_until_embeddings_succeed(env):
    tmp, z = env
    cfg = _with_model(config(tmp))
    code, text = _ingest(cfg, z, BrokenFactory(), limit=3)
    assert "Embeddings: FAILED: OSError" in text
    assert all("No related paper above the threshold." in n for n in _notes(cfg).values())
    code, text = _ingest(cfg, z, FakeFactory(), limit=3)
    assert "3 embedded" in text and "Render: not needed" not in text
    assert all("similar content" in n for n in _notes(cfg).values())


def test_no_neighbour_above_the_threshold(env):
    tmp, z = env
    cfg = _with_model(config(tmp), sim=1.01)
    _ingest(cfg, z, limit=3)
    assert all("No related paper above the threshold." in n for n in _notes(cfg).values())


def test_insertion_refused_unless_the_tail_end_marker_occurs_once():
    body = f"x\n{end('tail')}\n"
    assert insert_related(body, "R", Path("n.md")).endswith(
        "\n<!-- MACHINE:BEGIN id=related -->\nR\n<!-- MACHINE:END id=related -->\n")
    with pytest.raises(RenderError):
        insert_related(body + body, "R", Path("n.md"))
    with pytest.raises(RenderError):
        insert_related("no marker\n", "R", Path("n.md"))


# related compare

def test_compare_embeds_with_both_candidates_regardless_of_config(env):
    tmp, z = env
    cfg = config(tmp)
    _ingest(cfg, z, limit=3)
    out = io.StringIO()
    assert run_compare(cfg, out, fake_loader) == 0
    report = (cfg.data_dir / REPORT_NAME).read_text()
    for c in CANDIDATES.values():
        assert c.model in report and c.revision in report
    assert report.count("| 1 |") == 3 and "n/a" in report
    assert "\u2014" not in report   # no em dashes in generated text
    conn = cache.open_readonly(cfg.embeddings_path)
    models = {r[0] for r in conn.execute("SELECT DISTINCT model FROM vectors")}
    conn.close()
    assert models == set(CANDIDATES)
    for key in ("KAAA", "KBBB", "KCCC"):
        assert report.count(f" ({key})\n") == 1             # one section per extracted paper


def test_compare_marks_cited_and_citing_papers(env, monkeypatch):
    tmp, z = env
    cfg = config(tmp)
    _ingest(cfg, z, limit=3)
    # KAAA cites KBBB: KBBB is marked (cites) under KAAA, KAAA is marked (cited by) under KBBB.
    monkeypatch.setattr(compare_mod, "_citation_pairs", lambda cfg: frozenset({("KAAA", "KBBB")}))
    assert run_compare(cfg, io.StringIO(), fake_loader) == 0
    report = (cfg.data_dir / REPORT_NAME).read_text()
    sections = {s.split("\n", 1)[0]: s for s in report.split("\n## ")[1:]}
    under_a = next(v for k, v in sections.items() if "(KAAA)" in k)
    under_b = next(v for k, v in sections.items() if "(KBBB)" in k)
    under_c = next(v for k, v in sections.items() if "(KCCC)" in k)
    assert "(KBBB) (cites)" in under_a and "(cited by)" not in under_a
    assert "(KAAA) (cited by)" in under_b and "(cites)" not in under_b
    assert "(cites)" not in under_c and "(cited by)" not in under_c
    # Each model lists both: one mark per model per direction.
    assert report.count("(cites) |") == 2 and report.count("(cited by) |") == 2


# Render fingerprint covers related inputs

def _openalex_list(cfg, key, work_id, refs):
    from zotwise.refs.cache import OPENALEX_NAME, OPENALEX_SCHEMA, open_cache
    conn = open_cache(cfg.refs_dir / OPENALEX_NAME, OPENALEX_SCHEMA, "works")
    conn.execute("INSERT OR REPLACE INTO works (item_key, work_id, referenced_works, has_list, fetched_at) "
                 "VALUES (?, ?, ?, 1, ?)", (key, work_id, json.dumps(refs), "2099-01-01T00:00:00+00:00"))
    conn.commit()
    conn.close()


def test_unchanged_rerun_owes_no_render(env):
    tmp, z = env
    cfg = config(tmp)
    _ingest(cfg, z, limit=2)
    code, text = _ingest(cfg, z, limit=0)
    assert code == 0 and "Render: not needed" in text


def test_new_openalex_list_for_an_unextracted_item_makes_the_render_owed(env):
    tmp, z = env
    cfg = config(tmp)
    _ingest(cfg, z, limit=2)
    assert not (cfg.data_dir / "out" / "0.6.0" / "KAAA.json").exists()   # KAAA is not extracted
    assert "Render: not needed" in _ingest(cfg, z, limit=0)[1]
    _openalex_list(cfg, "KAAA", "W999", ["W1", "W2"])
    code, text = _ingest(cfg, z, limit=0)
    assert code == 0 and "Render: not needed" not in text
    assert "Render: not needed" in _ingest(cfg, z, limit=0)[1]
    # The list itself changes, membership does not: only the OpenAlex cache digest can see this.
    _openalex_list(cfg, "KAAA", "W999", ["W1", "W2", "W3"])
    assert "Render: not needed" not in _ingest(cfg, z, limit=0)[1]
    assert "Render: not needed" in _ingest(cfg, z, limit=0)[1]


def test_threshold_change_makes_the_render_owed(env):
    tmp, z = env
    cfg = _with_model(config(tmp))
    _ingest(cfg, z, limit=3)
    assert "Render: not needed" in _ingest(cfg, z, limit=3)[1]
    changed = dataclasses.replace(cfg, related_min_coupling=0.2)
    assert "Render: not needed" not in _ingest(changed, z, limit=3)[1]
    assert "Render: not needed" in _ingest(changed, z, limit=3)[1]


def test_a_record_whose_fields_have_the_wrong_shape_gets_no_profile_and_the_rest_do(tmp_path):
    # A hand-edited or old record (`concepts` as a list) is skipped and named by the render and the database
    # build; the embedding step must skip it too, not fail for the whole library.
    from zotwise.related.profile import corpus_profiles
    good, bad = tmp_path / "GOOD.json", tmp_path / "BAD.json"
    good.write_text(json.dumps({"bib": {"title": "A paper"}, "concepts": {}}))
    bad.write_text(json.dumps({"bib": {"title": "B paper"}, "concepts": ["a list, not a mapping"]}))
    got = corpus_profiles([good, bad], {})
    assert list(got) == ["GOOD"] and got["GOOD"].startswith("Title: A paper")
