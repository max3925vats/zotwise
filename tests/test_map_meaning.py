"""The map's second placement pass, by meaning: a hub the paper-share rule leaves unplaced joins the group whose
cached Related vectors it is closest to, above a bar and clear of the runner-up, or stays unplaced. Small hand-made
vectors; no embedding model anywhere."""

from dataclasses import replace
from typing import Dict, List

import numpy as np
import pytest

from map_fakes import make_db, paper_sets
from zotwise.conceptmap import store
from zotwise.conceptmap.grouping import group_hubs
from zotwise.conceptmap.inputs import read_inputs
from zotwise.conceptmap.meaning import (MARGIN, MEANING, NO_MODEL, PAPERS, Meaning, PaperVectors, calibrated,
                                        calibration_bars, curve, dry_run_lines, judge, leave_one_out,
                                        place_by_meaning)
from zotwise.conceptmap.model import USER, ConceptMap
from zotwise.conceptmap.place import fold_in, place_new


@pytest.fixture
def inputs(tmp_path):
    return read_inputs(make_db(tmp_path / "corpus.sqlite"), 3)


def unit(*xs: float) -> np.ndarray:
    v = np.array(xs, dtype=float)
    return v / np.linalg.norm(v)


# Each cluster's papers point one way; the loner's three papers lean towards the chromatography cluster.
AXIS = {"CHROM": unit(1, 0, 0, 0), "MD": unit(0, 1, 0, 0), "MAB": unit(0, 0, 1, 0)}


def cluster_vectors(lone: np.ndarray) -> Dict[str, np.ndarray]:
    out: Dict[str, np.ndarray] = {}
    for items in paper_sets().values():
        for i in items:
            prefix = i.rstrip("0123456789")
            out[i] = lone if prefix == "LONE" else AXIS[prefix]
    return out


def built(inputs) -> ConceptMap:
    return fold_in(None, group_hubs(inputs), inputs)[0]


def group_of(cmap: ConceptMap, key: str) -> List[str]:
    return [gid for gid, keys in cmap.members().items() if key in keys]


def meaning(vectors: Dict[str, np.ndarray], bar: float = 0.5, calls: List[int] = None) -> Meaning:
    def load() -> PaperVectors:
        if calls is not None:
            calls.append(1)
        return PaperVectors(vectors)
    return Meaning(bar, load)


# The rule on its own

GROUPS = {"g-a": unit(1, 0, 0), "g-b": unit(0, 1, 0), "g-c": unit(0, 0, 1)}


def test_the_best_group_wins_above_the_bar_and_clear_of_the_runner_up():
    j = judge(unit(1, 0.2, 0), GROUPS, GROUPS)
    assert j.best == "g-a" and j.runner_up == "g-b"
    assert j.similarity == pytest.approx(0.981, abs=1e-3)
    assert j.passes(0.9)


def test_below_the_bar_the_hub_stays_unplaced():
    assert not judge(unit(1, 0.9, 0.9), GROUPS, GROUPS).passes(0.9)


def test_a_margin_under_the_constant_leaves_the_hub_unplaced():
    # Nearly halfway between g-a and g-b: similar to both, clear of neither.
    j = judge(unit(1, 0.99, 0), GROUPS, GROUPS)
    assert j.similarity - (j.runner_up_similarity or 0) < MARGIN
    assert not j.passes(0.0)


def test_a_group_that_excludes_the_hub_is_never_its_target(inputs):
    cmap = built(inputs)
    lone = unit(1, 0.05, 0, 0)
    members = {gid: set(keys) for gid, keys in cmap.members().items()}
    chrom = group_of(cmap, "ion exchange")[0]
    placed, _ = place_by_meaning(members, {chrom: {"lonely hub"}}, ["lonely hub"], inputs, cluster_vectors(lone), 0.0)
    # Its nearest group shut it out, so it goes to the next one, or nowhere: never back to the group excluding it.
    assert all(p.group != chrom for p in placed)


def test_a_user_group_is_a_valid_target(inputs):
    cmap = built(inputs)
    chrom = group_of(cmap, "ion exchange")[0]
    mine = replace(cmap, groups=tuple(replace(g, decided_by=USER, name="Mine", area="methods") if g.id == chrom
                                      else g for g in cmap.groups))
    res = place_new(mine, inputs, 0.4, meaning(cluster_vectors(unit(1, 0.05, 0, 0))))
    assert res.cmap.hubs["lonely hub"] == (chrom,)
    assert res.cmap.group(chrom).decided_by == USER and res.cmap.group(chrom).name == "Mine"


