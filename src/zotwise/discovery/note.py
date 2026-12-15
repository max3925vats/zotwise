"""The Sunday note: `<vault_root>/<discovery_dir>/YYYY-MM-DD Discovery.md`, written after
triage in a real `discovery run`; a later run the same day writes `... Discovery 2.md`, then 3.

Lists every candidate whose newest triage row is read (or close, from the skill before 0.3.0) or given up on
(Could not triage), not in the library, not held for explore (lookback.py) and not listed in an earlier note.
Sections in order: Read (journal papers), Preprints (read, not peer reviewed), From your Scholar Alerts (read items every sighting of which is
`scholar_alert`; left out when empty), Could not triage, Published version of a preprint in
your library (library_preprints.py; left out when empty), Added from your ticks, waiting for a PDF (papers
added from ticks whose Zotero item has no PDF yet, with how to find one; left out when empty), then Highest-scored papers triage passed over (the
`discovery_note_top_not` highest-scored candidates whose newest verdict is not, triaged since the last note, in a
collapsed callout; left out when the setting is 0 or none qualify), then the footer. An alert item with
no DOI links its listing's target URL (the host name as text) and says `No DOI found; from the alert.`; past-note
updating never moves it, since it has no DOI line. Read is ordered by how many hubs a paper bears on, then by
`library_cites` (how many library papers it cites), then by score, all highest first; every other section by score,
highest first. A section of more than 15 items is grouped by the concept map, area headings then group headings (a
paper in the group most of its hubs sit in, note_groups.py), or, with no map, under hub headings (an item under its
first hub, hubs in the order of their best item, items with no hub last); within a heading the section's order. Every paper line opens
with a tick box: a ticked paper is added to Zotero (discovery/adds), its line then marked.

Item lines carry `<!-- cand_id: N -->`; every listed item is recorded in `shown` with its DOI and the note's
vault-relative path, so a later run finds its line by the DOI link (pastnotes.py). Written atomically. No model
calls: everything comes from the candidates store.
"""

import json
import os
import sqlite3
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from ruamel.yaml import YAML, YAMLError

from ..config import Config
from ..render.concepts import ConceptIndex
from ..render.errors import RenderError
from ..render.passes import INDEX_NAME
from . import library_preprints
from .feeds import BUILT
from .collect import nights_line
from .note_groups import Grouper, grouped, map_grouper
from .labels import ALERTS, CLOSE, ADJACENT, NOT_LIKE_SQL, NOT_TRIAGED, PREPRINT, READ, READ_LIKE_SQL, TOP_NOT
from .bars import NOT_LEARNED
from .store import NOT_HELD, WEEKLY_SIGHTING, set_state, state_value
from .triage.store import FAILS_TO_GIVE_UP, ensure_tables

GROUP_OVER = 15                    # a section with more items than this is grouped under hub headings
NO_HUB = "No hub"
NONE_LINE = "None this week"
TITLES = OrderedDict([(READ, "Read"), (PREPRINT, "Preprints (not peer reviewed)"),
                      (ALERTS, "From your Scholar Alerts"), (NOT_TRIAGED, "Could not triage")])
OMIT_WHEN_EMPTY = (ALERTS,)
TOP_NOT_TITLE = "Highest-scored papers triage passed over"
LAST_NOTE_AT = "last_note_at"       # store_state: when the last weekly note was written
ALERT_ONLY_FEED = "scholar_alert"


@dataclass(frozen=True)
class Item:
    cand_id: int
    title: str
    venue: Optional[str]
    year: Optional[int]
    first_author: Optional[str]
    more_authors: bool
    doi: Optional[str]
    why: str                        # the triage reason, or why it could not be triaged
    verdict: Optional[str]          # read (close before 0.3.0); None for could not triage
    hubs: Sequence[str]
    feeds: Sequence[str]
    title_only: bool
    score: Optional[float]
    alert_url: Optional[str] = None   # the listing's target URL, for an alert item with no DOI
    library_cites: Optional[int] = None   # how many library papers it cites, when known


