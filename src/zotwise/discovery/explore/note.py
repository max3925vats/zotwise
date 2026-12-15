"""One note per explore run, in `<discovery_dir>/Explore/<name>.md`.

Between two markers: a header (target, options), a breakdown (seeds, papers by source, above the bar, triaged,
read, still to triage), the classics, then the papers triage would read, grouped by seed (a paper two seeds
brought sits under the first, naming the others), each with a tick box: a ticked paper is added to Zotero as from
a weekly note (adds/ticks.py reads these notes too). The block is rewritten after every triage chunk. Everything
outside the markers is kept as he left it, and a line he ticked, or one the add step marked, keeps its tick and
its mark. Each listed paper is recorded in `shown` under the section `explore`: a save of it is
a positive label, and leaving it unticked is never a negative (only triage's `not` says he would not read it).
"""

import json
import re
import sqlite3
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Sequence, Tuple

from ...config import Config
from ..labels import READ_LIKE_SQL
from ..note import _item, hub_linker, item_lines, write_atomic
from .tables import CITERS, SIMILAR, ExploreRun
from .triage import still_to_triage

EXPLORE_DIR = "Explore"
SECTION = "explore"
START, END = "<!-- zotwise:explore:start -->", "<!-- zotwise:explore:end -->"
_CAND = re.compile(r"<!-- cand_id: (\d+) -->")
_TICKED = re.compile(r"^- \[[xX]\] ")
_UNSAFE = re.compile(r'[\\/:*?"<>|#^\[\]]')


def file_name(name: str) -> str:
    """The run's name as a file name: characters Obsidian or the file system refuse become spaces; never a path."""
    clean = " ".join(_UNSAFE.sub(" ", name).split()).strip(". ")
    return (clean or "Explore run") + ".md"


def note_path(cfg: Config, name: str) -> Tuple[Path, str]:
    """The note's path, and its vault-relative form; always directly inside the Explore folder."""
    rel = PurePosixPath(cfg.discovery_dir) / EXPLORE_DIR / file_name(name)
    return cfg.vault_root / rel, str(rel)


def _counts(conn: sqlite3.Connection, name: str, version: Optional[str]) -> Dict[str, int]:
    kept = "SELECT DISTINCT cand_id FROM explore_papers WHERE name = :n AND dropped IS NULL"
    q = {
        "papers": f"SELECT COUNT(*) FROM ({kept})",
        "citers": "SELECT COUNT(DISTINCT cand_id) FROM explore_papers WHERE name = :n AND dropped IS NULL "
                  f"AND source = '{CITERS}'",
        "similar": "SELECT COUNT(DISTINCT cand_id) FROM explore_papers WHERE name = :n AND dropped IS NULL "
                   f"AND source = '{SIMILAR}'",
        "dropped": "SELECT COUNT(DISTINCT cand_id) FROM explore_papers p WHERE name = :n AND NOT EXISTS (SELECT 1 "
                   "FROM explore_papers q WHERE q.name = p.name AND q.cand_id = p.cand_id AND q.dropped IS NULL)",
        "in_library": f"SELECT COUNT(*) FROM candidates WHERE in_library = 1 AND cand_id IN ({kept})",
        "above": f"SELECT COUNT(*) FROM scores WHERE model_version = :v AND above_bar = 1 AND cand_id IN ({kept})",
        "triaged": f"SELECT COUNT(DISTINCT cand_id) FROM triage WHERE cand_id IN ({kept})",
        # What is still to triage is the above-bar papers less those of them triaged: a verdict on a paper under
        # the bar must not lower it.
        "above_triaged": "SELECT COUNT(DISTINCT t.cand_id) FROM triage t JOIN scores s ON s.cand_id = t.cand_id "
                         f"AND s.model_version = :v AND s.above_bar = 1 WHERE t.cand_id IN ({kept})",
        "read": f"SELECT COUNT(DISTINCT cand_id) FROM triage WHERE verdict IN {READ_LIKE_SQL} AND cand_id IN ({kept})",
    }
    return {k: int(conn.execute(sql, {"n": name, "v": version}).fetchone()[0] or 0) for k, sql in q.items()}