def test_order_never_matters(inputs):
    cmap = built(inputs)
    members = {gid: set(keys) for gid, keys in cmap.members().items()}
    # Take three hubs out; each is judged against the map without all three, whatever order they come in.
    out = ["viscosity", "resin", "free energy"]
    less = {g: ks - set(out) for g, ks in members.items()}
    vecs = cluster_vectors(unit(1, 0, 0, 0))
    a = place_by_meaning(less, {}, out, inputs, vecs, 0.5)
    b = place_by_meaning(dict(reversed(list(less.items()))), {}, list(reversed(out)), inputs, vecs, 0.5)
    assert a == b and len(a[0]) == 3


# Inside the render's placement

def test_the_share_rule_first_then_meaning_for_what_it_leaves(inputs):
    cmap = built(inputs)
    assert "lonely hub" in cmap.unplaced
    hubs = {k: v for k, v in cmap.hubs.items() if k != "viscosity"}
    res = place_new(replace(cmap, hubs=hubs), inputs, 0.4, meaning(cluster_vectors(unit(1, 0.05, 0, 0))))
    chrom = group_of(cmap, "ion exchange")[0]
    # Viscosity shares papers with its cluster and is placed by papers; the loner shares none and goes by meaning.
    assert res.cmap.placed_by == {"viscosity": PAPERS, "lonely hub": MEANING}
    assert res.cmap.hubs["lonely hub"] == (chrom,)
    assert [p.key for p in res.by_meaning] == ["lonely hub"] and res.by_meaning[0].group == chrom
    assert set(res.placed) == {"viscosity", "lonely hub"} and res.unplaced == ()
    # Groups, names, areas, descriptions and pins untouched; no group made.
    assert res.cmap.groups == cmap.groups


def test_a_poor_fit_stays_unplaced(inputs):
    cmap = built(inputs)
    # About something no group is about.
    res = place_new(cmap, inputs, 0.4, meaning(cluster_vectors(unit(0, 0, 0, 1))))
    assert res.unplaced == ("lonely hub",) and res.by_meaning == () and "lonely hub" not in res.cmap.placed_by


def test_without_a_model_the_pass_is_skipped_with_one_line(inputs):
    cmap = built(inputs)
    res = place_new(cmap, inputs, 0.4, Meaning(0.5, lambda: PaperVectors({}, NO_MODEL)))
    assert res.unplaced == ("lonely hub",) and res.notes == (NO_MODEL,)


def test_a_hub_without_cached_vectors_is_skipped_and_the_line_says_how_to_fill_them(inputs):
    cmap = built(inputs)
    vecs = {k: v for k, v in cluster_vectors(unit(1, 0, 0, 0)).items() if not k.startswith("LONE")}
    res = place_new(cmap, inputs, 0.4, meaning(vecs))
    assert res.unplaced == ("lonely hub",) and res.no_vectors == ("lonely hub",)
    assert len(res.notes) == 1 and "zotwise all" in res.notes[0]


def test_nothing_left_unplaced_reads_no_vectors(inputs):
    cmap = built(inputs)
    calls: List[int] = []
    groups = cmap.groups
    first = groups[0].id
    # Pin the loner, so the share rule leaves nothing for the second pass.
    pinned = replace(cmap, groups=(replace(groups[0], pinned=("lonely hub",)), *groups[1:]))
    res = place_new(pinned, inputs, 0.4, meaning(cluster_vectors(unit(1, 0, 0, 0)), calls=calls))
    assert calls == [] and res.unplaced == () and "lonely hub" in res.cmap.members()[first]


def test_without_the_meaning_argument_placement_is_as_before(inputs):
    cmap = built(inputs)
    res = place_new(cmap, inputs, 0.4)
    assert res.unplaced == ("lonely hub",) and res.by_meaning == () and res.notes == ()


# The map file

def test_placed_by_round_trips_and_an_old_map_still_loads(inputs, tmp_path):
    cmap = built(inputs)
    res = place_new(cmap, inputs, 0.4, meaning(cluster_vectors(unit(1, 0.05, 0, 0))))
    path = tmp_path / "concept_map.yaml"
    store.save(path, res.cmap)
    text = path.read_text()
    assert "placed_by:" in text and "lonely hub: meaning" in text
    assert store.load(path).placed_by == {"lonely hub": MEANING}
    # A map written before placed_by existed has no such key and loads with none.
    old = tmp_path / "old.yaml"
    store.save(old, cmap)
    assert "placed_by" not in old.read_text()
    assert store.load(old).placed_by == {}


def test_a_bad_placed_by_value_is_refused_with_its_line(tmp_path, inputs):
    path = tmp_path / "concept_map.yaml"
    store.save(path, built(inputs))
    path.write_text(path.read_text() + "placed_by:\n  resin: guess\n")
    with pytest.raises(store.MapError, match="placed_by"):
        store.load(path)


