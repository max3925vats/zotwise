"""`zotwise check [--items KEY ...] [--dry-run] [--suspects]` and `zotwise check calibrate`.

    zotwise check calibrate [--sample N] [--min-chars N] [--max-bad-share F]
                                            # reads the library, writes data/checks/calibration.*
    zotwise check [--items KEY ...]        # row checks of what changed; takes the library lock
    zotwise check --dry-run                # what would be checked; writes nothing but its run log
    zotwise check --suspects               # suspect keys only, one per line
"""

import logging
import sys
from typing import List, Optional, TextIO

from ..cli_args import Parser
from .pool import worker_count
from ..config import ConfigError, load_config
from ..console import alert, log_only
from ..render.errors import RenderError
from .calibrate import run_calibration
from .calibrate_report import MAX_BAD_SHARE, MIN_CHARS, write_outputs

logger = logging.getLogger(__name__)


def calibrate_main(argv: List[str], out: TextIO) -> int:
    """Reads the library and writes only its two report files: no lock and no run log, since nothing else reads
    those files while it runs."""
    parser = Parser(prog="zotwise check calibrate",
                                     description="Score every calibration set; apply no threshold.")
    parser.add_argument("--sample", type=int, metavar="N", help="papers sampled with the seeded RNG (default all)")
    parser.add_argument("--min-chars", type=int, default=MIN_CHARS, metavar="N",
                        help=f"pages shorter count as unreadable in the rates (default {MIN_CHARS})")
    parser.add_argument("--max-bad-share", type=float, default=MAX_BAD_SHARE, metavar="F",
                        help=f"pages with a larger U+FFFD and private-use share count as unreadable (default {MAX_BAD_SHARE})")
    args = parser.parse_args(argv)
    if args.sample is not None and args.sample < 2:
        parser.error("--sample must be at least 2 (the random pair needs another paper)")
    try:
        cfg = load_config()
    except ConfigError as exc:
        alert(f"{exc}", out)
        return 1
    try:
        cal = run_calibration(cfg.data_dir, args.sample, workers=worker_count(cfg.check_workers),
                              known_bad=cfg.check_known_bad)
    except (FileNotFoundError, RenderError) as exc:
        alert(f"Calibration not run: {exc}", out)
        return 1
    md, tsv = write_outputs(cal, cfg.data_dir / "checks", args.min_chars, args.max_bad_share)
    out.write(f"Calibration: {cal.papers} papers, {len(cal.cases)} cases, seed {cal.seed}, "
              f"{len(cal.skipped)} skipped\nReport: {md}\nCases: {tsv}\n")
    return 0


def check_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    if argv[:1] == ["calibrate"]:
        logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s", stream=sys.stderr)
        # Calibration keeps no run log, so the PDF readers' notices about malformed files are dropped rather than
        # printed once per paper; the text they recover is scored as usual.
        for handler in logging.getLogger().handlers:
            handler.addFilter(lambda record: not log_only(record))
        return calibrate_main(argv[1:], out)
    from .run import run_main
    return run_main(argv, out)
