"""A small library for the ask tool tests: vault, corpus database, index, snapshot, caches and a PDF.

Built under tmp_path, never under data/. The vault's name has an apostrophe and spaces, as the real one
does, so every Obsidian link the tools build is checked against that encoding.
"""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from zotwise.config import Config
from zotwise.db.schema import DDL
from zotwise.ingest import state as st
from zotwise.preflight import is_mime_wrapped, read_bytes
from zotwise.refs.cache import OPENALEX_NAME, OPENALEX_SCHEMA
from zotwise.refs.client import OPENALEX_API, NetworkError

VAULT_NAME = "Test's Vault"
A, B, C, U = "AAAA1111", "BBBB2222", "CCCC3333", "UUUU9999"   # three extracted papers, one unextracted item
# Unextracted items for `unextracted`: two eligible (E with an abstract, F without), two ineligible (G a book
# without the extract tag, H with no PDF). All four mention arginine, as does extracted A's abstract.
E, F, G, H = "EEEE5555", "FFFF6666", "GGGG7777", "HHHH8888"


def pdf_bytes(pages: List[str]) -> bytes:
    """A minimal valid PDF, one line of text per page, with a correct xref table."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [" + " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
            + f"] /Count {len(pages)} >>",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
                    f"/Contents {5 + 2 * i} 0 R >>")
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    out = b"%PDF-1.4\n"
    offsets = []
    for n, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def mime_wrap(pdf: bytes) -> bytes:
    """The multipart form-data wrapper a PDF saved from a web form carries."""
    return (b"------WebKitFormBoundaryabc123\r\nContent-Disposition: form-data; name=\"file\"; "
            b"filename=\"x.pdf\"\r\nContent-Type: application/pdf\r\n\r\n" + pdf
            + b"\r\n------WebKitFormBoundaryabc123--\r\n")


def _insert(conn: sqlite3.Connection, table: str, row: Dict[str, Any]) -> None:
    cols = ", ".join(f'"{c}"' for c in row)
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def _corpus(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(DDL)
    for key, year, title, study in ((A, 2019, "Ligand patches on invented surfaces", "computational"),
                                    (B, 2015, "Hydrophobic patch binding in mixed mode resins", "experimental"),
                                    (C, 2021, "Solvation of charged ligands", "computational")):
        _insert(conn, "papers", {"item_key": key, "note_path": f"Literature/Extractions/Paper {key}.md",
                                 "title": title, "year": year, "study_type": study,
                                 "core_finding": f"{title}: a hydrophobic patch matters" if key == B else title})
        _insert(conn, "fts", {"item_key": key, "field": "core_finding",
                              "text": "the hydrophobic patch near the ligand" if key == B else title})
    # B has no authors (its label is `Unknown 2015`); A's first author is the one at position 1.
    for key, position, last in ((A, 2, "Zhou"), (A, 1, "Smith"), (C, 1, "Lee")):
        _insert(conn, "authors", {"item_key": key, "position": position, "last_name": last})
    _insert(conn, "concepts", {"concept_key": "capto mmc", "canonical": "Capto MMC", "kinds": '["materials"]',
                               "papers": 2, "hub_path": "Literature/Connections/Concepts/Capto MMC.md"})
    _insert(conn, "concepts", {"concept_key": "solvation", "canonical": "solvation", "kinds": '["topics"]',
                               "papers": 1, "hub_path": "Literature/Connections/Concepts/solvation.md"})
    for key in (A, B):
        _insert(conn, "paper_concepts", {"item_key": key, "concept_key": "capto mmc", "category": "materials",
                                         "name": "Capto MMC resin" if key == B else "Capto MMC"})
    _insert(conn, "citations", {"citing_key": A, "cited_key": B, "in_openalex": 1, "key_citation": 1,
                                "relations": '["method_borrowed"]'})
    _insert(conn, "citations", {"citing_key": C, "cited_key": A, "in_openalex": 1, "key_citation": 0,
                                "relations": "[]"})
    _insert(conn, "citations", {"citing_key": A, "cited_key": None, "doi": "10.1/out", "in_openalex": 0,
                                "key_citation": 1, "relations": '["claim_support"]'})
    _insert(conn, "related", {"item_key": A, "neighbour_key": C, "rank": 1, "similarity": 0.95, "shared_refs": 6,
                              "coupling": 0.3, "shared_concepts": '["capto mmc"]', "signals": '["content", "coupling"]'})
    _insert(conn, "related", {"item_key": A, "neighbour_key": U, "rank": 2, "similarity": None, "shared_refs": 5,
                              "coupling": 0.12, "shared_concepts": "[]", "signals": '["coupling"]'})
    _insert(conn, "concept_summaries", {"concept_key": "capto mmc", "in_library": "Used as the resin [@AAAA1111].",
                                        "explainer": "A multimodal cation exchanger with a hydrophobic ring."})
    _insert(conn, "concept_fts", {"concept_key": "capto mmc", "part": "explainer",
                                  "text": "A multimodal cation exchanger with a hydrophobic ring."})
    conn.executemany("INSERT INTO meta VALUES (?, ?)", [("schema_version", "3"), ("rows.papers", "3")])
    conn.commit()
    conn.close()


def _own_file(att: Dict[str, Any], pdf_path: Path) -> Dict[str, Any]:
    """Each attachment gets its own stored file (the first PDF's bytes plus a comment naming the key, so the
    files differ), and the hash of that file, as the inventory records for every PDF it reads."""
    key = att["attachment_key"]
    path = pdf_path if key == pdf_path.parent.name else pdf_path.parent.parent / key / pdf_path.name
    wrapped = is_mime_wrapped(pdf_path.read_bytes())
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        # The key's comment goes inside the PDF, just before %%EOF (the xref offsets stay right), so a wrapped
        # copy still reads as a PDF of its own; outside the wrapper the repair would refuse or cut it away.
        pdf = read_bytes(pdf_path.read_bytes())
        end = pdf.rindex(b"%%EOF")
        inner = pdf[:end] + f"% {key}\n".encode("ascii") + pdf[end:]
        path.write_bytes(mime_wrap(inner) if wrapped else inner)
    stored = path.read_bytes()
    sha = hashlib.sha256(stored).hexdigest()
    # As the inventory records it: sha256_read is the hash of the bytes a session reads (the repaired PDF when
    # wrapped), which is what the shared-PDF rule compares.
    return {**att, "path": str(path), "sha256": sha, "mime_wrapped": wrapped,
            "sha256_read": hashlib.sha256(read_bytes(stored)).hexdigest()}


def _snapshot(path: Path, pdf_path: Path) -> None:
    def item(key: str, title: str, year: int, doi: str, pdfs: List[Dict[str, Any]], **extra: Any) -> Dict[str, Any]:
        pdfs = [_own_file(p, pdf_path) for p in pdfs]
        return {"item_key": key, "title": title, "year": year, "doi": doi, "attachments": pdfs,
                "item_type": "journalArticle", "tags": [], "first_author": {"last": f"Author{key[0]}"},
                "collections": [], "date_added": "2026-01-05T09:00:00Z", "date_modified": "2026-01-05T09:00:00Z",
                **extra}
    pdf = {"attachment_key": "PDFATT01", "is_pdf": True, "link_mode": "imported_file", "path": str(pdf_path),
           "exists": True}
    items = [item(A, "Ligand patches on invented surfaces", 2019, "10.1/a", [pdf],
                  abstract="Arginine shifts the clusters."),
             item(B, "Hydrophobic patch binding", 2015, "10.1/b", []),
             item(C, "Solvation of charged ligands", 2021, "10.1/c", [{**pdf, "attachment_key": "P1"},
                                                                   {**pdf, "attachment_key": "P2"}]),
             item(U, "An unextracted neighbour", 2012, "10.1/u", []),
             item(E, "Elution of antibodies from Capto MMC", 2020, "10.1/e", [{**pdf, "attachment_key": "PE"}],
                  abstract="Arginine in the elution buffer raises antibody recovery.", tags=["mm"]),
             item(F, "Arginine washes in protein A capture", 2018, "10.1/f", [{**pdf, "attachment_key": "PF"}],
                  tags=["protein A"]),
             item(G, "Arginine handbook", 2010, None, [{**pdf, "attachment_key": "PI"}], item_type="book"),
             item(H, "Arginine without a file", 2011, None, [])]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"collections": [], "items": items}))


def _state(path: Path) -> None:
    """Kept extractions for A (ok), B (ok) and C (model mismatch); U only failed, so it is unextracted."""
    conn = st.connect(path)
    for key, outcome in ((A, "ok"), (B, "ok"), (C, "model_mismatch"), (U, "failed")):
        st.record_extraction(conn, {"run_id": "r1", "item_key": key, "skill_version": "0.6.1", "json_path": None,
                                    "models_served": [], "model_mismatch": int(outcome == "model_mismatch"),
                                    "outcome": outcome})
    conn.close()


def _openalex(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(OPENALEX_SCHEMA)
    rows = [(A, "10.1/a", "WA", ["WB", "W1", "W2", "W3", "WLIB"]), (B, "10.1/b", "WB", ["W1", "W2"]),
            (C, "10.1/c", "WC", ["W1"]), (U, "10.1/u", "WU", [])]
    for key, doi, wid, refs in rows:
        conn.execute("INSERT INTO works (item_key, doi, work_id, referenced_works, has_list, fetched_at) "
                     "VALUES (?,?,?,?,?,?)", (key, doi, wid, json.dumps(refs), int(bool(refs)), "2026-10-01T00:00:00"))
    conn.commit()
    conn.close()


def build(tmp_path: Path, mime_wrapped: bool = False) -> Config:
    vault = tmp_path / VAULT_NAME
    data = tmp_path / "data"
    notes = vault / "Literature" / "Extractions"
    hubs = vault / "Literature" / "Connections" / "Concepts"
    notes.mkdir(parents=True)
    hubs.mkdir(parents=True)
    for key in (A, B, C):
        (notes / f"Paper {key}.md").write_text(f"---\nzotero_key: {key}\n---\n# Paper {key}\n")
    (hubs / "Capto MMC.md").write_text("---\ntype: paper-concept\n---\n# Capto MMC\n\nThe hub.\n")
    (data / "index").mkdir(parents=True)
    (data / "index" / "concepts.yaml").write_text(
        "- canonical: Capto MMC\n  slug: capto-mmc\n  aliases: [Capto MMC resin, CaptoMMC]\n  kinds: [materials]\n"
        "  papers: 2\n- canonical: solvation\n  slug: solvation\n  aliases: []\n  kinds: [topics]\n  papers: 1\n")
    _corpus(data / "corpus.sqlite")
    storage = tmp_path / "Zotero" / "storage" / "PDFATT01"
    storage.mkdir(parents=True)
    raw = pdf_bytes(["First page text", "Second page text", "Third page text"])
    (storage / "paper.pdf").write_bytes(mime_wrap(raw) if mime_wrapped else raw)
    _snapshot(data / "zotero" / "inventory.json", storage / "paper.pdf")
    _openalex(data / "refs" / OPENALEX_NAME)
    _state(data / "state.sqlite")
    return Config(vault_root=vault, data_dir=data)


class FakeWorks:
    """OpenAlex's works endpoint filtered by id. `works`: short id -> (title, year, DOI). An id absent is
    one OpenAlex does not return."""

    def __init__(self, works: Optional[Dict[str, tuple]] = None) -> None:
        self.works = works or {}
        self.calls: List[Dict[str, str]] = []
        self.down = False

    def get(self, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        assert url == f"{OPENALEX_API}/works"
        self.calls.append(dict(params))
        if self.down:
            raise NetworkError("HTTP 503 from openalex")
        ids = params["filter"][len("openalex:"):].split("|")
        return {"results": [{"id": f"https://openalex.org/{i}", "display_name": self.works[i][0],
                             "publication_year": self.works[i][1],
                             "doi": f"https://doi.org/{self.works[i][2]}" if self.works[i][2] else None}
                            for i in ids if i in self.works]}
