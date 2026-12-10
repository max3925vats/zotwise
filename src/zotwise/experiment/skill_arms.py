"""Batch API arms of `experiment summaries` and `experiment equations`.

`--route batch_api` (with `--usd-total` and `--dry-run`) runs an arm on the Batch API over the experiment's own
frozen inputs, so it compares with the session arm on the same files. The arm's name starts `api-`, and every manifest
line says `route: batch_api`. As the production route: one request per concept (summaries) or per paper (equations),
each a batch of one in a session's layout, cut from the frozen batch folders. A dry run builds nothing in the
experiment folder: requests are built in a temporary folder and priced, nothing is sent. Consolidate has no Batch API
arm: `experiment consolidate --dry-run` prints one request's size (consolidate/request_size.py).
"""

import json
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TextIO, Tuple

from ..batch_api import ApiRun, Request, fit
from ..console import examples, item, say
from ..ingest.extract import utc_iso, utc_stamp
from ..lock import Held
from ..skill_api import MAX_TOKENS, content_blocks, params, prompt_hash, size, system_blocks
from ..skill_batch import plan_line, send_and_collect

ROUTE = "batch_api"
PREFIX = "api-"


def arm_name(session_arm: str) -> str:
    return PREFIX + session_arm


# ---- cutting a frozen batch folder into batches of one -------------------------------------------------------------

def summaries_units(inputs: Path) -> List[Tuple[str, Callable[[Path], None]]]:
    """(concept key, writer of its batch-of-one folder) for every concept of every frozen batch, in batch order."""
    out: List[Tuple[str, Callable[[Path], None]]] = []
    for batch in sorted(inputs.glob("batch-*"), key=lambda p: int(p.name.split("-")[1])):
        header, *rows = (batch / "concepts.tsv").read_text(encoding="utf-8").splitlines()
        for row in rows:
            cells = row.split("\t")
            out.append((cells[0], _summaries_writer(batch, header, row, cells[-1])))
    return out


def _summaries_writer(batch: Path, header: str, row: str, packet: str) -> Callable[[Path], None]:
    def write(folder: Path) -> None:
        (folder / "packets").mkdir(parents=True, exist_ok=True)
        (folder / "concepts.tsv").write_text(f"{header}\n{row}\n", encoding="utf-8")
        shutil.copyfile(batch / "packets" / packet, folder / "packets" / packet)
        if (batch / "previous" / packet).is_file():
            (folder / "previous").mkdir(exist_ok=True)
            shutil.copyfile(batch / "previous" / packet, folder / "previous" / packet)
    return write


def equations_units(inputs: Path) -> List[Tuple[str, Callable[[Path], None]]]:
    """(item key, writer of its batch-of-one folder) per paper of every frozen session folder."""
    out: List[Tuple[str, Callable[[Path], None]]] = []
    for batch in sorted(inputs.glob("batch-*"), key=lambda p: int(p.name.split("-")[1])):
        by_key: Dict[str, List[str]] = {}
        for line in (batch / "equations.tsv").read_text(encoding="utf-8").splitlines():
            by_key.setdefault(line.split("\t")[0].split("#")[0], []).append(line)
        for key, lines in by_key.items():
            out.append((key, _equations_writer(batch, lines)))
    return out


def _equations_writer(batch: Path, lines: List[str]) -> Callable[[Path], None]:
    def write(folder: Path) -> None:
        (folder / "pages").mkdir(parents=True, exist_ok=True)
        (folder / "equations.tsv").write_text("".join(f"{x}\n" for x in lines), encoding="utf-8")
        for image in sorted({x.split("\t")[2] for x in lines}):
            if (batch / "pages" / image).is_file():
                shutil.copyfile(batch / "pages" / image, folder / "pages" / image)
    return write


# ---- requests, the plan, and a run ---------------------------------------------------------------------------------

