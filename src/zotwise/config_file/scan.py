"""Find each key's lines in config.toml or its template, without parsing the file into data.

`config show` needs the comment written above a key and `config set` must change one value while every other
line, comment and blank stays as it was, so the file is read as lines: table headers, `key = value` lines (a value
may run over several lines while a bracket is open) and, in the template, keys left commented out as examples
(`# key = value`, at most one space after the `#`; an indented `#   key = ...` is an example inside prose).
"""

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

__all__ = ["Entry", "Scan", "dotted", "scan", "value_span"]

_HEADER = re.compile(r"^\s*\[([A-Za-z0-9_.]+)\]\s*(#.*)?$")
_COMMENTED_HEADER = re.compile(r"^#\s?\[([A-Za-z0-9_.]+)\]")
_KEY = re.compile(r"^(\s*)([A-Za-z0-9_]+)\s*=")
_QUOTED_KEY = re.compile(r'^\s*"[^"]*"\s*=')
_COMMENTED_KEY = re.compile(r"^#\s?([a-z_][a-z0-9_]*)\s*=")


@dataclass(frozen=True)
class Entry:
    """One key: its table ("" at the top), its first and last line (0-based, inclusive), the comment lines
    written just above it and its inline comment, and whether the line is commented out."""

    table: str
    key: str
    first: int
    last: int
    above: Tuple[str, ...]
    inline: str
    commented: bool

    @property
    def name(self) -> str:
        return dotted(self.table, self.key)

    @property
    def comment(self) -> str:
        return " ".join([*self.above, self.inline]).strip()


@dataclass(frozen=True)
class Scan:
    """Every key found, the tables in order with the line of their header, and whether a quoted key (an
    address-keyed table such as scholar_imap_hosts) was seen in each table."""

    entries: Tuple[Entry, ...]
    headers: Tuple[Tuple[str, int], ...]

    def active(self, name: str) -> Optional[Entry]:
        return next((e for e in self.entries if e.name == name and not e.commented), None)

    def example(self, name: str) -> Optional[Entry]:
        """The template's line for the key: its active line, else its commented one."""
        return self.active(name) or next((e for e in self.entries if e.name == name), None)


def dotted(table: str, key: str) -> str:
    return f"{table}.{key}" if table else key


def value_span(lines: List[str], first: int, start_col: int) -> Tuple[int, str, int]:
    """From the value's first character: the value's last line, the inline comment after it and the column of
    its `#` (-1 when there is none). Strings and brackets are followed, so a `#` or a `]` inside a string is not
    taken for the end."""
    depth, quote, i, col = 0, "", first, start_col
    while i < len(lines):
        text = lines[i]
        while col < len(text):
            ch = text[col]
            if quote:
                if ch == "\\" and quote == '"':
                    col += 2
                    continue
                if ch == quote:
                    quote = ""
            elif ch in "\"'":
                quote = ch
            elif ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
            elif ch == "#":
                if depth <= 0:
                    return i, text[col + 1:].strip(), col
                break   # a comment inside an open array: the value goes on below
            col += 1
        if depth <= 0 and not quote:
            return i, "", -1
        i, col = i + 1, 0
    return len(lines) - 1, "", -1


def _above(lines: List[str], first: int) -> Tuple[str, ...]:
    """The plain comment lines right above a key, nearest last; a blank, a key or a header ends them."""
    out: List[str] = []
    i = first - 1
    while i >= 0:
        text = lines[i].strip()
        if not text.startswith("#") or _COMMENTED_KEY.match(text) or _COMMENTED_HEADER.match(text) \
                or _continues(lines[i]):
            break
        out.append(text.lstrip("#").strip())
        i -= 1
    return tuple(reversed(out))


def _continues(line: str) -> bool:
    """An indented comment line: the key above's inline comment carried on, not a comment above the next key."""
    return line[:1] in (" ", "\t") and line.strip().startswith("#")


def scan(text: str) -> Scan:
    lines = text.splitlines()
    entries: List[Entry] = []
    headers: List[Tuple[str, int]] = []
    table, commented_table = "", ""
    i = 0
    while i < len(lines):
        line = lines[i]
        header = _HEADER.match(line)
        if header:
            table = commented_table = header.group(1)
            headers.append((table, i))
            i += 1
            continue
        loose = _COMMENTED_HEADER.match(line)
        if loose:
            commented_table = loose.group(1)
            i += 1
            continue
        key = _KEY.match(line)
        if key and not _QUOTED_KEY.match(line):
            last, inline, _ = value_span(lines, i, key.end())
            more = last + 1
            while inline and more < len(lines) and _continues(lines[more]):
                inline += " " + lines[more].strip().lstrip("#").strip()
                more += 1
            entries.append(Entry(table, key.group(2), i, last, _above(lines, i), inline, False))
            commented_table = table
            i = last + 1
            continue
        loose_key = _COMMENTED_KEY.match(line)
        if loose_key:
            _, inline, _ = value_span([line[1:]], 0, loose_key.end() - 1)
            entries.append(Entry(commented_table, loose_key.group(1), i, i, _above(lines, i), inline, True))
        i += 1
    return Scan(tuple(entries), tuple(headers))
