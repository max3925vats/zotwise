"""Page images for the equations fill session.

Each needed page is rendered once per session by `pdftoppm -r 150 -f N -l N -png`, from a temp copy of the
Zotero PDF (repaired there when MIME-wrapped, as ingest and `pdf_pages` do); Zotero storage is only read.
pdftoppm (poppler) is found on PATH or in Homebrew's folders, since a launchd agent's PATH has neither.
"""

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Optional

from ..preflight import PreflightError, is_mime_wrapped, plan_repair
from .store import DPI

# A launchd agent (the weekly run) starts with a short PATH; Homebrew installs poppler here.
SEARCH_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")
TIMEOUT_S = 120


class ToolMissing(Exception):
    """pdftoppm is not installed: no session can be given its pages."""


class PageError(Exception):
    """One page could not be rendered (the PDF unreadable, the page past its end)."""


# (pdf, page, png path to write): tests pass a fake; production renders with pdftoppm.
PageRenderer = Callable[[Path, int, Path], None]


def find_pdftoppm() -> Path:
    """pdftoppm on PATH, else in Homebrew's bin folders. Raises ToolMissing with what to install."""
    found = shutil.which("pdftoppm")
    if found:
        return Path(found)
    for folder in SEARCH_DIRS:
        candidate = Path(folder) / "pdftoppm"
        if candidate.is_file():
            return candidate
    raise ToolMissing("pdftoppm not found on PATH or in /opt/homebrew/bin or /usr/local/bin: install poppler "
                      "(`brew install poppler`); nothing run")


def _temp_copy(pdf: Path, tmp: Path) -> Path:
    """A copy of the Zotero file in `tmp`, repaired when MIME-wrapped."""
    copy = tmp / "source.pdf"
    try:
        shutil.copyfile(pdf, copy)
    except OSError as exc:
        raise PageError(f"PDF missing or unreadable: {type(exc).__name__}") from None
    data = copy.read_bytes()
    if is_mime_wrapped(data[:64 * 1024]):
        try:
            repair = plan_repair(data)
        except PreflightError as exc:
            raise PageError(f"PDF could not be repaired: {exc}") from None
        if repair is not None:
            start, end = repair["keep"]
            copy.write_bytes(data[start:end])
    return copy


def pdftoppm_renderer(tool: Optional[Path] = None) -> PageRenderer:
    """The production renderer. Resolves pdftoppm now, so a missing tool fails before any session."""
    exe = tool or find_pdftoppm()

    def render(pdf: Path, page: int, png: Path) -> None:
        with tempfile.TemporaryDirectory(prefix="zotwise-page-") as tmp_name:
            tmp = Path(tmp_name)
            copy = _temp_copy(pdf, tmp)
            argv = [str(exe), "-r", str(DPI), "-f", str(page), "-l", str(page), "-png", str(copy), str(tmp / "page")]
            try:
                done = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise PageError(f"pdftoppm did not finish: {type(exc).__name__}") from None
            # pdftoppm pads the page number in the file name to the page count's width; one page, one file.
            made = sorted(tmp.glob("page*.png"))
            if done.returncode != 0 or len(made) != 1:
                last = (done.stderr or "").strip().splitlines()[-1:] or [f"exit {done.returncode}"]
                raise PageError(f"pdftoppm page {page}: {last[0]}")
            png.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(made[0]), png)
    return render
