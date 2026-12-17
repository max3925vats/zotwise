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

from ..batch_api import ApiRun, BatchStore, Request, fit
from ..console import alert, examples, item, say
from ..exit_codes import EXIT_OK, EXIT_STOP, EXIT_UNREACHABLE
from ..ingest.extract import utc_iso, utc_stamp
from ..lock import Held
from ..skill_api import MAX_TOKENS, content_blocks, params, prompt_hash, size, system_blocks
from ..skill_batch import plan_line, send_and_collect
from .plan import numbered

ROUTE = "batch_api"
PREFIX = "api-"
UNITS = "units"     # per-unit outputs of repeats not yet whole


def arm_name(session_arm: str) -> str:
    return PREFIX + session_arm


# ---- cutting a frozen batch folder into batches of one -------------------------------------------------------------

def summaries_units(inputs: Path) -> List[Tuple[str, Callable[[Path], None]]]:
    """(concept key, writer of its batch-of-one folder) for every concept of every frozen batch, in batch order."""
    out: List[Tuple[str, Callable[[Path], None]]] = []
    for _, batch in numbered(inputs, "batch-*"):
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
    for _, batch in numbered(inputs, "batch-*"):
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

def _unit_file(folder: Path, kind: str, n: int, i: int) -> Path:
    """One unit's checked output of one repeat, kept until the repeat is whole."""
    return folder / UNITS / f"{kind}.{n}.u{i}.yaml"


def kept(folder: Path, kind: str) -> Callable[[int, int], bool]:
    """Whether repeat n's unit i needs no request: the whole repeat's file, or that unit's own output, is kept.
    A unit that came back ok is paid for, so it is never sent again for the same repeat."""
    def done(n: int, i: int) -> bool:
        return (folder / f"{kind}.{n}.yaml").exists() or _unit_file(folder, kind, n, i).is_file()
    return done


def requests(kind: str, units: List[Tuple[str, Callable[[Path], None]]], skill: Path, model: str, effort: str,
             repeats: int, invocation: str, expected: int, done: Callable[[int, int], bool]) -> List[Request]:
    """One request per unit and repeat not yet kept (`done(repeat, unit index)`)."""
    system = system_blocks(kind, skill)
    out: List[Request] = []
    with tempfile.TemporaryDirectory(prefix=f"zotwise-{kind}-arm-") as tmp:
        for i, (unit, write) in enumerate(units, 1):
            todo = [n for n in range(1, repeats + 1) if not done(n, i)]
            if not todo:
                continue
            folder = Path(tmp) / f"u{i}"
            write(folder)
            content = content_blocks(folder, invocation)
            sz = size(system, content)
            for n in todo:
                out.append(Request(f"r{n}-u{i}", params(model, effort, system, content), sz.usd(model, expected),
                                   sz.usd(model, MAX_TOKENS),
                                   {"unit": unit, "repeat": n, "index": i, "model": model, "effort": effort,
                                    "label": f"{n}.u{i}", "output": f"{kind}.yaml"}))
            shutil.rmtree(folder, ignore_errors=True)
    return out


def run_arm(kind: str, root: Path, arm: str, reqs: List[Request], api: ApiRun, dry_run: bool, held: Optional[Held],
            parse: Callable[[str], List[Any]], dump: Callable[[List[Any]], str], noun: str, out: TextIO,
            units: int, repeats: int) -> int:
    """Send what fits, collect, keep each ok unit's output (`<arm>/units/`), one file per complete repeat
    (`<arm>/<kind>.<n>.yaml`) and a manifest line per reply (`<kind>_manifest.jsonl`, with `route`).

    A repeat is whole once every one of its `units` has an ok output, whichever run collected it: replies from a
    batch an earlier run submitted count the same as this run's, and a failed unit is the only one asked again."""
    fits, _ = fit(reqs, api.cap)
    if dry_run:
        say(plan_line(reqs, fits, api.cap, noun), out)
        say("DRY RUN: nothing sent, nothing written but this run's log.", out)
        return 0
    folder = root / arm
    folder.mkdir(parents=True, exist_ok=True)
    run_id = utc_stamp()
    rnd = send_and_collect(f"{kind}-{arm}", root, reqs, held, api, noun, folder, lambda m: say(m, out))
    if rnd.stopped:
        alert(f"Stopped: {rnd.stopped}", out)
        # A missing, expired or rejected key is the same stop as an unreachable `claude` for a session arm.
        return EXIT_UNREACHABLE if rnd.key_failed else EXIT_STOP
    failed = 0
    source = _source_batches(BatchStore(root, f"{kind}-{arm}"))
    for reply, res in rnd.replies:
        n, i = int(reply.meta["repeat"]), int(reply.meta["index"])
        if res.outcome == "ok":
            try:
                parse(res.proposals or "")
            except Exception as exc:  # noqa: BLE001  (each kind's own OutputUnreadable; any is a failed reply)
                res.outcome, res.reason = "failed", str(exc)
        if res.outcome == "ok":
            unit_file = _unit_file(folder, kind, n, i)
            unit_file.parent.mkdir(parents=True, exist_ok=True)
            unit_file.write_text(res.proposals or "", encoding="utf-8")
        else:
            failed += 1
        item(f"{res.outcome:<14} repeat {n} {reply.meta['unit']}" + (f"  ({res.reason})" if res.reason else ""), out,
             problem=res.outcome != "ok")
        row = {"ts": utc_iso(), "run_id": run_id, "arm": arm, "repeat": n, "unit": reply.meta["unit"],
               "route": ROUTE, "batch_id": source.get(reply.custom_id, rnd.submitted), "model_requested": reply.meta["model"],
               "effort": reply.meta["effort"], "models_served": res.served, "outcome": res.outcome,
               "reason": res.reason, "seconds": None, **(res.usage or {})}
        with (root / f"{kind}_manifest.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    rnd.close()
    for n in range(1, repeats + 1):
        _assemble(folder, kind, n, units, parse, dump)
    if rnd.still_open:
        say(f"Still open, collected by the next run: {examples(rnd.still_open)}", out)
    # A failed or refused unit leaves its repeat unfinished, as a failed repeat does on the subscription arms.
    return EXIT_STOP if failed else EXIT_OK


def _source_batches(store: BatchStore) -> Dict[str, str]:
    """custom id -> the batch it was sent in, over the batches still open: the ones just collected (closed only
    after their replies are kept) and any submitted now. A reply collected from a batch an earlier run submitted
    is recorded under that batch, not this run's. A custom id is in one open batch at most, since no request
    is sent while its id waits in an open one."""
    return {cid: b["batch_id"] for b in store.pending() for cid in b.get("items", {})}


def _assemble(folder: Path, kind: str, n: int, units: int, parse: Callable[[str], List[Any]],
              dump: Callable[[List[Any]], str]) -> None:
    """Repeat n's file from its units' outputs, in unit order, once every unit has one."""
    target = folder / f"{kind}.{n}.yaml"
    parts = [_unit_file(folder, kind, n, i) for i in range(1, units + 1)]
    if target.exists() or not parts or not all(p.is_file() for p in parts):
        return
    entries = [e for p in parts for e in parse(p.read_text(encoding="utf-8"))]
    target.write_text(dump(entries), encoding="utf-8")


def system_hash(kind: str, skill: Path) -> str:
    return prompt_hash(kind, skill)


__all__ = ["PREFIX", "ROUTE", "arm_name", "equations_units", "kept", "requests", "run_arm", "summaries_units", "system_hash"]
