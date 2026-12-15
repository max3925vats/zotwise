"""Discovery's code and tests never point at a numbered section of a private design document, even across a line
break.

The repository-wide guard reads one line at a time, so a pointer split over two lines of a docstring slips past
it; this check joins the whitespace first.
"""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "zotwise" / "discovery"
POINTER = re.compile(r"\(section\s+\d+", re.IGNORECASE)


def test_no_section_pointer_in_discovery_code():
    found = []
    for path in sorted(SRC.rglob("*.py")):
        text = re.sub(r"\s+", " ", path.read_text(encoding="utf-8"))
        if POINTER.search(text):
            found.append(str(path.relative_to(SRC)))
    assert found == []


TESTS = SRC.parent.parent.parent / "tests"
# In a test, a pointer also reads as a bare "Section 14:" opening a comment or a docstring.
TEST_POINTER = re.compile(r"(?:#|\"\"\"|\()\s*section\s+\d+", re.IGNORECASE)


def test_no_section_pointer_in_discovery_tests():
    found = []
    for path in sorted(TESTS.glob("test_discovery*.py")):
        if path.name == Path(__file__).name:
            continue
        text = re.sub(r"\s+", " ", path.read_text(encoding="utf-8"))
        if TEST_POINTER.search(text):
            found.append(path.name)
    assert found == []
