"""Slimming one stream-json session transcript.

A transcript's bulk is what Claude's tools returned to it: the PDF pages, images and files its Read calls
brought back, kept twice in each `user` event (the `tool_result` block's `content` and the CLI's own copy in
the event's top-level `tool_use_result`). All of it can be rebuilt from the PDF, and nothing that reads a
transcript afterwards looks at it: classification, the reclassify commands, pages read, the usage reading and
the experiment reports read system and result events, assistant messages and their `tool_use` inputs, usage and
rate-limit events, refusal and login markers, the timeout line, and each tool result's `tool_use_id` and
`is_error`. Slimming keeps all of that and replaces the returned content with a marker giving its length.

The ask eval's transcripts are the exception: its checks read the links each tool returned, so they are
never slimmed (the inventory leaves their folder out).

Every line is kept, in order. A line that is not JSON (stderr shares the file) is kept byte for byte, as is any
line with nothing to slim. The slimmed file replaces the original atomically and keeps its modification time,
since the usage reading picks the newest log by it and the reclassify commands fall back to it as the session's
end. A slimmed transcript has nothing left to slim, so slimming it again leaves it unchanged.
"""

import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

MARK = "slimmed"
TOOL_RESULT = "tool_result"
CLI_COPY = "tool_use_result"
# Cheap filters before parsing: a line naming neither key has nothing to slim.
_NEEDLES = (TOOL_RESULT.encode(), CLI_COPY.encode())
# The parts of a tool_result block that are kept as they are.
_KEPT = ("type", "tool_use_id", "is_error")


@dataclass(frozen=True)
class Slimmed:
    """One transcript's size before and after slimming (equal when there was nothing to slim)."""

    path: Path
    before: int
    after: int

    @property
    def saved(self) -> int:
        return self.before - self.after


def is_mark(value: Any) -> bool:
    """The marker a slimmed content is replaced by."""
    return isinstance(value, dict) and value.get(MARK) is True and set(value) == {MARK, "chars"}


def mark(value: Any) -> Dict[str, Any]:
    """The marker for one returned content: its length in characters (as JSON when it is not a string)."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return {MARK: True, "chars": len(text)}


def _slim_event(event: Dict[str, Any]) -> bool:
    """Slims a `user` event in place; True when anything changed."""
    changed = False
    message = event.get("message")
    raw = message.get("content") if isinstance(message, dict) else None
    content: List[Any] = raw if isinstance(raw, list) else []
    for i, block in enumerate(content):
        if not isinstance(block, dict) or block.get("type") != TOOL_RESULT:
            continue
        if is_mark(block.get("content")) and set(block) <= {*_KEPT, "content"}:
            continue
        slim = {k: block[k] for k in _KEPT if k in block}
        slim["content"] = block["content"] if is_mark(block.get("content")) else mark(block.get("content"))
        content[i] = slim
        changed = True
    if CLI_COPY in event and not is_mark(event[CLI_COPY]):
        event[CLI_COPY] = mark(event[CLI_COPY])
        changed = True
    return changed


def slim_line(line: bytes) -> bytes:
    """One transcript line, slimmed; the same bytes when there is nothing to slim or it is not a JSON event."""
    body = line.rstrip(b"\r\n")
    if not body.lstrip().startswith(b"{") or not any(n in body for n in _NEEDLES):
        return line
    try:
        event = json.loads(body)
    except ValueError:
        return line         # stderr, or an event cut short by a kill: kept as it is
    if not isinstance(event, dict) or event.get("type") != "user" or not _slim_event(event):
        return line
    return json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + line[len(body):]


def measure(path: Path) -> Slimmed:
    """What slimming `path` would leave, without writing anything."""
    before = after = 0
    with path.open("rb") as fh:
        for line in fh:
            before += len(line)
            after += len(slim_line(line))
    return Slimmed(path, before, after)


def slim_file(path: Path) -> Slimmed:
    """Slims `path` in place: written to a temporary file beside it, then moved over it, keeping its mode and
    modification time. A transcript with nothing to slim is not rewritten.

    Raises:
        OSError: When the file cannot be read or the slimmed copy cannot be written; the original is untouched.
    """
    stat = path.stat()
    before = after = 0
    changed = False
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".slim", dir=path.parent)
    tmp = Path(name)
    try:
        with path.open("rb") as src, os.fdopen(fd, "wb") as dst:
            for line in src:
                slim = slim_line(line)
                changed = changed or slim is not line
                before, after = before + len(line), after + len(slim)
                dst.write(slim)
            dst.flush()
            os.fsync(dst.fileno())
        if not changed:
            tmp.unlink()
            return Slimmed(path, before, before)
        shutil.copymode(path, tmp)
        os.utime(tmp, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return Slimmed(path, before, after)


def slim_after_session(log: Path, keep_full: bool) -> Optional[Slimmed]:
    """Slims a finished session's transcript once the run has read it, unless config keeps transcripts full.
    A failure is a warning, never the session's outcome: the full transcript stays."""
    if keep_full or not log.is_file():
        return None
    try:
        return slim_file(log)
    except OSError as exc:
        logger.warning("transcript %s kept full: %s: %s", log.name, type(exc).__name__, exc)
        return None
