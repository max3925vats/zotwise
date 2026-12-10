"""The attachment gate for an ingest run: a wrong PDF is held before any session is spent on it.

Run in extract_one on the repaired temp copy, after the shared-PDF hold and before the session: a PDF whose
first two pages carry neither the Zotero DOI nor the title is held as `wrong_pdf`, with no session spent.
A PDF accepted by `zotwise ingest release` (its `sha256_read`) passes without the check.
"""

import logging
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..checks.attachments import check_attachment, thresholds
from ..checks.pages import PdfUnavailable, read_text
from ..preflight import sha256
from ..config import Config
from .extract import Gate

logger = logging.getLogger(__name__)

GATE_SKIPPED = ("Attachment gate: title step skipped, check_title_threshold and the unreadable cut-offs are not "
                "set yet (they come from `zotwise check calibrate`)")


def make_gate(cfg: Config, items: Dict[str, Dict[str, Any]],
              released: Optional[Dict[str, str]] = None) -> Optional[Gate]:
    """The gate for this run, or None while its thresholds are unset. `released` maps a key to the PDF hash
    `ingest release` accepted for it (state.attachment_releases)."""
    t = thresholds(cfg)
    if t is None:
        return None

    def gate(key: str, pdf: Path) -> Optional[Tuple[str, Optional[float]]]:
        item = items.get(key)
        if item is None:
            return None
        try:
            data = pdf.read_bytes()
        except OSError as exc:
            logger.warning("%s: attachment gate could not read the PDF, passed: %s", key, exc)
            return None
        # The temp copy is the repaired file, so its hash is the paper's sha256_read.
        if (released or {}).get(key) == sha256(data):
            logger.info("%s: attachment gate passed, PDF released by ingest release", key)
            return None
        try:
            text = read_text(data, max_pages=2)
        except (PdfUnavailable, OSError) as exc:
            # Not this check's call: the session reads the file as it is, and its own failure is counted there.
            logger.warning("%s: attachment gate could not read the PDF, passed: %s", key, exc)
            return None
        result = check_attachment(item, text, t)
        return result.outcome, result.score

    return gate
