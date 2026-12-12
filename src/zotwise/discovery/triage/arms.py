"""The arms of the triage redesign test, each run with `triage-trial --sample NAME --variant B|C|D` on a sample
drawn from reading ticks:

- B: today's inputs (hub list, hub options, examples from the labels).
- C: as B, with the reading ticks as examples too: read as `saved`, not read as `passed`.
- D: as C, judged against an interests file (`triage_interests_file`) in place of the hubs: the file goes into each
  batch as interests.md, and no hubs.tsv and no hub options are sent.

In every arm the sample's own papers are never anyone's example, from the labels, the ticks or the library (a
sample paper added to the library since shows up there by its DOI). An interests file is versioned by name and
frozen once in use: D records each run's file name and content hash and refuses to go on with a file whose
content differs from the one the arm started with.
"""

import hashlib
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO, Tuple

from ...config import Config
from ...console import say
from ..ticks import ensure_table
from .context import Context, Interests, TriageError, load_context
from .examples import Extra
from .inputs import two_verdicts

ARMS = ("B", "C", "D")
WITH_TICKS = ("C", "D")


def tick_pools(conn: sqlite3.Connection, leave_out: Sequence[int]) -> Tuple[frozenset, frozenset]:
    """(read, not read) cand_ids over every tick list, without the sample; ticked in any list counts as read."""
    ensure_table(conn)
    read: Dict[int, bool] = {}
    for cid, r in conn.execute("SELECT cand_id, read FROM reading_ticks"):
        read[int(cid)] = read.get(int(cid), False) or bool(r)
    out = set(leave_out)
    return (frozenset(c for c, r in read.items() if r and c not in out),
            frozenset(c for c, r in read.items() if not r and c not in out))


def load_interests(cfg: Config) -> Interests:
    path = cfg.triage_interests_file
    if path is None:
        raise TriageError("arm D needs triage_interests_file in config.toml (the interests file to judge against)")
    try:
        data = path.read_bytes()
    except OSError:
        raise TriageError(f"arm D: the interests file {path} cannot be read") from None
    return Interests(path.name, data.decode("utf-8"), hashlib.sha256(data).hexdigest(), path)


def other_version(conn: sqlite3.Connection, sample: str, interests: Interests) -> Optional[str]:
    """The name of a different interests file (or content) D already used on this sample, if any."""
    for name, digest in conn.execute("SELECT DISTINCT interests_file, interests_sha256 FROM trial_usage WHERE "
                                     "sample = ? AND variant = 'D' AND interests_sha256 IS NOT NULL", (sample,)):
        if digest != interests.sha256:
            return f"{name} ({str(digest)[:12]})"
    return None


def _dois(conn: sqlite3.Connection, ids: Sequence[int]) -> frozenset:
    out = set()
    for i in range(0, len(ids), 500):
        chunk = list(ids[i:i + 500])
        out |= {r[0] for r in conn.execute(
            f"SELECT doi FROM candidates WHERE doi IS NOT NULL AND cand_id IN ({', '.join('?' * len(chunk))})", chunk)}
    return frozenset(out)


def arm_context(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], skill_dir: Path, arm: str,
                sample: str, members: Sequence[Any], out: Optional[TextIO]) -> Context:
    """The arm's context; raises TriageError when it cannot run (the reason in one line)."""
    ids = [m.cand_id for m in members]
    saved, passed = tick_pools(conn, ids) if arm in WITH_TICKS else (frozenset(), frozenset())
    interests = None
    if arm == "D":
        interests = load_interests(cfg)
        used = other_version(conn, sample, interests)
        if used is not None:
            raise TriageError(f"arm D already ran on {sample!r} with {used}, not {interests.name} "
                              f"({interests.sha256[:12]}): one arm, one version of the interests file")
    ctx = load_context(cfg, conn, items, skill_dir, purpose="trial",
                       extra=Extra(saved, passed, frozenset(ids), _dois(conn, ids)), interests=interests)
    if not two_verdicts(ctx.skill_version):
        raise TriageError(f"the arms need paper-triage 0.3.0 or later; {skill_dir} is {ctx.skill_version} "
                          "(give --skill-dir a checkout of the new version)")
    for line in arm_lines(ctx, arm, len(saved), len(passed)):
        say(line, out)
    return ctx


def arm_lines(ctx: Context, arm: str, saved: int, passed: int) -> List[str]:
    lines = [f"arm {arm}: skill paper-triage {ctx.skill_version} from {ctx.skill_dir}; example pools (papers with a "
             f"vector, the sample left out): {len(ctx.examples.saved.shown)} saved, "
             f"{len(ctx.examples.passed.shown)} passed, {len(ctx.examples.library.shown)} library"]
    if arm in WITH_TICKS:
        lines.append(f"arm {arm}: tick examples available: {saved} read (as saved), {passed} not read (as passed)")
    if ctx.interests is not None:
        lines.append(f"arm D: judged against {ctx.interests.name} ({ctx.interests.sha256[:12]}); no hubs.tsv, "
                     "no hub options")
    return lines


__all__ = ["ARMS", "arm_context", "arm_lines", "load_interests", "other_version", "tick_pools"]
