"""The `centered` cut: the arithmetic on hand-built vectors,
the means stored with each bar and reused, the model version, scoring unchanged with the cut off, and a dry
run with cuts on end to end."""

import io
import json
from dataclasses import replace
from datetime import datetime, timezone

import numpy as np
import pytest

from zotwise.discovery import command
from zotwise.discovery import bars
from zotwise.discovery import prefilter as pf
from zotwise.discovery.score import BAR_PERCENTILE, center, leave_one_out, mean_of, means_hash, percentile, \
    top_k_to, unit_rows
from zotwise.discovery.vectors import library_matrices

from discovery_fakes import KEY, FakeWeb
from related_fakes import FakeFactory
from test_discovery_prefilter import LIBRARY, _add, _cfg, _store
from test_discovery_score_command import BUDGET, _crossref, _main, _no_waiting, _openalex, _setup  # noqa: F401

NOW = datetime(2026, 11, 22, 6, tzinfo=timezone.utc)
LATER = datetime(2026, 11, 29, 6, tzinfo=timezone.utc)


def test_a_pair_compressed_near_095_separates_after_centering():
    # Four vectors sharing one large direction, as SPECTER2 puts science papers: every raw pair is close.
    m = np.array([[4.0, 1, 0], [4, 0, 1], [4, -1, 0], [4, 0, -1]])
    raw = unit_rows(m) @ unit_rows(m).T
    assert raw[0, 1] == pytest.approx(16 / 17) and raw[0, 1] > 0.94
    mean = mean_of(m)
    c = unit_rows(center(m, mean))
    centered = c @ c.T
    assert centered[0, 1] == pytest.approx(0.0, abs=1e-9) and centered[0, 2] == pytest.approx(-1.0)
    # top_k_to renormalises whatever it is given: centered rows in, centered cosines out.
    assert top_k_to(center(m[:1], mean), center(m[1:2], mean), 1)[0] == pytest.approx(0.0, abs=1e-9)


def test_leave_one_out_centers_similarities_but_not_the_duplicate_test():
    m = np.array([[4.0, 1, 0], [4, 1, 0.0001], [4, -1, 0], [4, 0, 1], [4, 0, -1]])
    mean = mean_of(m)
    got = leave_one_out(m, k=1, mean=mean)
    # Row 0's raw twin (row 1) is left out, so its best centered match is row 3 or 4, not its twin.
    assert got[0] < 0.1
    assert leave_one_out(m, k=1)[0] > 0.9           # off: raw, as in 49


def test_means_hash_moves_with_the_means_and_not_with_noise():
    a, b = np.array([0.1, 0.2]), np.array([0.3, 0.4])
    assert means_hash(a, b) == means_hash(a + 1e-9, b)
    assert means_hash(a, b) != means_hash(a + 1e-3, b) != means_hash(a, None)


def _scored_store(tmp_path):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    _add(conn, "Protein A capture of antibodies", doi="10.6/a", abstract="Capture yields on resin.")
    _add(conn, "Cell culture media", doi="10.6/b")
    _add(conn, "Viral clearance by filtration", doi="10.6/c", abstract="Parvovirus retention.")
    return cfg, conn


def test_off_scores_as_in_49(tmp_path):
    cfg, conn = _scored_store(tmp_path)
    stats = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    assert not stats.bar.centered and bars.CENTERED_SUFFIX.search(stats.bar.model_version) is None
    lib = library_matrices(cfg, LIBRARY)
    assert stats.bar.title_abstract == pytest.approx(percentile(leave_one_out(lib.title_abstract), BAR_PERCENTILE))
    # Means are stored with the bar even with the cut off; they change nothing.
    row = conn.execute("SELECT mean_title_abstract, mean_title_only FROM bars").fetchone()
    assert row[0] is not None and row[1] is not None
    feats = [json.loads(r[0]) for r in conn.execute("SELECT features FROM scores")]
    assert all(0.5 < f["a"] <= 1.0 for f in feats)    # raw cosines of letter counts: compressed and high


