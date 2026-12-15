"""When the configured vault was last rendered successfully, and by what.

Every step that renders the configured vault (the plain `all`, `render` and `hubs`, and the corpus render that
ingest, summaries and the weekly run go through) records its success here, so `last render` on the status is
the last render that worked. The newest `all` log cannot say that: a failed run writes its log too, and the other
render steps write none of that name. A failed render, a dry run, a single-file render (`render X.json`) and a
comparison render (another vault) leave the record as it was.
"""

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

__all__ = ["FILE", "read", "record"]

FILE = "last_render.json"


def record(data_dir: Path, by: str) -> None:
    """Writes {"at": local ISO time, "by": the step} atomically (a reader never sees half a file)."""
    path = data_dir / FILE
    data_dir.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"at": datetime.now().astimezone().isoformat(timespec="seconds"), "by": by}) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


def read(data_dir: Path) -> Optional[Dict[str, Any]]:
    """The record, or None before the first recorded render or when the file cannot be read."""
    try:
        got = json.loads((data_dir / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) and got.get("at") else None