@dataclass
class NoteResult:
    path: Path
    rel: str                                        # vault-relative, as `shown.note_file` holds it
    counts: Dict[str, int] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.path.stem


def _surname(authors_json: Optional[str]) -> tuple:
    authors = json.loads(authors_json or "[]")
    if not authors:
        return None, False
    first = authors[0]
    return (first.get("family") or first.get("name") or None), len(authors) > 1


def _feeds(conn: sqlite3.Connection, cid: int) -> List[str]:
    seen = {r[0] for r in conn.execute("SELECT DISTINCT feed FROM sightings WHERE cand_id = ?", (cid,))}
    return [f for f in BUILT if f in seen] + sorted(seen - set(BUILT))


def _alert_url(conn: sqlite3.Connection, cid: int) -> Optional[str]:
    row = conn.execute("SELECT resolved_url FROM alert_listings WHERE cand_id = ? AND resolved_url IS NOT NULL "
                       "ORDER BY alert_date DESC, msg_uid, idx LIMIT 1", (cid,)).fetchone()
    return str(row[0]) if row else None


def _item(conn: sqlite3.Connection, row: sqlite3.Row, why: str, verdict: Optional[str], hubs: Sequence[str]) -> Item:
    surname, more = _surname(row["authors"])
    cid = int(row["cand_id"])
    feeds = tuple(_feeds(conn, cid))
    url = _alert_url(conn, cid) if not row["doi"] and ALERT_ONLY_FEED in feeds else None
    return Item(cid, " ".join((row["title"] or "").split()) or f"candidate {row['cand_id']}",
                row["venue"], row["year"], surname, more, row["doi"], " ".join((why or "").split()), verdict,
                tuple(hubs), feeds, bool(row["title_only"]), row["score"], url, row["library_cites"])


# A candidate's score under the version the run recorded (`:version`), so cold and learned rows never mix; with
# no version recorded, its newest cold score (a learned probability is never compared with a cosine).
SCORE = """CASE WHEN :version IS NOT NULL
         THEN (SELECT s.score FROM scores s WHERE s.cand_id = c.cand_id AND s.model_version = :version)
         ELSE (SELECT s.score FROM scores s WHERE s.cand_id = c.cand_id AND """ + NOT_LEARNED + """
               ORDER BY s.scored_at DESC LIMIT 1) END"""
# The newest triage row per candidate, and its score, for candidates neither in the library nor shown. A refresh
# (:refresh, the note's vault-relative path; NULL otherwise) lists again what that note itself listed.
LISTED = """
SELECT c.*, t.verdict, t.reason, t.hubs,
       """ + SCORE + """ AS score
FROM candidates c JOIN triage t USING (cand_id)
WHERE c.in_library = 0 AND t.verdict IN """ + READ_LIKE_SQL + """ AND """ + WEEKLY_SIGHTING + """
  AND t.time = (SELECT MAX(t2.time) FROM triage t2 WHERE t2.cand_id = c.cand_id)
  AND NOT EXISTS (SELECT 1 FROM shown x WHERE x.cand_id = c.cand_id AND (:refresh IS NULL OR x.note_file IS NOT :refresh)) AND """ + NOT_HELD + """
"""
GIVEN_UP = """
SELECT c.*, f.reason,
       """ + SCORE + """ AS score
FROM candidates c JOIN triage_failures f USING (cand_id)
WHERE c.in_library = 0 AND f.fails >= :fails AND """ + WEEKLY_SIGHTING + """
  AND f.time = (SELECT MAX(f2.time) FROM triage_failures f2 WHERE f2.cand_id = c.cand_id AND f2.fails >= :fails)
  AND NOT EXISTS (SELECT 1 FROM triage t WHERE t.cand_id = c.cand_id)
  AND NOT EXISTS (SELECT 1 FROM shown x WHERE x.cand_id = c.cand_id AND (:refresh IS NULL OR x.note_file IS NOT :refresh)) AND """ + NOT_HELD + """
"""


