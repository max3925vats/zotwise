"""`zotwise ask bench paperqa index [--dry-run]`: PaperQA2's index of the extracted papers, text only.

The papers are the corpus `papers` table, the set ask-library's tools answer from. Each one's Zotero PDF is found
and repaired as `pdf_pages` does it: a symlink to the Zotero file when it needs no repair, a repaired copy when
it is MIME-wrapped. Zotero storage is only read. A paper with no single readable PDF is listed and left out.
The manifest gives PaperQA2 every paper's title, authors, venue, year and DOI, keyed by item key, so it looks
nothing up and asks no model for a citation; text only, so no figure is described by a model; embeddings from
the local bge-base model. The build takes the library lock (it reads the corpus and Zotero storage) and never
runs in the weekly run's window. Each corpus build gets its own index; the same corpus and settings reuse it.
"""

import csv
import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, TextIO, Tuple

from ...config import Config
from ...console import alert, say
from ...ingest.extract import utc_iso
from ...ingest.queue import file_pdfs
from ...lock import LIBRARY, LockHeld, held_by, lock_path, locks
from ...exit_codes import EXIT_LOCK
from ...preflight import PreflightError, read_bytes
from ..common import Refusal, connect_ro, snapshot
from ..eval_run import WINDOW, corpus_build, in_weekly_window
from .common import (EMBEDDING_MODEL, EMBEDDING_REVISION, INDEX_SETTINGS, BenchError, Runner, base_job,
                     embedding_snapshot, home, index_dir, index_record_path, manifest_path, paper_dir,
                     pinned_paperqa, read_result, runner_env, settings_hash, start_runner)

MANIFEST_FIELDS = ("file_location", "docname", "key", "title", "authors", "journal", "year", "doi")


@dataclass(frozen=True)
class Paper:
    key: str
    source: str
    title: str
    authors: Tuple[str, ...]
    venue: str
    year: Optional[int]
    doi: str


@dataclass
class IndexPlan:
    built_at: Optional[str]
    schema: Optional[str]
    hash: str
    index_name: str
    papers: List[Paper] = field(default_factory=list)
    left_out: List[Tuple[str, str]] = field(default_factory=list)    # (item key, why)


def index_name(hash_: str, built_at: Optional[str]) -> str:
    """One index per settings hash and corpus build: a changed corpus builds a new one, so a paper removed from
    the corpus is never left behind in it."""
    stamp = "".join(ch for ch in (built_at or "unknown") if ch.isdigit())[:14]
    return f"pqa_{hash_[:12]}_{stamp}"


def plan_index(cfg: Config) -> IndexPlan:
    """The papers to index, each with its one Zotero PDF, and the ones left out.

    Raises:
        Refusal: When the corpus database is missing.
    """
    build = corpus_build(cfg)
    h = settings_hash()
    plan = IndexPlan(build["built_at"], build["schema_version"], h, index_name(h, build["built_at"]))
    snap = snapshot(cfg)
    conn = connect_ro(cfg.corpus_db_path)
    try:
        rows = conn.execute("SELECT item_key, title, year, venue, doi FROM papers ORDER BY item_key").fetchall()
        authors: Dict[str, List[str]] = {}
        for a in conn.execute("SELECT item_key, last_name, first_name FROM authors ORDER BY item_key, position"):
            name = ", ".join(x for x in (a["last_name"], a["first_name"]) if x)
            if name:
                authors.setdefault(a["item_key"], []).append(name)
    finally:
        conn.close()
    for r in rows:
        key = r["item_key"]
        item = snap.get(key)
        pdfs = [a for a in file_pdfs(item) if a.get("path")] if item else []
        why = ("not in the Zotero snapshot" if item is None else "no PDF file in Zotero" if not pdfs
               else f"{len(pdfs)} PDFs, of which ingest reads none" if len(pdfs) > 1
               else "PDF missing on disk" if not Path(pdfs[0]["path"]).is_file() else None)
        if why:
            plan.left_out.append((key, why))
            continue
        plan.papers.append(Paper(key, pdfs[0]["path"], r["title"] or "", tuple(authors.get(key, ())),
                                 r["venue"] or "", r["year"], r["doi"] or ""))
    return plan


def place_pdf(paper: Paper, folder: Path) -> Optional[str]:
    """`<folder>/<KEY>.pdf`: a symlink to the Zotero file, or a repaired copy when it is MIME-wrapped (the Zotero
    file is only read). An earlier link or copy of the same paper is replaced, so a PDF changed in Zotero is
    followed. Returns why the paper is left out, or None."""
    target = folder / f"{paper.key}.pdf"
    try:
        data = Path(paper.source).read_bytes()
    except OSError as exc:
        return f"PDF unreadable: {type(exc).__name__}"
    try:
        repaired = read_bytes(data)
    except PreflightError as exc:
        return f"PDF could not be repaired: {exc}"
    if target.is_symlink() or target.exists():
        target.unlink()
    if repaired is data:
        target.symlink_to(paper.source)
    else:
        target.write_bytes(repaired)
    return None


def write_manifest(path: Path, papers: List[Paper]) -> None:
    """PaperQA2's manifest: one row per paper, keyed by `<KEY>.pdf`, the item key as the document's name so
    every context it returns carries the key. Authors as a list literal, the form PaperQA2 parses."""
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=MANIFEST_FIELDS)
        w.writeheader()
        for p in papers:
            w.writerow({"file_location": f"{p.key}.pdf", "docname": p.key, "key": p.key, "title": p.title,
                        "authors": json.dumps(list(p.authors), ensure_ascii=False), "journal": p.venue,
                        "year": p.year if p.year is not None else "", "doi": p.doi})