def test_a_hub_that_leaves_the_map_leaves_placed_by(inputs):
    cmap = built(inputs)
    res = place_new(cmap, inputs, 0.4, meaning(cluster_vectors(unit(1, 0.05, 0, 0))))
    # The hub falls below the main threshold: its placement is dropped and so is how it was placed.
    smaller = replace(inputs, min_papers=4)
    again = place_new(res.cmap, smaller, 0.4)
    assert "lonely hub" in again.dropped and again.cmap.placed_by == {}


def test_a_regroup_forgets_how_hubs_were_placed(inputs):
    res = place_new(built(inputs), inputs, 0.4, meaning(cluster_vectors(unit(1, 0.05, 0, 0))))
    folded, _ = fold_in(res.cmap, group_hubs(inputs), inputs)
    assert folded.placed_by == {}


# What is shown

def test_dry_run_lines_name_the_group_the_similarity_and_the_runner_up(inputs):
    cmap = built(inputs)
    res = place_new(cmap, inputs, 0.4, meaning(cluster_vectors(unit(1, 0.05, 0, 0))))
    names = {g.id: g.id for g in cmap.groups}
    chrom = group_of(cmap, "ion exchange")[0]
    names[chrom] = "Chromatography resins"
    lines = dry_run_lines(res.by_meaning, {"lonely hub": "Lonely Hub"}, names)
    assert len(lines) == 1
    assert lines[0].startswith("  Lonely Hub -> Chromatography resins (similarity 0.98")
    assert "runner-up g-" in lines[0]


# Calibration

def test_leave_one_out_puts_clustered_hubs_back_and_the_curve_picks_the_lowest_bar(tmp_path):
    # No broader link here: it would put an MD hub in the chromatography group, against its vectors.
    inputs = read_inputs(make_db(tmp_path / "plain.sqlite", broader=False), 3)
    cmap = built(inputs)
    members = {gid: keys for gid, keys in cmap.members().items()}
    judged = leave_one_out(members, inputs, cluster_vectors(unit(1, 0, 0, 0)))
    assert len(judged) == sum(len(k) for k in members.values())
    points = curve(judged, calibration_bars())
    assert points[0].bar == 0.30 and points[-1].bar == 0.95 and len(points) == 66
    # Every hub points exactly along its cluster's axis: all come back at every bar up to 1.
    assert all(p.back == p.total for p in points)
    assert calibrated(points) == 0.30


def test_calibrated_is_the_lowest_bar_reaching_the_target():
    from zotwise.conceptmap.meaning import CurvePoint
    points = [CurvePoint(0.30, 8, 2, 0), CurvePoint(0.31, 19, 1, 0), CurvePoint(0.32, 9, 0, 11),
              CurvePoint(0.33, 0, 0, 20)]
    assert calibrated(points) == 0.31
    assert calibrated([CurvePoint(0.5, 1, 1, 0)]) is None


# The render path, end to end on a real ingest: vectors come from the cache, never from a model

def test_the_render_places_by_meaning_from_the_cache_and_never_loads_a_model(tmp_path, monkeypatch):
    import dataclasses
    import io
    import sys

    from zotwise.conceptmap import step as map_step
    from zotwise.conceptmap.place import fold_in as fold
    from zotwise.ingest.driver import Options, run_ingest
    from zotwise.refs.run import Clients
    from zotwise.related import embeddings

    from ingest_fakes import FakeExtractor, FakeZotero, config
    from refs_fakes import FakeCrossref, FakeOpenAlex
    from related_fakes import FAKE_MODEL, FAKE_REVISION, FakeFactory

    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    for key, added in (("KAAA", "2020-01-01"), ("KBBB", "2021-01-01"), ("KCCC", "2022-01-01")):
        z.item(key, added=added)
    cfg = dataclasses.replace(config(tmp_path), embedding_model=FAKE_MODEL, embedding_revision=FAKE_REVISION)
    factory = FakeFactory()
    run_ingest(cfg, Options(limit=3), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
               refs_clients=Clients(FakeCrossref(), FakeOpenAlex()), embedder=factory)
    assert factory.loads, "the ingest embeds the profiles once"
    inputs = read_inputs(cfg.corpus_db_path, cfg.summary_min_papers)
    cmap = fold(None, group_hubs(inputs), inputs)[0]
    assert cmap.groups, "the fixture's hubs make at least one group"
    # Take one placed hub out, and set the share bar out of reach, so only the second pass can place it.
    key = sorted(cmap.hubs)[0]
    store.save(cfg.map_path, replace(cmap, hubs={k: v for k, v in cmap.hubs.items() if k != key}))
    cfg = dataclasses.replace(cfg, map_place_min_share=1.01, map_place_min_similarity=0.5)

    def refuse(*a, **k):
        raise AssertionError("a render must never load an embedding model")
    monkeypatch.setattr(embeddings, "load_embedder", refuse)
    monkeypatch.setattr(embeddings, "load_candidate", refuse)
    monkeypatch.setattr(embeddings, "download", refuse)
    heavy = ("torch", "transformers", "sentence_transformers", "adapters")
    before = {m for m in heavy if m in sys.modules}
    loads = len(factory.loads)

    got = map_step.prepare(cfg)

    assert key in got.by_meaning and key in got.placed
    assert store.load(cfg.map_path).placed_by[key] == MEANING
    assert len(factory.loads) == loads
    assert {m for m in heavy if m in sys.modules} == before
    assert f"({len(got.by_meaning)} by meaning)" in got.line()


