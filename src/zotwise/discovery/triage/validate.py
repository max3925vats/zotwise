"""Checks on what triage returns, the same for both routes.

Per line (a session's file is JSON Lines; a Batch API reply is one object):
- a line that does not parse as a JSON object with `cand_id`, `verdict`, `reason` (text) and `hubs` (a list of
  text) is dropped;
- a `cand_id` that is not an alias of the batch (inputs.aliases) is dropped, so a swapped or off-by-one id is
  never credited to a neighbour; the alias is mapped back to the candidate before the other checks;
- a `cand_id` not in the batch is dropped, and so is a second line for a candidate already answered;
- a verdict other than close, adjacent or not drops the line (read or not for paper-triage 0.3.0 and later);
- a hub name not in that candidate's `hub_options` is dropped from the line, the rest of the line kept;
- a reason over 25 words is kept and flagged in the log.
A candidate left with no valid line is `missing`: it goes to the next batch, and after a second failure it is
listed as could not triage.
"""

import json
from dataclasses import dataclass, field
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence

from .inputs import VERDICTS
from .store import Verdict

MAX_REASON_WORDS = 25


@dataclass
class Checked:
    verdicts: Dict[int, Verdict] = field(default_factory=dict)
    dropped: List[str] = field(default_factory=list)        # one line each: why a line was dropped
    unknown_hubs: List[str] = field(default_factory=list)   # "cand_id: hub name" not in its options
    long_reasons: List[str] = field(default_factory=list)   # "cand_id: N words"
    missing: List[int] = field(default_factory=list)        # batch candidates with no valid line

    def merge(self, other: "Checked") -> None:
        self.verdicts.update(other.verdicts)
        self.dropped += other.dropped
        self.unknown_hubs += other.unknown_hubs
        self.long_reasons += other.long_reasons

    def warnings(self) -> List[str]:
        return ([f"line dropped: {d}" for d in self.dropped] + [f"hub not in the candidate's options, dropped: {h}"
                                                                 for h in self.unknown_hubs]
                + [f"reason over {MAX_REASON_WORDS} words, kept: {r}" for r in self.long_reasons])


def _cut(text: str, n: int = 80) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n - 3] + "..."


Options = Mapping[int, AbstractSet[str]]      # cand_id -> its hub options


Aliases = Mapping[int, int]                   # alias -> cand_id; None: ids sent as they are (an older batch)


def check_object(obj: Any, batch: AbstractSet[int], hubs: Options, out: Checked, raw: str = "",
                 aliases: Optional[Aliases] = None, verdicts: Sequence[str] = VERDICTS) -> None:
    """Checks one parsed object into `out`."""
    if not isinstance(obj, dict):
        out.dropped.append(f"not a JSON object: {_cut(raw or repr(obj))}")
        return
    cid = obj.get("cand_id")
    if isinstance(cid, str) and cid.strip().isdigit():
        cid = int(cid.strip())
    if isinstance(cid, bool) or not isinstance(cid, int):
        out.dropped.append(f"no integer cand_id: {_cut(raw or json.dumps(obj))}")
        return
    if aliases is not None:
        if cid not in aliases:
            out.dropped.append(f"cand_id {cid} is not an alias of this batch")
            return
        cid = aliases[cid]
    if cid not in batch:
        out.dropped.append(f"cand_id {cid} is not in the batch")
        return
    if cid in out.verdicts:
        out.dropped.append(f"cand_id {cid}: a second line, the first kept")
        return
    verdict, reason, names = obj.get("verdict"), obj.get("reason"), obj.get("hubs")
    if not isinstance(verdict, str) or verdict not in verdicts:
        out.dropped.append(f"cand_id {cid}: verdict {verdict!r} is not {', '.join(verdicts[:-1])} or {verdicts[-1]}")
        return
    if not isinstance(reason, str) or not isinstance(names, list) or not all(isinstance(h, str) for h in names):
        out.dropped.append(f"cand_id {cid}: reason must be text and hubs a list of names")
        return
    kept = []
    for name in names:
        if name in hubs.get(cid, ()):
            if name not in kept:
                kept.append(name)
        else:
            out.unknown_hubs.append(f"{cid}: {name}")
    words = len(reason.split())
    if words > MAX_REASON_WORDS:
        out.long_reasons.append(f"{cid}: {words} words")
    out.verdicts[cid] = Verdict(cid, verdict, " ".join(reason.split()), tuple(kept))


def check_lines(text: str, batch: AbstractSet[int], hubs: Options, aliases: Optional[Aliases] = None,
                verdicts: Sequence[str] = VERDICTS) -> Checked:
    """A session's whole output file."""
    out = Checked()
    for raw in text.splitlines():
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            out.dropped.append(f"does not parse: {_cut(raw)}")
            continue
        check_object(obj, batch, hubs, out, raw, aliases, verdicts)
    out.missing = sorted(set(batch) - set(out.verdicts))
    return out


def check_reply(text: Optional[str], cand_id: int, hubs: Options, out: Checked, alias: Optional[int] = None,
                verdicts: Sequence[str] = VERDICTS) -> bool:
    """One Batch API reply for `cand_id` into `out`; True when it gave a valid verdict. With `alias`, the reply
    must carry that alias, the one its request was sent under. `verdicts` are those of the skill version the
    request ran under (inputs.verdicts_for): a reply is checked against the verdicts its own schema allowed."""
    try:
        obj = json.loads(text or "")
    except json.JSONDecodeError:
        out.dropped.append(f"cand_id {cand_id}: reply does not parse: {_cut(text or '')}")
        return False
    check_object(obj, {cand_id}, hubs, out, text or "", None if alias is None else {alias: cand_id}, verdicts)
    return cand_id in out.verdicts
