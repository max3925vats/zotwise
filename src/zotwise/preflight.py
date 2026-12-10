"""MIME-wrapper detection and repair for a PDF's bytes.

Ingest repairs the temp copy of a Zotero PDF with these; Zotero storage is never touched. The
standalone preflight over data/papers/ and its pdf_manifest.json are retired:
the papers/ folder is gone and the one-time migration that read the manifest is done. Stdlib only.

Only the known MIME multipart form-data wrapper (a PDF saved from a web form) is ever cut. Any other
stray bytes stop for a human decision.
"""

import hashlib
from typing import Any, Dict, Optional

PREVIEW_BYTES = 256


class PreflightError(Exception):
    """A file or manifest state that must stop the batch."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _preview(segment: bytes) -> str:
    """Printable, deterministic rendering of stripped bytes for a human reader."""
    return segment[:PREVIEW_BYTES].decode("latin-1").encode("unicode_escape").decode("ascii")


def _mime_boundary(leading: bytes) -> Optional[bytes]:
    """The boundary token if `leading` is a multipart form-data part header, else None.

    Recognized only when it opens with a `--boundary` line and carries a
    Content-Disposition header: the known pattern of a PDF saved from a web form.
    """
    first_line = leading.split(b"\r\n", 1)[0].split(b"\n", 1)[0]
    if first_line.startswith(b"--") and len(first_line) > 2 and b"Content-Disposition" in leading:
        return first_line[2:]
    return None


def is_mime_wrapped(data: bytes) -> bool:
    """True if the bytes before %PDF- are the known multipart form-data wrapper. Detection only.

    `data` may be just the head of a file, as long as it reaches past the %PDF- header.
    """
    start = data.find(b"%PDF-")
    return start > 0 and _mime_boundary(data[:start]) is not None


def plan_repair(data: bytes) -> Optional[Dict[str, Any]]:
    """Return None for a clean PDF, or the slice to keep plus strip records.

    Only the known MIME multipart wrapper is ever cut. Any other stray bytes stop
    for a human decision: cutting unidentified bytes off a PDF (e.g. content after
    the last %%EOF in a linearized or appended file) is not a repair.

    Raises:
        PreflightError: No %PDF- header or %%EOF, or bytes outside them that are not
            a recognized MIME wrapper.
    """
    start, eof = data.find(b"%PDF-"), data.rfind(b"%%EOF")
    if start < 0 or eof < 0:
        raise PreflightError("no %PDF- header or no %%EOF marker; not a repairable PDF")
    # Cut up to the end of the last %%EOF.
    # Trailing whitespace only is normal PDF line ending and is left alone.
    end = eof + len(b"%%EOF")
    leading, trailing = data[:start], data[end:]
    if start == 0 and not trailing.strip():
        return None
    boundary = _mime_boundary(leading) if leading else None
    # A closing boundary is the same token as the opening one, followed by "--".
    closes = not trailing.strip() or trailing.strip() == b"--" + (boundary or b"\0") + b"--"
    if boundary is None or not closes:
        unknown = []
        if leading and boundary is None:
            unknown.append(("leading", 0, leading))
        if trailing.strip() and not closes:
            unknown.append(("trailing", end, trailing))
        detail = "; ".join(f"{w} bytes at offset {o}, length {len(s)}, preview {_preview(s)!r}" for w, o, s in unknown)
        raise PreflightError(f"unrecognized bytes outside %PDF-..%%EOF, not repairing: {detail}")
    stripped = [_strip_record(leading, "leading", 0, "MIME multipart form-data header")]
    if trailing.strip():
        stripped.append(_strip_record(trailing, "trailing", end, "MIME multipart closing boundary"))
    else:
        end = len(data)
    return {"keep": (start, end), "stripped": stripped}


def read_bytes(data: bytes) -> bytes:
    """The bytes a session reads from a file's bytes: the repaired PDF for a MIME-wrapped file, else the bytes
    as they are. The one copy of this rule, shared by ingest, ask, the
    inventory's `sha256_read` and the checks.

    Raises:
        PreflightError: A MIME-wrapped file that cannot be repaired.
    """
    if not is_mime_wrapped(data[:64 * 1024]):
        return data
    plan = plan_repair(data)
    if plan is None:
        return data
    start, end = plan["keep"]
    return data[start:end]


def _strip_record(segment: bytes, where: str, offset: int, description: str) -> Dict[str, Any]:
    return {
        "where": where, "offset": offset, "length": len(segment), "sha256": sha256(segment),
        "description": description, "preview": _preview(segment),
    }
