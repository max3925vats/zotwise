"""Note file parsing and marker splicing.

Only text between a matched MACHINE:BEGIN/END pair is ever replaced. Every
other byte, including the persist zone, is carried through untouched.
"""

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .errors import RenderError

logger = logging.getLogger(__name__)

MACHINE_IDS = ("head", "tail")
# A paper note may carry this block; notes rendered before it existed do not.
OPTIONAL_IDS = ("related",)
_MARKER_LINE = re.compile(r"^<!-- MACHINE:(BEGIN|END) id=([A-Za-z0-9_-]+) -->$")
_OTHER_BREAKS = re.compile("[\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")
PERSIST_BLOCK = "<!-- PERSIST:BEGIN -->\n## Notes\n\n## Verification\n\n<!-- PERSIST:END -->"


def begin(block_id: str) -> str:
    return f"<!-- MACHINE:BEGIN id={block_id} -->"


def end(block_id: str) -> str:
    return f"<!-- MACHINE:END id={block_id} -->"


@dataclass(frozen=True)
class ParsedNote:
    frontmatter: str                # YAML text without the --- fences
    body: str                       # everything after the closing fence
    spans: Dict[str, Tuple[int, int]]  # id -> (content start, content end) offsets in body

    @property
    def text(self) -> str:
        """The file's text exactly as read (split_frontmatter cuts it at the two fences)."""
        return f"---\n{self.frontmatter}---\n{self.body}"


def split_frontmatter(content: str, note: Path) -> Tuple[str, str]:
    if not content.startswith("---\n"):
        raise RenderError(f"{note.name}: existing note has no frontmatter fence")
    close = content.find("\n---\n", 3)
    if close == -1:
        raise RenderError(f"{note.name}: frontmatter fence is not closed")
    return content[4:close + 1], content[close + 5:]


def lines(text: str) -> List[str]:
    """Lines with their endings, broken at `\n` only: a lone CR or U+2028 in your text is not a
    line break to Obsidian, so it is not one here either."""
    return text.splitlines(keepends=True) if "\r" not in text and not _OTHER_BREAKS.search(text) \
        else re.findall(r"[^\n]*\n|[^\n]+$", text)


def marker_like(line: str) -> bool:
    """A line that claims to be a marker: `<!-- MACHINE:BEGIN` or `<!-- MACHINE:END` at its start,
    surrounding whitespace ignored. The string `MACHINE:` anywhere else is ordinary text."""
    stripped = line.strip()
    return stripped.startswith("<!-- MACHINE:BEGIN") or stripped.startswith("<!-- MACHINE:END")


def find_markers(body: str, note: Path, ids: Sequence[str] = MACHINE_IDS,
                 optional: Sequence[str] = ()) -> Dict[str, Tuple[int, int]]:
    """Locate MACHINE pairs, failing on any malformed, unbalanced, duplicate or out-of-order marker.
    `ids` must all be present; `optional` ids may be. Blocks must appear in the order `ids`, then
    `optional`, so a pair pasted into the persist zone is refused, not filled."""
    spans: Dict[str, Tuple[int, int]] = {}
    open_id: Optional[str] = None
    open_at = 0
    offset = 0
    for line in lines(body):
        if marker_like(line):
            match = _MARKER_LINE.match(line.strip())
            if not match:
                raise RenderError(f"{note.name}: malformed MACHINE marker line: {line.strip()!r}")
            kind, block_id = match.groups()
            if kind == "BEGIN":
                if open_id is not None:
                    raise RenderError(f"{note.name}: MACHINE id={block_id} opens inside id={open_id}")
                if block_id in spans:
                    raise RenderError(f"{note.name}: duplicate MACHINE id={block_id}")
                open_id, open_at = block_id, offset + len(line)
            else:
                if open_id != block_id:
                    raise RenderError(f"{note.name}: MACHINE END id={block_id} without matching BEGIN")
                spans[block_id] = (open_at, offset)
                open_id = None
        offset += len(line)
    if open_id is not None:
        raise RenderError(f"{note.name}: MACHINE id={open_id} is never closed")
    missing = [i for i in ids if i not in spans]
    if missing:
        raise RenderError(f"{note.name}: missing MACHINE block(s) {missing}; not recreating on ambiguity")
    unknown = [i for i in spans if i not in ids and i not in optional]
    if unknown:
        raise RenderError(f"{note.name}: unknown MACHINE id(s) {unknown}")
    order = [i for i in (*ids, *optional) if i in spans]
    if sorted(order, key=lambda i: spans[i][0]) != order:
        raise RenderError(f"{note.name}: MACHINE blocks out of order, expected {order}; not written")
    return spans