def _seeds(conn: sqlite3.Connection, name: str) -> List[sqlite3.Row]:
    return conn.execute("SELECT * FROM explore_seeds WHERE name = ? ORDER BY skipped IS NOT NULL, pulled DESC, doi",
                        (name,)).fetchall()


def read_rows(conn: sqlite3.Connection, name: str, version: Optional[str]) -> List[sqlite3.Row]:
    """The run's kept papers whose newest verdict is read, not in the library, with their first seed."""
    return conn.execute(
        "SELECT c.*, t.verdict, t.reason, t.hubs, (SELECT s.score FROM scores s WHERE s.cand_id = c.cand_id AND "
        "s.model_version = :v) AS score FROM candidates c JOIN triage t USING (cand_id) "
        f"WHERE c.in_library = 0 AND t.verdict IN {READ_LIKE_SQL} "
        "AND t.time = (SELECT MAX(t2.time) FROM triage t2 WHERE t2.cand_id = c.cand_id) "
        "AND c.cand_id IN (SELECT cand_id FROM explore_papers WHERE name = :n AND dropped IS NULL) "
        "ORDER BY score IS NULL, score DESC, c.cand_id", {"n": name, "v": version}).fetchall()


def _kept_lines(old: str) -> Dict[int, str]:
    """From the note as it stands, each ticked or marked paper line by its candidate, to write back unchanged."""
    out: Dict[int, str] = {}
    for line in old.split("\n"):
        m = _CAND.search(line)
        if m and _TICKED.match(line):
            out[int(m.group(1))] = line
    return out


def header_lines(run: ExploreRun, counts: Dict[str, int], seeds: Sequence[sqlite3.Row], day: date,
                 left: Optional[int] = None) -> List[str]:
    """The note's header; `left`, what triage would take now, when known (else above the bar less triaged)."""
    opts = run.options
    if left is None:
        left = max(0, counts["above"] - counts["above_triaged"])
    seeded = [s for s in seeds if s["skipped"] is None]
    skipped: Dict[str, int] = {}
    for s in seeds:
        if s["skipped"] is not None:
            skipped[s["skipped"]] = skipped.get(s["skipped"], 0) + 1
    lines = [f"# Explore: {run.name}", "",
             f"{run.target_words[:1].upper()}{run.target_words[1:]}; started {run.created_at[:10]}; citers from the last {run.years} "
             f"year{'s' if run.years != 1 else ''}"
             + ("; no citers" if opts.get("no_citers") else "") + ("; classics' citers included"
                                                                    if opts.get("all_citers") else "")
             + (f"; {opts['note']}" if opts.get("note") else "") + f". Updated {day.isoformat()}.", "",
             f"- Seeds: {len(seeded)}" + (" (" + ", ".join(f"{n} {why}" for why, n in sorted(skipped.items()))
                                         + " skipped)" if skipped else ""),
             f"- Papers: {counts['papers']:,} (citers {counts['citers']:,}, similar {counts['similar']:,})"
             + (f"; {counts['dropped']:,} left out by a rule" if counts["dropped"] else "")
             + (f"; {counts['in_library']:,} already in the library" if counts["in_library"] else ""),
             f"- Above the bar: {counts['above']:,}; triaged {counts['triaged']:,}, read {counts['read']:,}; "
             f"still to triage {left:,}"]
    classics = [s for s in seeds if s["classic"]]
    if classics:
        lines += ["", "## Classics (citers skipped)" if not opts.get("all_citers") else "## Classics", ""]
        lines += [f"- {s['title'] or s['doi']} ([doi.org/{s['doi']}](https://doi.org/{s['doi']})): "
                  f"{int(s['citers'] or 0):,} citers in the window" for s in classics]
    return lines