# Candidates whose newest verdict is not, triaged since the last note (:since; every one when NULL), neither in the
# library nor shown nor held, highest score first.
PASSED_OVER = """
SELECT c.*, t.verdict, t.reason, t.hubs,
       """ + SCORE + """ AS score
FROM candidates c JOIN triage t USING (cand_id)
WHERE c.in_library = 0 AND t.verdict IN """ + NOT_LIKE_SQL + """ AND """ + WEEKLY_SIGHTING + """
  AND t.time = (SELECT MAX(t2.time) FROM triage t2 WHERE t2.cand_id = c.cand_id)
  AND (:since IS NULL OR julianday(t.time) > julianday(:since)
       OR EXISTS (SELECT 1 FROM shown y WHERE y.cand_id = c.cand_id AND y.note_file = :refresh))
  AND NOT EXISTS (SELECT 1 FROM shown x WHERE x.cand_id = c.cand_id AND (:refresh IS NULL OR x.note_file IS NOT :refresh)) AND """ + NOT_HELD + """
ORDER BY score IS NULL, score DESC, c.cand_id
LIMIT :top
"""


def _by_score(items: List[Item]) -> List[Item]:
    return sorted(items, key=lambda i: (i.score is None, -(i.score or 0.0), i.cand_id))


def _by_read(items: List[Item]) -> List[Item]:
    """Most hubs first, then most library papers cited, then highest score."""
    return sorted(items, key=lambda i: (-len(i.hubs), -(i.library_cites or 0), i.score is None, -(i.score or 0.0),
                                        i.cand_id))


def last_note_at(conn: sqlite3.Connection) -> Optional[str]:
    """When the last weekly note was written; before the store kept it, the newest weekly note's date."""
    at = state_value(conn, LAST_NOTE_AT)
    if at is not None:
        return at
    weekly = (READ, CLOSE, ADJACENT, PREPRINT, ALERTS, NOT_TRIAGED)
    row = conn.execute(f"SELECT MAX(note_date) FROM shown WHERE section IN ({', '.join('?' * len(weekly))})",
                       weekly).fetchone()
    return str(row[0]) if row and row[0] else None


def gather(conn: sqlite3.Connection, version: Optional[str] = None, top_not: int = 0,
           refresh: Optional[str] = None) -> Dict[str, List[Item]]:
    """Section -> its items under `version` (the run's) scores: Read by hubs, library cites and score, the others by
    score, highest first; with `top_not` above 0, TOP_NOT holds that many passed-over papers. `refresh`: the
    vault-relative path of a note being rewritten, whose own items count as not yet listed."""
    out: Dict[str, List[Item]] = {s: [] for s in TITLES}
    params = {"version": version, "fails": FAILS_TO_GIVE_UP, "refresh": refresh}
    for row in conn.execute(LISTED, params).fetchall():
        item = _item(conn, row, row["reason"], row["verdict"], json.loads(row["hubs"] or "[]"))
        if item.feeds == (ALERT_ONLY_FEED,):
            out[ALERTS].append(item)       # found by alerts alone
        else:
            out[PREPRINT if row["is_preprint"] else READ].append(item)
    seen = set()
    for row in conn.execute(GIVEN_UP, params).fetchall():
        if int(row["cand_id"]) not in seen:
            seen.add(int(row["cand_id"]))
            out[NOT_TRIAGED].append(_item(conn, row, row["reason"], None, ()))
    for section, items in out.items():
        out[section] = _by_read(items) if section == READ else _by_score(items)
    if top_not > 0:
        rows = conn.execute(PASSED_OVER, {**params, "since": last_note_at(conn), "top": top_not}).fetchall()
        out[TOP_NOT] = [_item(conn, r, r["reason"], r["verdict"], json.loads(r["hubs"] or "[]")) for r in rows]
    return out


