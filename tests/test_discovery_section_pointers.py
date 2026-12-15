"""Discovery's code never points at a numbered section of a private design document, even across a line break.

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
