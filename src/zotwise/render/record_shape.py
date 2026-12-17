"""Whether a corpus record that parses as a JSON object can be read by the corpus-wide passes.

Pass A (concepts and note names) and pass C (hub rows) read every record, so a field of the wrong shape in one of
them (a hand edit or an old record: `concepts` written as a list, `bib` as a string) would stop the pass for the
whole library. Such a record is treated like one that will not parse: skipped and named, its note left as it is,
and its concepts kept from the corpus database when that has them. The check runs the passes' own reads, so it
refuses exactly what they cannot read and nothing more.
"""

from typing import Any, Dict, Optional

from .concepts import record_occurrences
from .zotero_meta import Snapshot, paper_view

# What a field of the wrong shape raises in those reads: a list or string where a mapping is read with `.get`,
# a number where a list is iterated, a mapping that will not convert.
SHAPE_ERRORS = (TypeError, AttributeError, KeyError, ValueError)


def shape_problem(key: str, record: Dict[str, Any], snapshot: Optional[Snapshot] = None) -> Optional[str]:
    """Why passes A and C cannot read this record, or None when they can."""
    try:
        record_occurrences(key, record)
        paper_view(key, record, snapshot or {})
    except SHAPE_ERRORS as exc:
        return f"a field has the wrong shape ({type(exc).__name__}: {exc})"
    return None