def test_the_render_without_a_model_skips_the_pass_with_one_warning(tmp_path, caplog, inputs):
    import logging

    from zotwise.conceptmap import step as map_step
    from zotwise.config import Config

    cfg = Config(vault_root=tmp_path / "v", data_dir=tmp_path / "d")
    cfg.data_dir.mkdir()
    make_db(cfg.corpus_db_path)
    store.save(cfg.map_path, built(inputs))
    with caplog.at_level(logging.WARNING):
        got = map_step.prepare(cfg, dry_run=True)
    assert got.unplaced == ["lonely hub"] and got.by_meaning == []
    assert [m for m in caplog.messages if "by meaning" in m] == [NO_MODEL]


def test_a_hub_excluded_by_hand_from_its_meaning_group_loses_how_it_was_placed(inputs):
    res = place_new(built(inputs), inputs, 0.4, meaning(cluster_vectors(unit(1, 0.05, 0, 0))))
    gid = res.cmap.hubs["lonely hub"][0]
    groups = tuple(replace(g, excluded=("lonely hub",)) if g.id == gid else g for g in res.cmap.groups)
    # Without vectors now, it stays unplaced; its old placed_by must not count it as placed by meaning.
    again = place_new(replace(res.cmap, groups=groups), inputs, 0.4)
    assert "lonely hub" in again.unplaced and "lonely hub" not in again.cmap.placed_by


def test_keys_that_meet_in_a_merge_drop_how_either_was_placed(inputs):
    from zotwise.conceptmap.place import follow_keys
    res = place_new(built(inputs), inputs, 0.4, meaning(cluster_vectors(unit(1, 0.05, 0, 0))))
    hubs = dict(res.cmap.hubs)
    hubs["old lonely name"] = hubs["lonely hub"]
    cmap = replace(res.cmap, hubs=hubs, placed_by={"old lonely name": MEANING})
    assert follow_keys(cmap, inputs, {"old lonely name": "lonely hub"}).placed_by == {}
    # A plain rename keeps it.
    one = replace(res.cmap, hubs={("old lonely name" if k == "lonely hub" else k): v for k, v in res.cmap.hubs.items()},
                  placed_by={"old lonely name": MEANING})
    assert follow_keys(one, inputs, {"old lonely name": "lonely hub"}).placed_by == {"lonely hub": MEANING}


def test_an_unreadable_cache_skips_the_pass_and_keeps_the_render(tmp_path, inputs):
    import dataclasses

    from zotwise.conceptmap import step as map_step
    from zotwise.config import Config
    from conftest import zotero_item

    cfg = dataclasses.replace(Config(vault_root=tmp_path / "v", data_dir=tmp_path / "d"),
                              embedding_model="fake/letters", embedding_revision="0" * 40)
    (cfg.zotero_out_dir).mkdir(parents=True)
    import json
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps(
        {"items": [zotero_item("KAAA", "A title", [("A", "B")], 2020)], "collections": []}))
    cfg.embeddings_path.parent.mkdir(parents=True)
    cfg.embeddings_path.write_bytes(b"not a database at all, just bytes" * 10)
    got = map_step.paper_vectors(cfg)
    assert got.vectors == {} and "DatabaseError" in got.skipped, got.skipped


def test_map_status_counts_the_hubs_placed_by_meaning(tmp_path, inputs):
    from zotwise.conceptmap.status import counts, status_lines
    from zotwise.config import Config

    cfg = Config(vault_root=tmp_path / "v", data_dir=tmp_path)
    store.save(cfg.map_path, built(inputs))
    assert counts(cfg)["by_meaning"] == 0
    res = place_new(built(inputs), inputs, 0.4, meaning(cluster_vectors(unit(1, 0.05, 0, 0))))
    store.save(cfg.map_path, res.cmap)
    assert counts(cfg)["by_meaning"] == 1 and counts(cfg)["unplaced"] == 0
    assert "(1 by meaning)" in status_lines(cfg)[0]
