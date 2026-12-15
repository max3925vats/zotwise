"""Code, comments, docstrings, tests and config comments explain themselves.

The design documents and reviews are private, so a pointer to one of them (a spec name or section, a handoff
number, a review finding's ID, or who made a decision) explains nothing to a reader of the code. This guard scans
every text file under the code folders, and the two top-level config files, and fails naming each file and line
that still carries such a pointer. Prompt text sent to a model lives under src/ and is scanned too. The guard skips itself, since it has to
spell the patterns out.
"""

import re
from pathlib import Path
from typing import List

import pytest

ROOT = Path(__file__).resolve().parent.parent
THIS_FILE = Path(__file__).resolve()

# Folders scanned recursively, and single files scanned as they are.
SCANNED_DIRS = ("src", "scripts", "tests", "obsidian", "bench", "app")
SCANNED_FILES = ("config.example.toml", "pyproject.toml")

# Text files only: caches and binaries are skipped by suffix rather than by reading them.
TEXT_SUFFIXES = {".py", ".sh", ".md", ".toml", ".css", ".js", ".json", ".jsonl", ".yaml", ".yml", ".txt",
                 ".sql", ".plist", ".cfg", ".ini", ".html", ".eml", ".log"}
SKIPPED_DIR_NAMES = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".venv"}
# Recorded model output, kept byte for byte as a session wrote it: its links name the real vault, which is data
# the tests feed in, not a comment anyone wrote.
RECORDED_DIRS = (Path("tests/fixtures/ask_eval"), Path("tests/fixtures/transcripts"))
# The people who decide, by name: kept in a private list so no name is spelled here. A copy of the code without
# the list (the public export) skips the name check and keeps every other one.
NAMES_FILE = ROOT / "public" / "leak_names.txt"


def _names() -> List[str]:
    """The names in the private list, without comments and blank lines; empty when the list is absent."""
    if not NAMES_FILE.is_file():
        return []
    lines = NAMES_FILE.read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]

PATTERNS = [
    re.compile(r"[A-Z_]+_SPEC"),                   # a spec by name, e.g. a *_SPEC file
    re.compile(r"ARCHITECTURE\.md"),
    re.compile(r"specs/"),
    re.compile(r"[Hh]andoffs? \d+"),               # a handoff by number
    re.compile(r"Design's|Design chose|Design grades|by Design"),  # the design chat as a decider
    # A review's finding by its ID, which only the private review files explain. An ID leading a comment and
    # an ID alone in brackets; a bare ID elsewhere (a page label such as A1, a range such as N-2) is not one.
    re.compile(r"(?:#|\"\"\"|//|<!--)\s*(?:[A-Z][0-9A-Za-z]{0,3}-[0-9]+(?:, )?)+:"),
    re.compile(r"\((?:audit |round \d+ )?[A-Z][0-9A-Za-z]{0,3}-[0-9]+(?:, [A-Z][0-9A-Za-z]{0,3}-[0-9]+)*\)"),
    re.compile(r"\b(?:code audit|audit [A-Z]+-?[0-9]+|[Rr]ound [4-9]\b)"),  # a review or its round
] + [re.compile(rf"\b{re.escape(name)}\b") for name in _names()]   # a decider by name


def _files_under(rel: str) -> List[Path]:
    """Every text file under one scanned folder, sorted, skipping caches and this file."""
    out = []
    for path in sorted((ROOT / rel).rglob("*")):
        if not path.is_file() or path.resolve() == THIS_FILE:
            continue
        rel_path = path.relative_to(ROOT)
        if SKIPPED_DIR_NAMES.intersection(rel_path.parts):
            continue
        if any(rel_path.is_relative_to(d) for d in RECORDED_DIRS):
            continue
        if path.suffix in TEXT_SUFFIXES:
            out.append(path)
    return out


def _hits(paths: List[Path]) -> List[str]:
    """`file:line: text` for every line matching any pattern."""
    hits = []
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            continue  # not text after all; nothing a reader would see as a comment
        for number, line in enumerate(lines, start=1):
            if any(p.search(line) for p in PATTERNS):
                hits.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
    return hits


@pytest.mark.parametrize("folder", SCANNED_DIRS)
def test_no_doc_references_in_folder(folder: str) -> None:
    hits = _hits(_files_under(folder))
    assert not hits, "doc references left (explain why in place instead):\n" + "\n".join(hits)


def test_no_doc_references_in_top_level_config() -> None:
    paths = [ROOT / name for name in SCANNED_FILES if (ROOT / name).is_file()]
    hits = _hits(paths)
    assert not hits, "doc references left (explain why in place instead):\n" + "\n".join(hits)


def test_without_the_names_list_only_the_name_check_is_skipped(tmp_path: Path, monkeypatch) -> None:
    """The public copy has no list: _names() is empty and the spec and handoff patterns still fire."""
    monkeypatch.setattr(__import__(__name__), "NAMES_FILE", tmp_path / "absent.txt")
    assert _names() == []
    assert all(any(p.search(s) for p in PATTERNS[:5]) for s in ("see INGEST" + "_SPEC", "hand" + "off 7"))


def test_guard_catches_each_kind(tmp_path: Path) -> None:
    """Each pattern still fires, so a passing scan means the files are clean, not that the guard is blind."""
    samples = ["see INGEST" + "_SPEC section 3", "ARCHITECTURE" + ".md", "specs" + "/X.md", "hand" + "off 59",
               "Design" + "'s list", "R" + "D-9: one line", "keeps what was done (R" + "D-4)",
               "fixes from a code " + "audit", "still open from round " + "5"] + [f"{name} wants" for name in _names()]
    path = tmp_path / "sample.py"
    path.write_text("\n".join(f"# {s}" for s in samples), encoding="utf-8")
    lines = path.read_text(encoding="utf-8").splitlines()
    assert all(any(p.search(line) for p in PATTERNS) for line in lines)
