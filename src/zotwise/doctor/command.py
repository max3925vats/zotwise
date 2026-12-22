"""`zotwise doctor`: is this install ready? One line per check, ok, warn, fail or skipped; exit 1 on any fail.

    zotwise doctor              # every check, Zotero's local API included
    zotwise doctor --no-zotero  # the same without the Zotero checks (the claude sign-in is still checked)
    zotwise doctor --json       # one JSON object: every check and the summary

Read only (the writable-folder checks make one temporary file and remove it), no network beyond localhost, no
model session.
"""

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO

from ..cli_args import command_parser
from ..config import CONFIG_PATH, REPO_ROOT
from ..console import result, say
from ..help_text import help_for
from . import checks as c
from . import discovery_checks as dc

logger = logging.getLogger(__name__)


def run_checks(offline: bool, probes: c.Probes, config_path: Path = CONFIG_PATH,
               root: Path = REPO_ROOT) -> List[c.Check]:
    """Every check in order; those that need a parsed config are skipped when it does not parse."""
    out = c.python_and_package() + c.modules()
    config_checks, cfg = c.config(config_path)
    out += config_checks
    out.append(c.claude_cli(probes, cfg))
    out.append(c.claude_login(probes))
    out += c.skills(cfg, root)
    if cfg is None:
        return out
    out += [c.writable("vault_root", cfg.vault_root), c.writable("data_dir", cfg.data_dir),
            c.zotero(cfg, probes, offline), c.arxiv_contact(cfg)]
    out += dc.reference(cfg) + dc.add_collection(cfg, probes, offline)
    out += c.stale_locks(cfg.data_dir, probes) + [c.weekly_run(cfg, probes)] + c.logs(cfg) + c.optional(cfg, probes)
    return out


def summary(found: List[c.Check]) -> str:
    counts = {s: sum(x.status == s for x in found) for s in (c.OK, c.WARN, c.FAIL, c.SKIPPED)}
    text = f"doctor: {counts[c.OK]} ok, {counts[c.WARN]} warn, {counts[c.FAIL]} fail"
    return text + (f", {counts[c.SKIPPED]} skipped" if counts[c.SKIPPED] else "")


def as_json(found: List[c.Check]) -> Dict[str, Any]:
    """Every check and the summary as one object, for --json and the chat tool."""
    counts = {s: sum(x.status == s for x in found) for s in (c.OK, c.WARN, c.FAIL, c.SKIPPED)}
    return {"schema": 1, "checks": [{"status": x.status, "name": x.name, "detail": x.detail, "fix": x.fix}
                                     for x in found],
            "summary": {**counts, "text": summary(found), "ready": counts[c.FAIL] == 0}}


def doctor_main(argv: List[str], out: Optional[TextIO] = None, probes: Optional[c.Probes] = None,
                config_path: Path = CONFIG_PATH, root: Path = REPO_ROOT) -> int:
    out = out or sys.stdout
    line, examples = help_for("zotwise doctor")
    p = command_parser("zotwise doctor", line, examples)
    p.add_argument("--no-zotero", action="store_true",
                   help="skip only the Zotero checks (for when Zotero is closed); the claude sign-in is still checked")
    # The old name, still taken: older notes and bug reports say it. Hidden, so the help names one way.
    p.add_argument("--offline", dest="no_zotero", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--json", action="store_true", help="one JSON object: every check and the summary")
    args = p.parse_args(argv)
    found = run_checks(args.no_zotero, probes or c.Probes(), config_path, root)
    failed = any(x.status == c.FAIL for x in found)
    if args.json:
        out.write(json.dumps(as_json(found), ensure_ascii=False, indent=2) + "\n")
        return 1 if failed else 0
    for check in found:
        say(check.line(), out)
    text = summary(found)
    # The last line, the one --quiet keeps.
    say(text, out)
    result(text, out)
    return 1 if failed else 0
