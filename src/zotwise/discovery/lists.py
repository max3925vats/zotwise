"""The discovery list files: journals, authors and queries, edited by hand and only read here.

`<data_dir>/discovery/watchlist.toml` (`[[journal]]`), `authors.toml` (`[[author]]`) and `queries.toml`
(`[[query]]`). Never written here. Validation is strict, so a typo in a hand-edited list stops the run
instead of silently dropping a journal: an unknown key is an error naming the file and the key, an ISSN must
look like `1234-567X`, and `section` is `close` or `adjacent`. A journal with `enabled = false` and an author
with an empty `confirmed_by` are kept out of the feeds and counted.
"""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

ISSN = re.compile(r"^\d{4}-\d{3}[\dX]$")
SECTIONS = ("close", "adjacent")
WATCHLIST, AUTHORS, QUERIES = "watchlist.toml", "authors.toml", "queries.toml"


class ListError(Exception):
    """A list file is missing, unreadable or malformed; the message names the file and the problem."""


@dataclass(frozen=True)
class Journal:
    name: str
    issns: Tuple[str, ...]
    section: str
    enabled: bool = True
    note: Optional[str] = None


@dataclass(frozen=True)
class Author:
    name: str
    openalex_ids: Tuple[str, ...]
    confirmed_by: str = ""
    confirmed_on: Optional[str] = None
    note: Optional[str] = None

    @property
    def confirmed(self) -> bool:
        return bool(self.confirmed_by.strip())


@dataclass(frozen=True)
class Query:
    name: str
    section: str
    europepmc: str
    # findpapers' own syntax; None means the keyword feed does not search this query.
    findpapers: Optional[str] = None


@dataclass(frozen=True)
class Lists:
    """Everything in the three files; `journals` and `authors` hold only what the feeds query."""

    journals: Tuple[Journal, ...]
    authors: Tuple[Author, ...]
    queries: Tuple[Query, ...]
    journals_off: int = 0
    authors_unconfirmed: int = 0

    def skipped_line(self) -> str:
        """The dry run's count of what the lists hold but the feeds leave out."""
        return (f"{self.journals_off} journal{'s' if self.journals_off != 1 else ''} off, "
                f"{self.authors_unconfirmed} author{'s' if self.authors_unconfirmed != 1 else ''} unconfirmed")


def _read(path: Path, table: str) -> List[Dict[str, Any]]:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ListError(f"{path}: not found (the list is written by hand, never by zotwise)") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ListError(f"{path}: unreadable: {exc}") from None
    unknown = sorted(set(raw) - {table})
    if unknown:
        raise ListError(f"{path}: unknown key {unknown[0]!r} (the file holds only [[{table}]] tables)")
    rows = raw.get(table, [])
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ListError(f"{path}: {table} must be an array of [[{table}]] tables")
    return rows


def _check_keys(path: Path, table: str, index: int, row: Dict[str, Any], required: FrozenSet[str],
                optional: FrozenSet[str]) -> str:
    """The row's name, after checking it has every required key and no unknown one."""
    label = f"{path}: [[{table}]] {index + 1}"
    name = row.get("name")
    if isinstance(name, str) and name.strip():
        label += f" ({name})"
    unknown = sorted(set(row) - required - optional)
    if unknown:
        raise ListError(f"{label}: unknown key {unknown[0]!r}")
    missing = sorted(required - set(row))
    if missing:
        raise ListError(f"{label}: missing key {missing[0]!r}")
    if not isinstance(name, str) or not name.strip():
        raise ListError(f"{label}: name must be a non-empty string")
    return label


def _string(label: str, row: Dict[str, Any], key: str, allow_empty: bool = False) -> str:
    value = row.get(key, "")
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ListError(f"{label}: {key} must be a{'' if allow_empty else ' non-empty'} string")
    return value.strip()


def _strings(label: str, row: Dict[str, Any], key: str) -> Tuple[str, ...]:
    value = row.get(key)
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v.strip() for v in value):
        raise ListError(f"{label}: {key} must be a non-empty list of strings")
    return tuple(v.strip() for v in value)


def _section(label: str, row: Dict[str, Any]) -> str:
    section = row.get("section")
    if section not in SECTIONS:
        raise ListError(f"{label}: section must be 'close' or 'adjacent', not {section!r}")
    return str(section)


def _optional(label: str, row: Dict[str, Any], key: str) -> Optional[str]:
    return _string(label, row, key, allow_empty=True) or None if key in row else None


def load_journals(path: Path) -> List[Journal]:
    out = []
    for i, row in enumerate(_read(path, "journal")):
        label = _check_keys(path, "journal", i, row, frozenset({"name", "issn", "section"}),
                            frozenset({"enabled", "note"}))
        issns = _strings(label, row, "issn")
        bad = [v for v in issns if not ISSN.match(v)]
        if bad:
            raise ListError(f"{label}: ISSN {bad[0]!r} is not of the form 1234-567X")
        enabled = row.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ListError(f"{label}: enabled must be true or false")
        out.append(Journal(row["name"].strip(), issns, _section(label, row), enabled, _optional(label, row, "note")))
    return out


def load_authors(path: Path) -> List[Author]:
    out = []
    for i, row in enumerate(_read(path, "author")):
        label = _check_keys(path, "author", i, row, frozenset({"name", "openalex_ids"}),
                            frozenset({"confirmed_by", "confirmed_on", "note"}))
        ids = _strings(label, row, "openalex_ids")
        bad = [v for v in ids if not re.match(r"^A\d+$", v)]
        if bad:
            raise ListError(f"{label}: OpenAlex author ID {bad[0]!r} is not of the form A1234")
        out.append(Author(row["name"].strip(), ids, _string(label, row, "confirmed_by", allow_empty=True),
                          _optional(label, row, "confirmed_on"), _optional(label, row, "note")))
    return out


def load_queries(path: Path) -> List[Query]:
    out = []
    for i, row in enumerate(_read(path, "query")):
        label = _check_keys(path, "query", i, row, frozenset({"name", "section", "europepmc"}),
                            frozenset({"findpapers"}))
        # Optional, but when present it must say something: an empty string is a slip, not "no query".
        findpapers = _string(label, row, "findpapers") if "findpapers" in row else None
        out.append(Query(row["name"].strip(), _section(label, row), _string(label, row, "europepmc"), findpapers))
    return out


def lists_dir(data_dir: Path) -> Path:
    return data_dir / "discovery"


def load_lists(folder: Path) -> Lists:
    """All three files from `folder`, the feeds' share of them, and what was left out.

    Raises:
        ListError: A file is missing, unreadable, or carries an unknown key or a bad value.
    """
    journals = load_journals(folder / WATCHLIST)
    authors = load_authors(folder / AUTHORS)
    queries = load_queries(folder / QUERIES)
    on = tuple(j for j in journals if j.enabled)
    confirmed = tuple(a for a in authors if a.confirmed)
    return Lists(on, confirmed, tuple(queries), len(journals) - len(on), len(authors) - len(confirmed))
