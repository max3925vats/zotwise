"""The hub notes: the notes of the `Backlog` and `Backfill` folders that list triaged papers, one note per hub.

One function names them for every reader (the ticks, the box pass, the index), so none of them can take in the two
other kinds of note in those folders: the calibration notes, whose boxes are verdicts, and the list of published
versions of library preprints, whose lines carry paper tags but name papers the library already holds.
"""

from pathlib import Path
from typing import List, Sequence

from .library_preprints import BACKLOG_NOTE

BACKLOG_FOLDER, BACKFILL_FOLDER = "Backlog", "Backfill"
FOLDERS = (BACKLOG_FOLDER, BACKFILL_FOLDER)
CALIBRATION_PREFIX = "Calibration "


def hub_notes(discovery: Path, folders: Sequence[str] = FOLDERS) -> List[Path]:
    """The hub notes under the Discovery folder, folder by folder, by name; none for a folder that is missing."""
    out: List[Path] = []
    for name in folders:
        folder = discovery / name
        if folder.is_dir():
            out += sorted(p for p in folder.iterdir()
                          if p.suffix == ".md" and p.is_file() and not p.name.startswith((".", CALIBRATION_PREFIX))
                          and p.name != BACKLOG_NOTE)
    return out


__all__ = ["BACKFILL_FOLDER", "BACKLOG_FOLDER", "CALIBRATION_PREFIX", "FOLDERS", "hub_notes"]
