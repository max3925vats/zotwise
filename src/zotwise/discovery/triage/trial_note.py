"""The trial note and its scoring.

`<discovery_dir>/Triage trial YYYY-MM-DD.md` (` 2`, ` 3` ... when one of that day exists: a note is never
rewritten). Sections: counts per verdict per configuration, split by title only or not; the agreement between
each pair of configurations; the cost table; then every candidate on which the configurations disagree, with
each one's verdict and reason and one box per verdict of the current skill for the reader's call, one per line as
an Obsidian task (`- [ ] read <!-- cand_id: N -->`, then not, for paper-triage 0.3.0; close, adjacent and not
before it), because Obsidian's reading view makes only a line's leading box clickable. The verdict columns and boxes
follow the skill that ran: a box the skill cannot answer would be a call no configuration could match. Every box line carries the comment, so `--score` gathers a paper's ticks across its lines
without matching titles; the older one-line form (three boxes on one line) is still read. `--score` reads the
newest trial note of the sample.
"""

import json
import re
from dataclasses import dataclass
from datetime import date
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..labels import READ_LIKE
from .inputs import VERDICTS, verdicts_for
from .monitor import split_mix
from .cachereport import input_share, split, zero_hit_line
from .prices import KINDS, write_multiplier_for
from .store import CacheStats

Config4 = Tuple[str, str, str, str]     # (model, effort, route, skill version)
TICK_LINE = re.compile(r"<!--\s*cand_id:\s*(\d+)\s*-->")
BOX = re.compile(r"\[([ xX])\]\s*(read|close|adjacent|not)\b")
AGREED = re.compile(r"<!--\s*agreed cand_id:\s*(\d+),\s*call:\s*(read|close|adjacent|not)\s*-->")
NAME = re.compile(r"^Triage trial (\d{4}-\d{2}-\d{2})(?: (\d+))?\.md$")


def label(c: Config4) -> str:
    return f"{c[0]}:{c[1]} ({c[2]}, skill {c[3]})"


def _version_key(v: str) -> Tuple[int, ...]:
    return tuple(int(x) if x.isdigit() else -1 for x in str(v).split("."))


def _order(configs: Sequence[Config4], skill: str) -> List[Config4]:
    """The current skill's rows first, then older skills, newest first; within a skill by model, effort, route."""
    return sorted(configs, key=lambda c: (c[3] != skill, tuple(-x for x in _version_key(c[3])), c[:3]))


@dataclass
class TrialData:
    sample: str
    members: List[Any]                                  # sample.Member, in sample order
    verdicts: Dict[Config4, Dict[int, Tuple[Optional[str], str]]]   # config -> cand_id -> (verdict, reason)
    usage: Dict[Config4, Dict[str, Any]]
    candidates: Dict[int, Any]                          # cand_id -> candidates row
    skill: str = ""                                     # the current skill version

    def current(self) -> List[Config4]:
        """The configurations judged with the current skill (all of them when none was)."""
        now = [c for c in self.verdicts if c[3] == self.skill]
        return now or list(self.verdicts)


def read_data(conn: Any, sample: str, members: Sequence[Any], skill: str = "") -> TrialData:
    """The verdicts on `members` (the whole sample, or the papers `--ticked` reran), every skill version's,
    the current skill's configurations first."""
    ids = [m.cand_id for m in members]
    keep = set(ids)
    got: Dict[Config4, Dict[int, Tuple[Optional[str], str]]] = {}
    for r in conn.execute("SELECT model, effort, route, skill_version, cand_id, verdict, reason FROM trial_verdicts "
                          "WHERE sample = ? AND variant = ''", (sample,)):
        if int(r[4]) in keep:
            got.setdefault((r[0], r[1], r[2], r[3]), {})[int(r[4])] = (r[5], r[6] or "")
    verdicts = {c: got[c] for c in _order(list(got), skill)}
    from .trial import usage_of   # noqa: PLC0415
    usage = usage_of(conn, sample)
    cands = {int(r["cand_id"]): r for r in conn.execute(
        f"SELECT * FROM candidates WHERE cand_id IN ({', '.join('?' * len(ids))})", ids)} if ids else {}
    return TrialData(sample, list(members), verdicts, {c: usage[c] for c in _order(list(usage), skill)}, cands,
                     skill)


def _binary(v: Optional[str]) -> bool:
    """Would he read it: `read`, or `close` from before 0.3.0 (an old `adjacent` counts as not), as the labels
    read the verdicts."""
    return v in READ_LIKE


def current_verdicts(d: TrialData) -> Tuple[str, ...]:
    """The current skill's verdicts (read and not for 0.3.0); the old three when no skill is known."""
    return verdicts_for(d.skill) if d.skill else VERDICTS


def columns(d: TrialData) -> List[str]:
    """The current skill's verdicts, then any other verdict an older skill's configuration gave."""
    out = list(current_verdicts(d))
    for got in d.verdicts.values():
        for v, _ in got.values():
            if v and v not in out:
                out.append(v)
    return out