def body_lines(conn: sqlite3.Connection, cfg: Config, run: ExploreRun, version: Optional[str],
               kept: Dict[int, str]) -> Tuple[List[str], List[int]]:
    """The marker block: read papers grouped by their first seed. Returns the lines and the papers listed."""
    seeds = {s["doi"]: s for s in _seeds(conn, run.name)}
    order = list(seeds)
    by_seed: Dict[str, List[str]] = {}
    listed: List[int] = []
    link = hub_linker(cfg)
    for row in read_rows(conn, run.name, version):
        cid = int(row["cand_id"])
        from_seeds = [r[0] for r in conn.execute(
            "SELECT DISTINCT seed_doi FROM explore_papers WHERE name = ? AND cand_id = ? AND dropped IS NULL",
            (run.name, cid))]
        from_seeds.sort(key=lambda d: order.index(d) if d in order else len(order))
        item = _item(conn, row, row["reason"], row["verdict"], json.loads(row["hubs"] or "[]"))
        head, rest = item_lines(item, link, box=True)
        if len(from_seeds) > 1:
            rest += f" Also from {len(from_seeds) - 1} other seed{'s' if len(from_seeds) > 2 else ''}."
        by_seed.setdefault(from_seeds[0] if from_seeds else "", []).extend([kept.get(cid, head), rest])
        listed.append(cid)
    lines: List[str] = []
    if not listed:
        lines.append("Nothing to read yet: `zotwise discovery explore triage` fills this in.")
    for doi in sorted(by_seed, key=lambda d: order.index(d) if d in order else len(order)):
        s = seeds.get(doi)
        title = (s["title"] if s is not None else None) or doi or "Unknown seed"
        cols = json.loads(s["collections"] or "[]") if s is not None else []
        lines += ["", f"## {title}", ""]
        lines.append(f"Seed [doi.org/{doi}](https://doi.org/{doi})" + (f"; {', '.join(cols)}" if cols else "")
                     + f"; {len(by_seed[doi]) // 2} to read.")
        lines.append("")
        lines += by_seed[doi]
    return lines, listed


def write_note(cfg: Config, conn: sqlite3.Connection, run: ExploreRun, version: Optional[str], day: date) -> str:
    """Writes (or rewrites) the run's note and records the listed papers in `shown`; returns its vault path."""
    path, rel = note_path(cfg, run.name)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    body, listed = body_lines(conn, cfg, run, version, _kept_lines(old))
    head = header_lines(run, _counts(conn, run.name, version), _seeds(conn, run.name), day,
                        still_to_triage(cfg, conn, run.name, version))
    block = "\n".join([START, *head, "", *body, END])
    if START in old and END in old:
        before, rest = old.split(START, 1)
        text = before + block + rest.split(END, 1)[1]
    else:
        text = block + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, text)
    conn.executemany("INSERT OR IGNORE INTO shown (cand_id, note_date, section, doi, note_file) "
                     "SELECT cand_id, ?, ?, doi, ? FROM candidates WHERE cand_id = ?",
                     [(day.isoformat(), SECTION, rel, cid) for cid in listed])
    conn.commit()
    return rel




def rebuild(cfg: Config, conn: sqlite3.Connection, run: ExploreRun, version: Optional[str], day: date,
            dry_run: bool) -> Tuple[str, int]:
    """`discovery explore note NAME [-n]`: the note as triage leaves it, built from the store alone. Returns its
    vault path and how many papers it lists; a dry run counts them and writes nothing."""
    path, rel = note_path(cfg, run.name)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    listed = len(body_lines(conn, cfg, run, version, _kept_lines(old))[1])
    if not dry_run:
        write_note(cfg, conn, run, version, day)
    return rel, listed


__all__ = ["EXPLORE_DIR", "SECTION", "file_name", "header_lines", "note_path", "read_rows", "rebuild", "write_note"]