def read_index_record(cfg: Config) -> Optional[Dict[str, object]]:
    try:
        data = json.loads(index_record_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def current(cfg: Config, plan: IndexPlan) -> bool:
    """The recorded index is this corpus build under these settings, so it is reused."""
    rec = read_index_record(cfg)
    return bool(rec and rec.get("index_name") == plan.index_name and rec.get("settings_hash") == plan.hash
                and (index_dir(cfg) / plan.index_name).is_dir())


def dry_run(cfg: Config, plan: IndexPlan, out: TextIO, now: datetime) -> int:
    say("DRY RUN: PaperQA2 index; nothing built, no lock taken.", out)
    say(f"Papers: {len(plan.papers)} of {len(plan.papers) + len(plan.left_out)} extracted papers "
        f"(corpus built {plan.built_at}, schema {plan.schema})", out)
    for key, why in plan.left_out:
        say(f"  left out {key}: {why}", out)
    say(f"Settings: {json.dumps(INDEX_SETTINGS, sort_keys=True)}; embeddings {EMBEDDING_MODEL} at "
        f"{EMBEDDING_REVISION[:12]}, local; {pinned_paperqa()}; hash {plan.hash[:12]}", out)
    snap = embedding_snapshot()
    say("Embedding model: " + (f"cached at {snap}" if snap else "NOT cached: a real build refuses"), out)
    say(f"Folders: PDFs {paper_dir(cfg)}, index {index_dir(cfg) / plan.index_name}, manifest {manifest_path(cfg)}",
        out)
    say("Index: " + ("current, a build would reuse it" if current(cfg, plan) else "would be built"), out)
    holder = held_by(lock_path(cfg.data_dir, LIBRARY))
    say(f"Library lock: {'held by ' + holder if holder else 'free'}", out)
    if in_weekly_window(now):
        say(f"Now inside {WINDOW.split(' is ')[0]}: a real build would not start", out)
    return 0


def run_index(cfg: Config, out: TextIO, dry: bool = False, run: Optional[Runner] = None,
              now: Callable[[], datetime] = datetime.now) -> int:
    try:
        plan = plan_index(cfg)
    except Refusal as exc:
        alert(str(exc), out)
        return 1
    if dry:
        return dry_run(cfg, plan, out, now())
    if in_weekly_window(now()):
        alert(f"not started: {WINDOW}", out)
        return 1
    try:
        with locks(cfg.data_dir, (LIBRARY,), "ask bench paperqa index", lambda m: say(m, out)):
            return _build(cfg, plan, out, run)
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK
    except BenchError as exc:
        alert(str(exc), out)
        return 1


def _build(cfg: Config, plan: IndexPlan, out: TextIO, run: Optional[Runner]) -> int:
    if current(cfg, plan):
        say(f"Index {plan.index_name} is current (corpus built {plan.built_at}): reused, nothing built.", out)
        return 0
    embedding = embedding_snapshot()
    if embedding is None:
        raise BenchError(f"{EMBEDDING_MODEL} at {EMBEDDING_REVISION[:12]} is not in the Hugging Face cache; the "
                         "index runs with the network blocked, so download it first (the related-papers "
                         "embedding step does)")
    started = time.monotonic()
    for folder in (paper_dir(cfg), index_dir(cfg)):
        folder.mkdir(parents=True, exist_ok=True)
    placed: List[Paper] = []
    left_out = list(plan.left_out)
    for p in plan.papers:
        why = place_pdf(p, paper_dir(cfg))
        if why:
            left_out.append((p.key, why))
        else:
            placed.append(p)
    write_manifest(manifest_path(cfg), placed)
    say(f"PaperQA2 index {plan.index_name}: {len(placed)} papers, {len(left_out)} left out; building (no "
        "model calls, network blocked)", out)
    result_file = home(cfg) / "index_result.json"
    result_file.unlink(missing_ok=True)
    job = base_job(cfg, "index", result_file, plan.index_name, embedding)
    code = start_runner(cfg, job, home(cfg) / "index_job.json", runner_env(), **({"run": run} if run else {}))
    result = read_result(result_file)
    if code != 0 or not result:
        alert(f"the PaperQA2 runner ended with exit {code} and no result: index not recorded", out)
        return 1
    # By file name, whatever form the runner gives (a bare name or a path), so the left-out list and the indexed
    # keys below read it the same way.
    failed = [Path(str(f)).name for f in result.get("failed") or []]
    left_out += [(Path(f).stem, "PaperQA2 could not parse it") for f in failed]
    record = {"index_name": plan.index_name, "settings_hash": plan.hash, "settings": INDEX_SETTINGS,
              "embedding": {"model": EMBEDDING_MODEL, "revision": EMBEDDING_REVISION},
              "corpus_built_at": plan.built_at, "corpus_schema_version": plan.schema,
              "papers_indexed": int(result.get("indexed") or 0),
              # The keys themselves, so a report can say which papers one tool could cite and the other not.
              "item_keys": sorted(p.key for p in placed if f"{p.key}.pdf" not in failed),
              "left_out": [{"item_key": k, "reason": r} for k, r in left_out],
              "versions": result.get("versions") or {}, "built": utc_iso(),
              "wall_seconds": round(time.monotonic() - started, 1)}
    index_record_path(cfg).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    say(f"Indexed {record['papers_indexed']} papers in {record['wall_seconds']:.0f} s; left out {len(left_out)}"
        f"; record {index_record_path(cfg)}", out)
    return 0