def verdict_rows(d: TrialData) -> List[str]:
    title_only = {m.cand_id: m.title_only for m in d.members}
    cols = columns(d)
    rows = ["| Configuration | Title only | " + " | ".join(cols) + " | could not triage |",
            "|---|---|" + "---|" * len(cols) + "---|"]
    for c, got in d.verdicts.items():
        mix = split_mix((title_only.get(cid, False), v) for cid, (v, _) in got.items())
        for k, name in ((0, "no"), (1, "yes")):
            lost = sum(1 for cid, (v, _) in got.items() if v is None and int(title_only.get(cid, False)) == k)
            rows.append(f"| {label(c)} | {name} | " + " | ".join(str(mix[k][v]) for v in cols) + f" | {lost} |")
    return rows


def agreement_rows(d: TrialData) -> List[str]:
    rows = ["| Configuration A | Configuration B | Both judged | Same verdict | Same read vs not |",
            "|---|---|---|---|---|"]
    for a, b in combinations(list(d.verdicts), 2):
        both = [(d.verdicts[a][c][0], d.verdicts[b][c][0]) for c in d.verdicts[a] if c in d.verdicts[b]
                and d.verdicts[a][c][0] and d.verdicts[b][c][0]]
        n = len(both)
        same = sum(1 for x, y in both if x == y)
        binary = sum(1 for x, y in both if _binary(x) == _binary(y))
        rows.append(f"| {label(a)} | {label(b)} | {n} | {_pct(same, n)} | {_pct(binary, n)} |")
    return rows


def _pct(k: int, n: int) -> str:
    return f"{k} ({100 * k / n:.0f}%)" if n else "-"