def hub_linker(cfg: Config) -> Callable[[str], str]:
    """Hub name -> its path wikilink with the name as alias (never a bare link, which
    could resolve to the vault-root Concepts folder). The concept index gives the folder and file stem; without it
    the hub folder and the name (or its slug)."""
    try:
        rows = YAML(typ="safe").load((cfg.index_dir / INDEX_NAME).read_text(encoding="utf-8"))
        index = ConceptIndex(rows or [], cfg.layout)
    except (OSError, YAMLError, RenderError, TypeError, KeyError):
        index = ConceptIndex([], cfg.layout)
    return lambda name: f"[[{index.hub_folder(name)}/{index.hub_stem(name)}|{name}]]"


def _sentence(text: str) -> str:
    text = text.strip()
    return text if text.endswith((".", "!", "?")) else text + "."


def item_lines(item: Item, link: Callable[[str], str], box: bool = False) -> List[str]:
    """The item as the note shows it, the cand_id comment closing the first line; with `box`, the line opens
    with a tick box (weekly notes: a ticked paper is added to Zotero, discovery/adds)."""
    bits = ", ".join(str(x) for x in (item.venue, item.year) if x)
    head = ("- [ ] " if box else "- ") + f"**{item.title}**" + (f" ({bits})." if bits else ".")
    if item.first_author:
        head += f" {item.first_author}" + (" et al." if item.more_authors else ".")
    if item.doi:
        head += f" [doi.org/{item.doi}](https://doi.org/{item.doi})"
    elif item.alert_url:
        head += f" [{urlsplit(item.alert_url).hostname or 'link'}](<{item.alert_url}>)"
    else:
        head += " No DOI."
    head += f" <!-- cand_id: {item.cand_id} -->"
    why = _sentence(item.why) if item.verdict else _sentence(f"could not triage: {item.why or 'no reason recorded'}")
    parts = [f"Why: {why}"]
    if item.hubs:
        parts.append(f"Hubs: {', '.join(link(h) for h in item.hubs)}.")
    if item.feeds:
        parts.append(f"Found by: {', '.join(item.feeds)}.")
    if item.title_only:
        parts.append("Title only.")
    if not item.doi and ALERT_ONLY_FEED in item.feeds:
        parts.append("No DOI found; from the alert.")
    return [head, "  " + " ".join(parts)]


def _grouped(items: Sequence[Item]) -> "OrderedDict[str, List[Item]]":
    groups: Dict[str, List[Item]] = {}
    for item in items:
        groups.setdefault(item.hubs[0] if item.hubs else NO_HUB, []).append(item)
    named = [g for g in groups if g != NO_HUB]           # first appearance follows the section's order
    return OrderedDict((g, groups[g]) for g in named + ([NO_HUB] if NO_HUB in groups else []))


def section_lines(section: str, items: Sequence[Item], link: Callable[[str], str],
                  place: Optional[Grouper] = None) -> List[str]:
    """One section. Over GROUP_OVER items it is grouped: by concept map area and group when there is a map
    (`place`), else under each item's first hub."""
    lines = [f"## {TITLES[section]}", ""]
    if not items:
        return lines + [NONE_LINE, ""]
    if len(items) <= GROUP_OVER:
        for item in items:
            lines += item_lines(item, link, box=True)
        return lines + [""]
    if place is not None:
        for area, groups in grouped(items, place):
            lines += [f"### {area}", ""]
            for group, members in groups:
                if group:
                    lines += [f"#### {group}", ""]
                for item in members:
                    lines += item_lines(item, link, box=True)
                lines.append("")
        return lines
    for hub, members in _grouped(items).items():
        lines += [f"### {hub}", ""]
        for item in members:
            lines += item_lines(item, link, box=True)
        lines.append("")
    return lines