def requests(kind: str, units: List[Tuple[str, Callable[[Path], None]]], skill: Path, model: str, effort: str,
             repeats: int, invocation: str, expected: int, done: Callable[[int], bool]) -> List[Request]:
    """One request per unit and repeat not yet kept."""
    system = system_blocks(kind, skill)
    out: List[Request] = []
    with tempfile.TemporaryDirectory(prefix=f"zotwise-{kind}-arm-") as tmp:
        for i, (unit, write) in enumerate(units, 1):
            folder = Path(tmp) / f"u{i}"
            write(folder)
            content = content_blocks(folder, invocation)
            sz = size(system, content)
            for n in range(1, repeats + 1):
                if done(n):
                    continue
                out.append(Request(f"r{n}-u{i}", params(model, effort, system, content), sz.usd(model, expected),
                                   sz.usd(model, MAX_TOKENS),
                                   {"unit": unit, "repeat": n, "index": i, "model": model, "effort": effort,
                                    "label": f"{n}.u{i}", "output": f"{kind}.yaml"}))
            shutil.rmtree(folder, ignore_errors=True)
    return out


def run_arm(kind: str, root: Path, arm: str, reqs: List[Request], api: ApiRun, dry_run: bool, held: Optional[Held],
            parse: Callable[[str], List[Any]], dump: Callable[[List[Any]], str], noun: str, out: TextIO) -> int:
    """Send what fits, collect, keep one file per complete repeat (`<arm>/<kind>.<n>.yaml`) and a manifest line per
    request (`<kind>_manifest.jsonl`, with `route`)."""
    fits, _ = fit(reqs, api.cap)
    if dry_run:
        say(plan_line(reqs, fits, api.cap, noun), out)
        say("DRY RUN: nothing sent, nothing written.", out)
        return 0
    folder = root / arm
    folder.mkdir(parents=True, exist_ok=True)
    run_id = utc_stamp()
    rnd = send_and_collect(f"{kind}-{arm}", root, reqs, held, api, noun, folder, lambda m: say(m, out))
    if rnd.stopped:
        say(f"Stopped: {rnd.stopped}", out)
        return 1
    by_repeat: Dict[int, List[Tuple[int, Any]]] = {}
    failed: Dict[int, int] = {}
    for reply, res in rnd.replies:
        n, i = int(reply.meta["repeat"]), int(reply.meta["index"])
        entries: List[Any] = []
        if res.outcome == "ok":
            try:
                entries = parse(res.proposals or "")
            except Exception as exc:  # noqa: BLE001  (each kind's own OutputUnreadable; any is a failed reply)
                res.outcome, res.reason = "failed", str(exc)
        if res.outcome == "ok":
            by_repeat.setdefault(n, []).append((i, entries))
        else:
            failed[n] = failed.get(n, 0) + 1
        item(f"{res.outcome:<14} repeat {n} {reply.meta['unit']}" + (f"  ({res.reason})" if res.reason else ""), out,
             problem=res.outcome != "ok")
        row = {"ts": utc_iso(), "run_id": run_id, "arm": arm, "repeat": n, "unit": reply.meta["unit"],
               "route": ROUTE, "batch_id": rnd.submitted, "model_requested": reply.meta["model"],
               "effort": reply.meta["effort"], "models_served": res.served, "outcome": res.outcome,
               "reason": res.reason, "seconds": None, **(res.usage or {})}
        with (root / f"{kind}_manifest.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    rnd.close()
    expected = {int(r.meta["repeat"]) for r in reqs}
    per_repeat = len({int(r.meta["index"]) for r in reqs})
    for n, got in by_repeat.items():
        if n in expected and not failed.get(n) and len(got) == per_repeat:
            entries = [e for _, part in sorted(got, key=lambda x: x[0]) for e in part]
            (folder / f"{kind}.{n}.yaml").write_text(dump(entries), encoding="utf-8")
    if rnd.still_open:
        say(f"Still open, collected by the next run: {examples(rnd.still_open)}", out)
    return 0


def system_hash(kind: str, skill: Path) -> str:
    return prompt_hash(kind, skill)


__all__ = ["PREFIX", "ROUTE", "arm_name", "equations_units", "requests", "run_arm", "summaries_units", "system_hash"]
