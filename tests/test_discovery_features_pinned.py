"""Unlabelled scoring keeps its features byte for byte when the learned fit extends features.py:
the stored features of a fixture store, with labels and the centered cut on, against a golden file
written by the code before the change."""

import json
from dataclasses import replace
from pathlib import Path

from zotwise.discovery import prefilter as pf
from zotwise.discovery.store import Candidate, upsert
from zotwise.legacy_names import env_value

from related_fakes import FakeFactory
from test_discovery_prefilter import LIBRARY, NOW, _cfg, _store

GOLDEN = Path(__file__).parent / "fixtures" / "discovery" / "pinned_features.json"
TITLES = ["Protein A capture of antibodies", "Depth filters for harvest", "Ion exchange of charge variants",
          "Nanofiltration of parvovirus", "Lysozyme on charged surfaces", "Resin screening with learning",
          "Tangential flow of plasmid DNA", "Mixed mode polishing", "Affinity ligands for AAV",
          "Single pass diafiltration"]


def _scored(tmp_path, centered: bool):
    cfg = _cfg(tmp_path)
    if centered:
        cfg = replace(cfg, discovery_cuts=("centered",))
    conn = _store(cfg)
    ids = []
    for i, title in enumerate(TITLES):
        abstract = None if i % 3 == 2 else f"Abstract {i} on {title.lower()}."
        ids.append(upsert(conn, Candidate(title, doi=f"10.6/p{i}", abstract=abstract,
                                          abstract_source="crossref" if abstract else None,
                                          authors=({"family": "Lee"},)), "journal" if i % 2 else "topic",
                          "d", "r", NOW))
    # Labels on the first eight, so s_pos and s_neg are active; the last two are scored unlabelled.
    conn.executemany("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?,?,?,?,?)",
                     [(c, "pos" if k < 4 else "neg", 1.0, "tick", "t") for k, c in enumerate(ids[:8])])
    conn.commit()
    # Score the labelled ones first (embeds them), then everything again under a fresh version.
    pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    conn.execute("DELETE FROM scores")
    conn.commit()
    pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    rows = conn.execute("SELECT c.doi, s.features, s.score, s.above_bar FROM scores s JOIN candidates c "
                        "USING (cand_id) ORDER BY c.doi").fetchall()
    return [[r[0], json.loads(r[1]), r[2], r[3]] for r in rows]


def test_unlabelled_scoring_is_unchanged(tmp_path):
    got = {"raw": _scored(tmp_path / "raw", False), "centered": _scored(tmp_path / "centered", True)}
    if env_value("ZOTWISE_WRITE_GOLDEN"):
        GOLDEN.write_text(json.dumps(got, indent=1, sort_keys=True), encoding="utf-8")
    assert got == json.loads(GOLDEN.read_text(encoding="utf-8"))
