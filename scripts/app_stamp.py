"""Stamp the app's build into the copy of app/zotwise.html that is published.

The app is published by copying app/zotwise.html to data/.app_publish.html in the main checkout and publishing
that copy as index.html. This step writes that copy with the commit it is published from and the date, in place of
the page's unstamped build line, so the app's Settings can say which zotwise it was built from and whether that is
behind the repository. The page in the repository is never changed, so it stays unstamped.

    uv run python scripts/app_stamp.py             # writes <main checkout>/data/.app_publish.html
    uv run python scripts/app_stamp.py --out PATH  # writes PATH instead

It refuses (exit 1) while app/zotwise.html has changes not committed, since the stamp would name a commit that
does not hold the page; `--allow-changes` stamps it anyway.
"""

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "app" / "zotwise.html"
# The page's build line as committed; the stamp replaces exactly this.
MARK = 'const APP_BUILD = { commit: "", date: "", app_sha256: "" };'


def stamp(page: Path, out: Path, commit: str, date: str) -> None:
    """Write `page` to `out` with its build line naming `commit`, `date` and the sha256 of the page as it is in
    the repository (before this stamp), which the status reports for the page now: they differ only when the page
    itself changed, so a later commit elsewhere does not ask for a republish. Refuses a page without the line."""
    raw = page.read_bytes()
    text = raw.decode("utf-8")
    if text.count(MARK) != 1:
        raise ValueError(f"{page} has no unstamped build line ({MARK})")
    out.parent.mkdir(parents=True, exist_ok=True)
    build = json.dumps({"commit": commit, "date": date, "app_sha256": hashlib.sha256(raw).hexdigest()})
    out.write_text(text.replace(MARK, f"const APP_BUILD = {build};"), encoding="utf-8")


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout.strip()


def _main_checkout() -> Path:
    """The main checkout, also when this runs in a worktree: the folder that holds the shared git folder."""
    return Path(_git("rev-parse", "--path-format=absolute", "--git-common-dir")).parent


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="scripts/app_stamp.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--out", type=Path, help="where to write the stamped copy (default: data/.app_publish.html in "
                                             "the main checkout)")
    p.add_argument("--allow-changes", action="store_true",
                   help="stamp even while app/zotwise.html has changes not committed")
    args = p.parse_args(argv)
    try:
        commit = _git("rev-parse", "HEAD")
        changed = _git("status", "--porcelain", "--", str(PAGE.relative_to(ROOT)))
        out = args.out or _main_checkout() / "data" / ".app_publish.html"
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"error: could not read the commit with git: {exc}", file=sys.stderr)
        return 1
    if changed and not args.allow_changes:
        print("error: app/zotwise.html has changes not committed; commit them first (or pass --allow-changes)",
              file=sys.stderr)
        return 1
    try:
        stamp(PAGE, out, commit, datetime.now().astimezone().isoformat(timespec="seconds"))
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    # The installed app compares its stamp with the page in the folder Setup points at, the main checkout. Stamped
    # from a worktree whose page main does not have yet, it would say the page changed at once.
    try:
        main_page = _main_checkout() / "app" / "zotwise.html"
        if main_page.resolve() != PAGE.resolve() and main_page.read_bytes() != PAGE.read_bytes():
            print(f"warning: {main_page} differs from the page stamped here ({PAGE}); until the main checkout has "
                  f"this page, the app's Settings will say the page changed since it was published", file=sys.stderr)
    except (OSError, subprocess.CalledProcessError):
        pass
    print(f"Stamped app build {commit[:7]} into {out}; publish that file as index.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