def cost_rows(d: TrialData) -> List[str]:
    """The cost table (Batch API prices for every route), with requests, the cache hit rate and the cost split
    per kind (cachereport.py); then a line for any configuration with no cache hits over 20 or more requests."""
    rows = ["| Configuration | Candidates | Sessions | Requests | Cache hits | Input from cache | Tokens in | "
            "Tokens out | Wall time | Uncached input | Cache writes | Cache reads | Output | Cost at Batch API prices "
            "| Per 100 candidates |", "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    zero = []
    for c in _order(list(set(d.usage) | set(d.verdicts)), d.skill):
        u = d.usage.get(c, {"sessions": 0, "candidates": 0, "usage": None, "seconds": 0.0, "cache": None})
        judged = len(d.verdicts.get(c, {}))
        usage, stats = u["usage"], u.get("cache") or CacheStats()
        dollars = split(c[0], stats, write_multiplier_for(c[2])) if usage else {k: 0.0 for k in KINDS}
        if dollars is None:
            kinds, money, per = ["no price"] * 4, "no price", "no price"
        else:
            total = sum(dollars.values())
            kinds = [f"${dollars[k]:.2f}" for k in KINDS]
            money, per = f"${total:.2f}", (f"${100 * total / judged:.2f}" if judged else "-")
        tin, tout = (usage.tokens_in, usage.output_tokens) if usage else (0, 0)
        share = input_share(stats)
        hits = f"{stats.with_read} ({100 * stats.with_read / stats.requests:.0f}%)" if stats.requests else "-"
        rows.append(f"| {label(c)} | {judged} | {u['sessions']} | {stats.requests} | {hits} | "
                    f"{f'{100 * share:.0f}%' if share is not None else '-'} | {tin} | {tout} | "
                    f"{u['seconds'] / 60:.1f} min | " + " | ".join(kinds) + f" | {money} | {per} |")
        line = zero_hit_line(label(c), stats)
        if line:
            zero.append(line)
    return rows + ([""] + zero if zero else [])


def seen_verdicts(d: TrialData, cid: int) -> set:
    """The verdicts the current skill's configurations gave this candidate."""
    return {d.verdicts[c][cid][0] for c in d.current() if cid in d.verdicts[c] and d.verdicts[c][cid][0]}


def disagreements(d: TrialData) -> List[int]:
    """Candidates on which the current skill's configurations disagree (older skills' rows are for comparison)."""
    return [m.cand_id for m in d.members if len(seen_verdicts(d, m.cand_id)) > 1]


def box_lines(cid: int, called: Optional[str] = None, verdicts: Sequence[str] = VERDICTS) -> List[str]:
    """One task line per verdict of the skill that ran, `called` (his earlier call, carried forward) pre-ticked."""
    return [f"- [{'x' if v == called else ' '}] {v} <!-- cand_id: {cid} -->" for v in verdicts]


def _item(d: TrialData, cid: int, called: Optional[str] = None) -> List[str]:
    r = d.candidates.get(cid)
    title = (r["title"] if r is not None else None) or f"candidate {cid}"
    bits = ", ".join(str(x) for x in ((r["venue"], r["year"]) if r is not None else ()) if x)
    doi = r["doi"] if r is not None else None
    link = f" [doi.org/{doi}](https://doi.org/{doi})" if doi else ""
    tail = " Title only." if r is not None and r["title_only"] else ""
    lines = box_lines(cid, called, current_verdicts(d))
    lines += [f"  **{' '.join(title.split())}**" + (f" ({bits})." if bits else ".") + link + tail]
    for c, got in d.verdicts.items():
        if cid in got:
            v, reason = got[cid]
            lines.append(f"  - {label(c)}: {v or 'could not triage'}." + (f" {reason}" if reason else ""))
    return lines


def _title(d: TrialData, cid: int) -> str:
    r = d.candidates.get(cid)
    return " ".join(((r["title"] if r is not None else None) or f"candidate {cid}").split())


def agreed_lines(d: TrialData, carried: Dict[int, str]) -> List[str]:
    """`--ticked`: his calls on papers the configurations now agree on, with their common verdict."""
    dis = set(disagreements(d))
    lines = []
    for m in d.members:
        if m.cand_id not in carried or m.cand_id in dis:
            continue
        seen = seen_verdicts(d, m.cand_id)
        common = next(iter(seen)) if seen else "could not triage"
        lines.append(f"- **{_title(d, m.cand_id)}**: your call {carried[m.cand_id]}; the configurations: {common}. "
                     f"<!-- agreed cand_id: {m.cand_id}, call: {carried[m.cand_id]} -->")
    return lines


def note_text(d: TrialData, today: date, header: Sequence[str], carried: Optional[Dict[int, str]] = None) -> str:
    """The trial note. `carried` (from `--ticked`): his earlier calls, pre-ticked on each disagreement and listed
    for the papers the configurations now agree on."""
    carried = carried or {}
    lines = ["---", "type: triage-trial", f"sample: {json.dumps(d.sample)}", f"date: {today.isoformat()}", "---",
             f"# Triage trial {today.isoformat()}", "", *header, "", "## Verdicts per configuration", "",
             *verdict_rows(d), "", "## Agreement between configurations", "", *agreement_rows(d), "", "## Cost", "",
             *cost_rows(d), "", "## Disagreements", ""]
    dis = disagreements(d)
    if not dis:
        lines.append("The configurations agree on every candidate they all judged.")
    else:
        lines.append(f"{len(dis)} candidates. Tick one of the boxes under each paper for your own call, then "
                     "run `zotwise discovery triage-trial --score`."
                     + (" Your earlier calls are ticked already." if carried else ""))
        for cid in dis:
            lines += [""] + _item(d, cid, carried.get(cid))
    agreed = agreed_lines(d, carried) if carried else []
    if agreed:
        lines += ["", "## Your earlier calls, now agreed", "",
                  "Papers you called that the configurations no longer disagree on. `--score` counts them.", "",
                  *agreed]
    return "\n".join(lines) + "\n"


def note_path(folder: Path, today: date) -> Path:
    path = folder / f"Triage trial {today.isoformat()}.md"
    n = 2
    while path.exists():
        path = folder / f"Triage trial {today.isoformat()} {n}.md"
        n += 1
    return path


def newest_note(folder: Path, sample: str) -> Optional[Path]:
    found = []
    for p in folder.glob("Triage trial *.md") if folder.is_dir() else []:
        m = NAME.match(p.name)
        if not m:
            continue
        head = p.read_text(encoding="utf-8").split("\n---", 1)[0]
        if f"sample: {json.dumps(sample)}" in head:
            found.append(((m.group(1), int(m.group(2) or 1)), p))
    return max(found)[1] if found else None


def read_ticks(text: str) -> Tuple[Dict[int, str], List[int]]:
    """(cand_id -> his call, cand_ids ticked more than once). A paper's ticks are gathered across its box lines
    (one box per line; the older one-line form reads the same): exactly one ticked is a call, none is no call.
    A carried call on a paper the configurations now agree on (`--ticked` notes) is a call too."""
    ticks: Dict[int, List[str]] = {}
    for line in text.splitlines():
        agreed = AGREED.search(line)
        if agreed:
            ticks.setdefault(int(agreed.group(1)), []).append(agreed.group(2))
            continue
        m = TICK_LINE.search(line)
        if not m:
            continue
        # Only the text before the comment: the Tasks plugin appends a done date after it when a box is clicked.
        before = line[:m.start()]
        ticks.setdefault(int(m.group(1)), []).extend(v for mark, v in BOX.findall(before) if mark in "xX")
    calls = {cid: got[0] for cid, got in ticks.items() if len(got) == 1}
    doubled = [cid for cid, got in ticks.items() if len(got) > 1]
    return calls, doubled


def score_lines(d: TrialData, calls: Dict[int, str]) -> List[str]:
    lines = [f"Calls ticked: {len(calls)}", "| Configuration | Judged and ticked | Same verdict as you | "
             "Same read vs not |", "|---|---|---|---|"]
    for c, got in d.verdicts.items():
        pairs = [(got[cid][0], v) for cid, v in calls.items() if cid in got and got[cid][0]]
        n = len(pairs)
        lines.append(f"| {label(c)} | {n} | {_pct(sum(1 for x, y in pairs if x == y), n)} | "
                     f"{_pct(sum(1 for x, y in pairs if _binary(x) == _binary(y)), n)} |")
    return lines