def check_generated(blocks: Dict[str, str], note: Path) -> None:
    """Generated text never holds a line that reads as a marker, or the next parse of the
    note would fail. Checked before writing; such a note is not written.

    Raises:
        RenderError: Naming the block and the line.
    """
    for block_id, text in blocks.items():
        for line in lines(text):
            if marker_like(line):
                raise RenderError(f"{note.name}: generated {block_id} text has a line that reads as a "
                                  f"marker: {line.strip()!r}; not written")


def read_note(note: Path) -> str:
    """The note's exact text: newline="" keeps CR and CRLF in your text as written."""
    with note.open(encoding="utf-8", newline="") as fh:
        return fh.read()


def parse(note: Path, ids: Sequence[str] = MACHINE_IDS, optional: Sequence[str] = (),
          text: Optional[str] = None) -> ParsedNote:
    """`text`, when given, is the note's content already read (pass C reads each hub once)."""
    content = read_note(note) if text is None else text
    frontmatter, body = split_frontmatter(content, note)
    return ParsedNote(frontmatter, body, find_markers(body, note, ids, optional))


def _block(content: str) -> str:
    return f"{content}\n" if content else ""


def _related_block(related: str) -> str:
    return f"{begin('related')}\n{_block(related)}{end('related')}\n"


def new_note(frontmatter: str, head: str, tail: str, related: Optional[str] = None) -> str:
    """`related` None writes no related block (none until a model is configured)."""
    return (
        f"---\n{frontmatter}---\n\n"
        f"{begin('head')}\n{_block(head)}{end('head')}\n\n"
        f"{PERSIST_BLOCK}\n\n"
        f"{begin('tail')}\n{_block(tail)}{end('tail')}\n"
        + (f"\n{_related_block(related)}" if related is not None else "")
    )


def insert_related(body: str, related: str, note: Path) -> str:
    """A note without a related block gets one directly after the `MACHINE:END id=tail` line, only
    when that line occurs exactly once.

    Raises:
        RenderError: Otherwise; the note is not written (never rewrite on ambiguity).
    """
    marker = end("tail")
    body_lines = lines(body)
    hits = [i for i, line in enumerate(body_lines) if line.strip() == marker]
    if len(hits) != 1:
        raise RenderError(f"{note.name}: {marker} occurs {len(hits)} times; related block not inserted")
    at = hits[0]
    if not body_lines[at].endswith("\n"):
        body_lines[at] += "\n"
    body_lines.insert(at + 1, f"\n{_related_block(related)}")
    return "".join(body_lines)


def splice(parsed: ParsedNote, frontmatter: str, blocks: Dict[str, str], note: Path,
           persist_block: str = PERSIST_BLOCK, persist_after: str = "head") -> str:
    """Replace machine block contents in place, back to front so offsets stay valid."""
    body = parsed.body
    for block_id, (start, stop) in sorted(parsed.spans.items(), key=lambda kv: -kv[1][0]):
        if block_id not in blocks:
            continue   # a block this render does not own (related while no model is set) stays as it is
        body = body[:start] + _block(blocks[block_id]) + body[stop:]
    if "<!-- PERSIST:BEGIN -->" not in body and not _outside_blocks(body, find_markers(
            body, note, (), tuple(parsed.spans))).strip():
        # Create the persist zone once, directly after the first machine block, only when nothing
        # sits outside the machine blocks. Text there with its markers deleted is still your zone.
        # Found by its line, not by text plus "\n", so a CRLF note's marker line is found as well.
        at = 0
        for line in lines(body):
            at += len(line)
            if line.strip() == end(persist_after):
                break
        else:
            raise RenderError(f"{note.name}: {end(persist_after)} not found; persist zone not created")
        body = body[:at] + "\n" + persist_block + "\n" + body[at:]
        logger.info("%s: persist zone was absent, created", note.name)
    return f"---\n{frontmatter}---\n{body}"


def _outside_blocks(body: str, spans: Dict[str, Tuple[int, int]]) -> str:
    """The body with every machine block, its marker lines included, cut out."""
    cuts = []
    for start, stop in spans.values():
        begin_at = body.rfind("\n", 0, max(start - 1, 0)) + 1
        end_at = body.find("\n", stop)
        cuts.append((begin_at, len(body) if end_at == -1 else end_at + 1))
    out, at = [], 0
    for begin_at, end_at in sorted(cuts):
        out.append(body[at:begin_at])
        at = end_at
    return "".join(out) + body[at:]


def write_atomic(path: Path, content: str) -> None:
    """Temp file, fsync, then rename over the target: a kill or a power cut leaves the old file
    or the new one, never half of either. newline="" writes the text's own line endings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def write_if_changed(note: Path, content: str, current: Optional[str] = None) -> bool:
    """Atomic write, skipped when bytes are identical (re-runs leave mtimes alone). `current` is the
    file's text when the caller has just read it, so it is not read again."""
    if current is None and note.exists():
        current = read_note(note)
    if current == content:
        return False
    write_atomic(note, content)
    return True
