"""Locate and check one attachment's file. Reads and hashes only; never writes.

Path resolution, in order (what the local API was observed to return):
1. links.enclosure.href, a file:// URL Zotero builds from the file it actually
   finds. Present for every stored file in the library; Zotero omits it when the
   file is missing on disk.
2. linked_file attachments: data.path, an absolute path, or "attachments:<rel>"
   relative to Zotero's linked-attachment base directory, which the API does not
   report, so such a path is recorded but not resolved.
3. imported_file / imported_url: <zotero_data_dir>/storage/<attachment key>/<data.filename>,
   Zotero's storage layout. Used when the enclosure is absent, i.e. a missing file.
linked_url attachments are web links with no file.
"""

import hashlib
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..preflight import PreflightError, is_mime_wrapped, read_bytes, sha256 as sha256_bytes

HEAD_BYTES = 64 * 1024        # enough to reach past any MIME wrapper header to %PDF-
CHUNK = 1024 * 1024
STORED_MODES = ("imported_file", "imported_url")
FILE_MODES = STORED_MODES + ("linked_file",)


def is_pdf(data: Dict[str, Any]) -> bool:
    filename = data.get("filename") or data.get("path") or ""
    return data.get("contentType") == "application/pdf" or filename.lower().endswith(".pdf")


def resolve_path(att: Dict[str, Any], zotero_dir: Path) -> Tuple[Optional[str], Optional[str]]:
    """(path, source) for an attachment's file; (None, None) for a link without a file."""
    data = att["data"]
    enclosure = att.get("links", {}).get("enclosure")
    if enclosure and enclosure.get("href", "").startswith("file://"):
        return urllib.parse.unquote(urllib.parse.urlparse(enclosure["href"]).path), "links.enclosure"
    mode = data.get("linkMode")
    if mode == "linked_file":
        raw = data.get("path")
        if not raw:
            return None, "data.path (empty)"
        if raw.startswith("attachments:"):
            return raw, "data.path (relative to base directory, unresolved)"
        return raw, "data.path"
    if mode in STORED_MODES and data.get("filename"):
        return str(zotero_dir / "storage" / att["key"] / data["filename"]), "storage/<key>/<filename>"
    return None, None


def _hash(path: str) -> Tuple[str, bytes]:
    """sha256 of the file and its first HEAD_BYTES, read once."""
    digest = hashlib.sha256()
    head = b""
    with Path(path).open("rb") as fh:          # read-only handle; storage is never written
        while chunk := fh.read(CHUNK):
            if len(head) < HEAD_BYTES:
                head += chunk[:HEAD_BYTES - len(head)]
            digest.update(chunk)
    return digest.hexdigest(), head


def check_file(path: Optional[str], pdf: bool, previous: Optional[Dict[str, Any]] = None,
               zotero_version: Optional[int] = None) -> Dict[str, Any]:
    """Existence, size and modification time for every file; sha256 and the two header checks for PDFs
    only. A PDF's stored hash and header checks are reused while its
    Zotero version, size and modification time are those of `previous`, its record from the last
    inventory."""
    result: Dict[str, Any] = {"exists": False, "size": None, "mtime_ns": None, "sha256": None,
                              "starts_with_pdf": None, "mime_wrapped": None, "sha256_read": None}
    if path is None or path.startswith("attachments:"):
        result["exists"] = None          # unknown: no resolvable path
        return result
    p = Path(path)
    if not p.is_file():
        return result
    stat = p.stat()
    result.update(exists=True, size=stat.st_size, mtime_ns=stat.st_mtime_ns)
    if not pdf:
        return result
    if (previous and previous.get("sha256") and previous.get("zotero_version") == zotero_version
            and previous.get("size") == stat.st_size and previous.get("mtime_ns") == stat.st_mtime_ns):
        result.update(sha256=previous["sha256"], starts_with_pdf=previous.get("starts_with_pdf"),
                      mime_wrapped=previous.get("mime_wrapped"))
        # An inventory from before sha256_read has none: computed once here (cheap unless wrapped).
        result["sha256_read"] = previous["sha256_read"] if "sha256_read" in previous else \
            _read_hash(path, previous["sha256"], bool(previous.get("mime_wrapped")))
        return result
    sha, head = _hash(path)
    wrapped = is_mime_wrapped(head)
    result.update(sha256=sha, starts_with_pdf=head.startswith(b"%PDF-"), mime_wrapped=wrapped,
                  sha256_read=_read_hash(path, sha, wrapped))
    return result


def _read_hash(path: str, sha: str, wrapped: bool) -> Optional[str]:
    """`sha256_read`: the hash of the bytes a session reads. The file's own hash
    unless MIME-wrapped; for a wrapped file, the hash of the repaired bytes, or None when it cannot be
    repaired (ingest then fails it at preflight, so there is nothing to compare)."""
    if not wrapped:
        return sha
    try:
        with Path(path).open("rb") as fh:          # read-only handle; storage is never written
            return sha256_bytes(read_bytes(fh.read()))
    except (OSError, PreflightError):
        return None


def attachment_record(att: Dict[str, Any], zotero_dir: Path,
                      previous: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    data = att["data"]
    path, source = resolve_path(att, zotero_dir)
    pdf = is_pdf(data)
    return {
        "attachment_key": att["key"],
        "zotero_version": att.get("version"),
        "link_mode": data.get("linkMode"),
        "content_type": data.get("contentType"),
        "filename": data.get("filename"),
        "path": path,
        "path_source": source,
        "is_pdf": pdf,
        **check_file(path, pdf, previous if previous and previous.get("path") == path else None, att.get("version")),
    }
