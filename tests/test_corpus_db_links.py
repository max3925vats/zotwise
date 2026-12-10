"""The corpus database's concept_links and concept_cooccurrence."""

import json
import sqlite3
from pathlib import Path
from typing import Any, List

from zotwise.config import Config
from zotwise.db.build import build_database
from zotwise.render.corpus import newest_per_key
from zotwise.render.passes import pass_a

from test_corpus_db import OLD, SNAPSHOT, _put

CONCEPTS = {
    "AAAA0001": {"topics": ["multimodal chromatography", "mixed-mode chromatography"], "targets": ["Fab fragment"],
                 "methods": ["multimodal cation-exchange chromatography"]},
    "BBBB0002": {"topics": ["mixed-mode chromatography"], "targets": ["Fab fragment", "Fc fragment"]},
}
MERGES = ("- absorb_into: multimodal chromatography\n  absorb: [mixed-mode chromatography]\n"
          "- broader: mixed-mode chromatography\n  narrower: [multimodal cation-exchange chromatography, nowhere]\n"
          "  decided_by: pass2-20261016T010203Z\n  confidence: high\n"
          "- relate: [Fab fragment, Fc fragment]\n  decided_by: owner\n  confidence: medium\n")


def _build(tmp: Path, merges: str) -> Config:
    cfg = Config(vault_root=tmp / "vault", data_dir=tmp / "data")
    for key, concepts in CONCEPTS.items():
        record = json.loads(json.dumps(OLD))
        record["concepts"] = concepts
        _put(cfg, "0.5.2", key, record)
    cfg.merges_path.write_text(merges)
    paths = newest_per_key(cfg.out_dir)
    pass_a(paths, cfg.index_dir, cfg.merges_path, SNAPSHOT)
    result = build_database(cfg, SNAPSHOT, paths, cfg.index_dir, None, "f")
    assert result.ok, result.reason
    return cfg


def _rows(cfg: Config, sql: str) -> List[Any]:
    conn = sqlite3.connect(cfg.corpus_db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_concept_links_carry_type_and_provenance_as_pass_a_applied_them(tmp_path):
    cfg = _build(tmp_path, MERGES)
    rows = _rows(cfg, "SELECT from_key, to_key, type, decided_by, confidence FROM concept_links ORDER BY 3, 1")
    assert rows == [
        # Through the absorbed name to its target; the name matching nothing is skipped, as pass A skips it.
        ("multimodal cation exchange chromatography", "multimodal chromatography", "broader",
         "pass2-20261016T010203Z", "high"),
        ("fab fragment", "fc fragment", "related", "owner", "medium"),
        ("fc fragment", "fab fragment", "related", "owner", "medium"),
    ]
    keys = {r[0] for r in _rows(cfg, "SELECT concept_key FROM concepts")}
    assert all(r[0] in keys and r[1] in keys for r in rows)


def test_no_merges_no_links(tmp_path):
    assert _rows(_build(tmp_path, ""), "SELECT count(*) FROM concept_links") == [(0,)]


def test_cooccurrence_counts_shared_papers_after_merges(tmp_path):
    cfg = _build(tmp_path, MERGES)
    rows = dict(((a, b), n) for a, b, n in _rows(cfg, "SELECT key_a, key_b, shared FROM concept_cooccurrence"))
    # mixed-mode folded into multimodal chromatography, so that concept is in both papers.
    assert rows[("fab fragment", "multimodal chromatography")] == 2
    assert rows[("fab fragment", "fc fragment")] == 1
    assert rows[("fab fragment", "multimodal cation exchange chromatography")] == 1
    assert all(a < b for a, b in rows)
    assert ("fc fragment", "multimodal cation exchange chromatography") not in rows     # no shared paper