# A run's note ends in "This run"; a note written by hand, which has no run of its own, in "These papers".
RUN_FOOTER = "## This run"
HAND_FOOTER = "## These papers"
FOOTERS = (RUN_FOOTER, HAND_FOOTER)

# A note written by hand (`discovery note`) has no run of its own: its counts hold this key, with the score version
# its papers are shown under, and its footer's numbers are those of the papers it lists.
LISTED_KEY = "listed"


def footer_lines(counts: Mapping[str, Any], triaged: int, shown: int) -> List[str]:
    """The run's numbers: items per feed, scored, above the bar, triaged, shown, date range. For a note written by
    hand, the same numbers for the papers it lists, and the score version they are shown under."""
    feeds = counts.get("feeds") or {}
    total = counts.get("total") or {}
    window = counts.get("window") or ["?", "?"]
    per_feed = ", ".join(f"{name} {feeds[name].get('items', 0)}" for name in feeds) or "none"
    above = total.get("above_bar")
    listed = counts.get(LISTED_KEY)
    if isinstance(listed, dict):
        return [HAND_FOOTER, "",
                "Written by hand from the verdicts in the store: these numbers are the papers listed.",
                f"Listed per feed: {per_feed}.",
                f"Scored {counts.get('scored', 0)}, above the bar {'-' if above is None else above}, "
                f"triaged {triaged}, shown {shown}.",
                f"Dates covered: {window[0]} to {window[1]} (when these papers were first found).",
                f"Score version: {listed.get('version') or 'none'}.", ""]
    return [RUN_FOOTER, "",
            f"Found per feed: {per_feed}.",
            f"Scored {counts.get('scored', 0)}, above the bar {'-' if above is None else above}, triaged {triaged}, "
            f"shown {shown}.",
            f"Dates covered: {window[0]} to {window[1]}.", *_seed_line(counts), *nights_line(counts.get("collected")),
            *_learned_lines(counts), *_skipped_line(counts),
            *(str(line) for line in counts.get("bulk_imports") or []), ""]


def _seed_line(counts: Mapping[str, Any]) -> List[str]:
    """How many recent additions seeded the citation feed, and how many were not journal articles."""
    cit = counts.get("citation")
    if not isinstance(cit, dict) or "seeds" not in cit:
        return []
    skipped = int(cit.get("not_journal") or 0)
    return [f"Seeds: {cit['seeds']}" + (f" ({skipped} not journal articles skipped)." if skipped else ".")]


def _skipped_line(counts: Mapping[str, Any]) -> List[str]:
    """The line saying triage was skipped at a usage cap, when it was."""
    skipped = (counts.get("triage") or {}).get("skipped")
    return [f"{skipped}."] if skipped else []


def _learned_lines(counts: Mapping[str, Any]) -> List[str]:
    """The score in use and the learned fit, and the feed pruning proposals, when the run has
    them (an older run has neither, and its footer is as it was)."""
    out = []
    line = (counts.get("learned") or {}).get("line")
    if line:
        out.append(f"{line}.")
    pruning = counts.get("feed_pruning")
    if isinstance(pruning, dict) and "proposals" in pruning:
        out.append(f"Feed pruning: {pruning['proposals']} proposals (discovery feeds).")
    return out


def passed_over_lines(items: Sequence[Item], link: Callable[[str], str]) -> List[str]:
    """The passed-over papers in a collapsed callout (Obsidian's `[!note]-`), so the note stays short; none when
    there are none."""
    if not items:
        return []
    count = f"{len(items)} paper{'' if len(items) == 1 else 's'} triage judged not worth reading, highest score first"
    lines = [f"## {TOP_NOT_TITLE}", "", f"> [!note]- {count}"]
    for item in items:
        lines += [f"> {line}" for line in item_lines(item, link, box=True)]
    return lines + [""]