def test_centered_on_is_a_new_version_with_stored_means_reused(tmp_path):
    cfg, conn = _scored_store(tmp_path)
    off = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    on_cfg = replace(cfg, discovery_cuts=("centered",))
    on = pf.score_candidates(on_cfg, conn, LIBRARY, None, LATER, FakeFactory())
    assert on.bar_computed and on.bar.centered
    assert on.bar.model_version.startswith(off.bar.model_version + "-c")       # same date and library hash
    assert on.bar.model_version.endswith(means_hash(on.bar.mean_title_abstract, on.bar.mean_title_only))
    # The candidates embedded by the first run are in the means: library plus candidates of each kind.
    assert (on.bar.mean_cands_title_abstract, on.bar.mean_cands_title_only) == (2, 1)
    assert on.scored == 3
    lib = library_matrices(cfg, LIBRARY)
    assert on.bar.title_abstract == pytest.approx(np.percentile(
        leave_one_out(lib.title_abstract, mean=on.bar.mean_title_abstract), 5))
    # Reused next time, means and all, though the candidates have changed since.
    _add(conn, "Another candidate about chromatography", doi="10.6/d", abstract="Resins and ligands.")
    again = pf.score_candidates(on_cfg, conn, LIBRARY, None, LATER, FakeFactory())
    assert not again.bar_computed and again.bar.model_version == on.bar.model_version
    assert np.array_equal(again.bar.mean_title_abstract, on.bar.mean_title_abstract)
    assert again.scored == 1
    # Off again: back to the raw bar and its scores; nothing is scored again.
    back = pf.score_candidates(cfg, conn, LIBRARY, None, LATER, FakeFactory())
    assert back.bar.model_version == off.bar.model_version and back.scored == 1
    # The current model follows the config, not whichever bar was computed last.
    assert bars.current_bar(conn).model_version == off.bar.model_version
    assert bars.current_bar(conn, centered=True).model_version == on.bar.model_version


def test_features_are_centered_and_differ_from_raw(tmp_path):
    cfg, conn = _scored_store(tmp_path)
    off = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    on = pf.score_candidates(replace(cfg, discovery_cuts=("centered",)), conn, LIBRARY, None, NOW, FakeFactory())
    raw = {r[0]: json.loads(r[1]) for r in conn.execute("SELECT cand_id, features FROM scores WHERE model_version = ?",
                                                        (off.bar.model_version,))}
    cen = {r[0]: json.loads(r[1]) for r in conn.execute("SELECT cand_id, features FROM scores WHERE model_version = ?",
                                                        (on.bar.model_version,))}
    assert set(raw) == set(cen)
    assert all(cen[c]["a"] < raw[c]["a"] for c in raw)
    assert all(set(cen[c]) == set(raw[c]) for c in raw)


def test_new_library_vectors_mean_new_means_and_a_new_version(tmp_path):
    cfg, conn = _scored_store(tmp_path)
    on_cfg = replace(cfg, discovery_cuts=("centered",))
    first = pf.score_candidates(on_cfg, conn, LIBRARY, None, NOW, FakeFactory())
    grown = LIBRARY + [{"item_key": "LIB00009", "title": "Crystallization of proteins", "abstract": "Seeds.",
                        "doi": "10.5/lib9", "first_author": {"last": "Doe"}}]
    cfg2 = _cfg(tmp_path, grown)
    second = pf.score_candidates(replace(cfg2, discovery_cuts=("centered",)), conn, grown, None, LATER, FakeFactory())
    assert second.bar_computed and second.bar.model_version != first.bar.model_version
    assert not np.array_equal(second.bar.mean_title_abstract, first.bar.mean_title_abstract)


def test_dry_run_with_types_and_primary_topic_on_end_to_end(tmp_path, monkeypatch):
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex}, headers={"api.openalex.org": BUDGET})
    cfg = _setup(tmp_path, monkeypatch, web)
    on = replace(cfg, discovery_cuts=("types", "primary_topic", "centered"))
    monkeypatch.setattr(command, "load_config", lambda: on)
    code, text = _main(["run", "--collect-only", "--feeds", "journal,topic", "--since", "2026-11-14"])
    assert code == 0, text
    lines = text.splitlines()
    assert "Dropped by type: journal 0, topic 0; total 0" in lines
    assert any(ln.startswith("Cuts on: types (removes 0), primary_topic (removes ") for ln in lines)
    assert any(ln.startswith("Model cold-") and "-c" in ln.split()[1] for ln in lines)
    crossref = web.params_of("api.crossref.org")
    assert all(p["filter"].endswith(",type:journal-article") for p in crossref)
    feed = [p for p in web.params_of("api.openalex.org") if "from_publication_date:2026-11-14" in p.get("filter", "")]
    assert feed and all(p["filter"].startswith("primary_topic.id:") and "type:article|book-chapter|letter|preprint|review"
                        in p["filter"] for p in feed)
    assert all(KEY not in u for u, _ in web.requests)
    assert KEY not in text
    log = next((on.data_dir / "logs" / "runs").glob("*.log")).read_text(encoding="utf-8")
    assert KEY not in log
    code, text = _main(["score", "--report"])
    assert code == 0, text
    header = next(ln for ln in text.splitlines() if ln.strip().startswith("stored") and "types" in ln)
    assert header.split() == ["stored", "types", "primary_topic", "centered", "scored", "above", "share"]
    out = io.StringIO()
    assert command.discovery_main(["cuts"], out, FakeFactory()) == 0
    assert "centered: on, removes " in out.getvalue() and KEY not in out.getvalue()
