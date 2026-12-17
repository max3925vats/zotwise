"""Calibrate map_place_min_similarity, the bar of the map's second placement pass by meaning.

Leaves one placed main hub out at a time and applies the pass's rule to it alone, against the groups without it, for
bars from 0.30 to 0.95 in steps of 0.01. The default is the lowest bar at which at least 95 percent of the hubs placed
come back to their own group. Then a dry run of `map place` at that bar shows which of today's unplaced hubs it
would place. Writes a Markdown report; never writes the map file.

Run it on copies: `--data-dir` names a folder holding copies of corpus.sqlite, embeddings/embeddings.sqlite,
concept_map.yaml (and its sidecar), index/ and state.sqlite, with out/ and zotero/ beside them (links to the real
ones are fine: they are only read).

    uv run python scripts/map_calibrate.py --data-dir COPY --report data/reviews/map_calibration.md
"""

import argparse
import dataclasses
import io
import sys
import time
from pathlib import Path
from typing import List

from zotwise.conceptmap import run as map_run
from zotwise.conceptmap.inputs import read_inputs
from zotwise.conceptmap.meaning import calibrated, calibration_bars, curve, leave_one_out
from zotwise.conceptmap.step import paper_vectors
from zotwise.conceptmap.store import load
from zotwise.config import load_config

TARGET = 0.95


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", type=Path, required=True, help="the folder of copies to read")
    parser.add_argument("--report", type=Path, required=True, help="where to write the Markdown report")
    args = parser.parse_args(argv)
    cfg = dataclasses.replace(load_config(), data_dir=args.data_dir.resolve())
    inputs = read_inputs(cfg.corpus_db_path, cfg.summary_min_papers)
    cmap = load(cfg.map_path)
    if cmap is None:
        print(f"no map file in {cfg.data_dir}", file=sys.stderr)
        return 1
    main_keys = set(inputs.main_keys())
    members = {gid: set(keys) & main_keys for gid, keys in cmap.members().items()}

    start = time.monotonic()
    vectors = paper_vectors(cfg)
    read_s = time.monotonic() - start
    if vectors.skipped:
        print(vectors.skipped, file=sys.stderr)
        return 1
    judged = leave_one_out(members, inputs, vectors.vectors)
    points = curve(judged, calibration_bars())
    bar = calibrated(points, TARGET)
    placed_hubs = len({k for ks in members.values() for k in ks})

    lines = ["# Calibration of map_place_min_similarity", "",
             f"Map: {len(cmap.groups)} groups, {placed_hubs} placed main hubs, {len(cmap.unplaced)} unplaced. "
             f"Papers with a cached vector: {len(vectors.vectors)} (read in {read_s:.1f}s).",
             f"Placed hubs with a vector, each left out once: {len(judged)}.", "",
             f"Default: **{bar if bar is not None else 'none reaches the target'}**, the lowest bar at which at least "
             f"{TARGET:.0%} of the hubs placed come back to their own group.", "",
             "| bar | back to own group | placed elsewhere | left unplaced | own group share of placed |",
             "|---|---|---|---|---|"]
    for p in points:
        n = p.total or 1
        prec = f"{p.precision:.3f}" if p.precision is not None else "n/a"
        lines.append(f"| {p.bar:.2f} | {p.back / n:.3f} ({p.back}) | {p.elsewhere / n:.3f} ({p.elsewhere}) | "
                     f"{p.unplaced / n:.3f} ({p.unplaced}) | {prec} |")

    if bar is not None:
        out = io.StringIO()
        at_bar = dataclasses.replace(cfg, map_place_min_similarity=bar)
        start = time.monotonic()
        map_run.place(at_bar, inputs, out, dry_run=True)
        place_s = time.monotonic() - start
        lines += ["", f"## `map place --dry-run` at {bar:.2f}", "",
                  f"Took {place_s:.1f}s in all (follow keys, both passes, reading the vectors).", "", "```",
                  *out.getvalue().rstrip().splitlines(), "```"]
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"default {bar}; report {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