def note_text(run_id: str, day: date, window: Sequence[str], sections: Mapping[str, Sequence[Item]],
              footer: Sequence[str], link: Callable[[str], str], extra: Sequence[str] = (),
              place: Optional[Grouper] = None) -> str:
    lines = ["---", "type: discovery", f"run_id: {run_id}", f"date: {day.isoformat()}", f"from: {window[0]}",
             f"to: {window[1]}", "---", f"# Discovery {day.isoformat()}", "",
             "Tick a paper's box to add it to Zotero on the next run, or click its DOI link and save it with the "
             "Zotero Connector. Saved papers move to Added to library on the next run.", ""]
    for section in TITLES:
        if section in OMIT_WHEN_EMPTY and not sections.get(section):
            continue
        lines += section_lines(section, sections.get(section, ()), link, place)
    lines += list(extra) + passed_over_lines(sections.get(TOP_NOT, ()), link)
    return "\n".join(lines + list(footer)).rstrip("\n") + "\n"


def note_path(folder: Path, day: date) -> Path:
    path = folder / f"{day.isoformat()} Discovery.md"
    n = 2
    while path.exists():
        path = folder / f"{day.isoformat()} Discovery {n}.md"
        n += 1
    return path


def write_atomic(path: Path, text: str) -> None:
    """Temp file in the same folder, then rename, so Obsidian never sees half a note."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _snapshot_items(cfg: Config) -> List[Dict[str, Any]]:
    """The inventory's items (read at the run's start); none when it cannot be read."""
    try:
        return list(json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8")).get("items")
                    or [])
    except (OSError, ValueError, AttributeError):
        return []


Describe = Callable[[Mapping[str, Sequence[Item]]], Tuple[Mapping[str, Any], int]]


def write_note(cfg: Config, conn: sqlite3.Connection, run_id: str, day: date, counts: Mapping[str, Any],
               triaged: int, refresh: Optional[Path] = None, describe: Optional[Describe] = None) -> NoteResult:
    """Writes the note and records every listed item in `shown`. `refresh`: an existing weekly note to rewrite
    in place, its ticked and marked lines kept (note_refresh.py). `describe`: for a note written by hand, the
    footer's counts and triaged number from the sections listed, in place of `counts` and `triaged`."""
    ensure_tables(conn)          # triage may have stopped before creating its tables
    folder = cfg.vault_root / cfg.discovery_dir
    path = refresh if refresh is not None else note_path(folder, day)
    rel = str(PurePosixPath(cfg.discovery_dir) / path.name)
    sections = gather(conn, counts.get("model_version"), cfg.discovery_note_top_not,
                      rel if refresh is not None else None)
    if describe is not None:
        counts, triaged = describe(sections)
    shown = sum(len(v) for s, v in sections.items() if s != TOP_NOT)
    window = counts.get("window") or [day.isoformat(), day.isoformat()]
    folder.mkdir(parents=True, exist_ok=True)
    published = library_preprints.due(conn, weekly=True)
    from .adds.command import pdf_lines, waiting_for_pdf    # adds imports write_atomic from here
    waiting = pdf_lines(waiting_for_pdf(conn, _snapshot_items(cfg)), cfg.discovery_add_collection)
    text = note_text(run_id, day, window, sections, footer_lines(counts, triaged, shown), hub_linker(cfg),
                     library_preprints.lines(published) + waiting, map_grouper(cfg))
    if refresh is not None:
        from .note_refresh import merged
        text = merged(refresh.read_text(encoding="utf-8"), text)
    write_atomic(path, text)
    library_preprints.record_shown(conn, published, day.isoformat(), rel)
    conn.executemany("INSERT OR REPLACE INTO shown (cand_id, note_date, section, doi, note_file) VALUES (?,?,?,?,?)",
                     [(i.cand_id, day.isoformat(), s, i.doi, rel) for s, items in sections.items() for i in items])
    set_state(conn, LAST_NOTE_AT, datetime.now(timezone.utc).isoformat())
    conn.commit()
    return NoteResult(path, rel, {s: len(v) for s, v in sections.items() if v or s not in OMIT_WHEN_EMPTY})
