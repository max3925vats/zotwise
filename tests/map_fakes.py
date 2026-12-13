"""A small synthetic corpus database for the concept map tests: three clusters of hubs that share papers inside
the cluster, a broader link across two of them, a few sparse hubs and a loner."""

import sqlite3
from itertools import combinations
from pathlib import Path
from typing import Dict, List

# cluster name -> hubs; each hub in a cluster is carried by the cluster's papers.
CLUSTERS: Dict[str, List[str]] = {
    "chrom": ["ion exchange", "capto mmc", "multimodal", "salt gradient", "resin"],
    "md": ["molecular dynamics", "umbrella sampling", "free energy", "water model", "force field"],
    "mab": ["monoclonal antibody", "aggregation", "formulation", "viscosity", "developability"],
}
SPARSE = ["sparse resin thing", "sparse water thing"]


def paper_sets() -> Dict[str, List[str]]:
    """Concept key -> item keys carrying it."""
    out: Dict[str, List[str]] = {}
    for c, hubs in CLUSTERS.items():
        papers = [f"{c.upper()}{i:02d}" for i in range(8)]
        for j, h in enumerate(hubs):
            # Each hub has 5 of the cluster's 8 papers, shifted, so hubs overlap strongly inside the cluster.
            out[h] = [papers[(j + k) % 8] for k in range(5)]
    out["sparse resin thing"] = ["CHROM00"]
    out["sparse water thing"] = ["MD00", "MD01"]
    out["lonely hub"] = ["LONE01", "LONE02", "LONE03"]
    return out


def make_db(path: Path, broader: bool = True) -> Path:
    sets = paper_sets()
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE concepts (concept_key TEXT PRIMARY KEY, canonical TEXT, kinds TEXT, papers INTEGER, hub_path TEXT);
        CREATE TABLE paper_concepts (item_key TEXT, concept_key TEXT, category TEXT, name TEXT, used_as TEXT);
        CREATE TABLE concept_links (from_key TEXT, to_key TEXT, type TEXT, decided_by TEXT, confidence TEXT);
        CREATE TABLE concept_cooccurrence (key_a TEXT, key_b TEXT, shared INTEGER);
        CREATE TABLE concept_summaries (concept_key TEXT PRIMARY KEY, in_library TEXT);
    """)
    for k, items in sets.items():
        folder = "Concepts" if len(items) >= 3 else "Concepts/Sparse"
        conn.execute("INSERT INTO concepts VALUES (?,?,?,?,?)",
                     (k, k.title(), "[]", len(items), f"Literature/Connections/{folder}/{k.title()}.md"))
        conn.executemany("INSERT INTO paper_concepts VALUES (?,?,?,?,?)", [(i, k, "methods", k, "") for i in items])
        conn.execute("INSERT INTO concept_summaries VALUES (?,?)",
                     (k, f"These papers use {k} a lot [@{items[0]}]. A second sentence."))
    for a, b in combinations(sorted(sets), 2):
        n = len(set(sets[a]) & set(sets[b]))
        if n:
            conn.execute("INSERT INTO concept_cooccurrence VALUES (?,?,?)", (a, b, n))
    if broader:
        # "free energy" is a kind of "resin" here only to test that the link wins over the shared papers.
        conn.execute("INSERT INTO concept_links VALUES ('free energy', 'resin', 'broader', 'owner', 'high')")
    conn.commit()
    conn.close()
    return path
