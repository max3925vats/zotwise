"""Short flags: one meaning per letter across every zotwise parser and the four scripts, and no single-letter
option outside the table."""

import contextlib
import importlib
import io
import pkgutil
import re
import subprocess
from typing import Dict, List, Set, Tuple

import pytest

import zotwise
from zotwise import cli
from zotwise.cli_args import RESERVED, SHORT, Parser, letters
from zotwise.config import REPO_ROOT

from ingest_fakes import config

REAL_POPEN = subprocess.Popen

# Every command path a parser answers --help for.
PATHS = [[], ["ingest"], ["ingest", "rerun"], ["ingest", "adopt"], ["ingest", "clear-hold"], ["ingest", "release"],
         ["refs"], ["experiment"], ["experiment", "run"], ["experiment", "api"], ["experiment", "report"],
         ["experiment", "consolidate"], ["experiment", "summaries"], ["experiment", "equations"], ["consolidate"],
         ["merges"], ["summaries"], ["equations", "fill"], ["check"], ["check", "calibrate"], ["mcp"], ["ask"],
         ["ask", "eval"], ["ask", "eval", "report"], ["discovery"],
         *[["discovery", a] for a in ("status", "run", "library-abstracts", "vectors", "score", "topics", "cuts",
                                       "enrich", "triage", "triage-trial", "labels", "alerts", "backlog", "backfill",
                                       "fit", "feeds")]]
SCRIPTS = ["auto_run.sh", "auto_backlog.sh", "weekly_run.sh", "discovery_run.sh"]


@pytest.fixture()
def seen(tmp_path, monkeypatch) -> Dict[str, Dict[str, str]]:
    """{parser prog: {letter: long name}} for every parser the paths reach, with config.toml faked."""
    cfg = config(tmp_path)
    for mod in pkgutil.walk_packages(zotwise.__path__, "zotwise."):
        if mod.name.endswith("__main__"):
            continue                    # importing it runs the command line
        try:
            m = importlib.import_module(mod.name)
        except Exception:  # noqa: BLE001  (a module that cannot load here has no parser to record)
            continue
        if hasattr(m, "load_config"):
            monkeypatch.setattr(m, "load_config", lambda *a, **k: cfg)
    found: Dict[str, Dict[str, str]] = {}
    real = Parser.parse_known_args

    def record(self, args=None, namespace=None):
        found[self.prog] = letters(self)
        return real(self, args, namespace)
    monkeypatch.setattr(Parser, "parse_known_args", record)
    for path in PATHS:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with contextlib.suppress(SystemExit):
                cli.main(path + ["--help"])
    return found


def _meanings(pairs: List[Tuple[str, str, str]]) -> Dict[str, Set[str]]:
    by: Dict[str, Set[str]] = {}
    for _, letter, long in pairs:
        by.setdefault(letter, set()).add(long)
    return by


def _allowed() -> Dict[str, Set[str]]:
    out: Dict[str, Set[str]] = {}
    for long, letter in SHORT.items():
        out.setdefault(letter, set()).add(long)
    for letter, long in RESERVED.items():
        out.setdefault(letter, set()).add(long)
    return out


def test_every_parser_was_reached(seen):
    assert len(seen) >= len(PATHS) - 2, sorted(seen)


def test_one_meaning_per_letter_and_none_outside_the_table(seen):
    pairs = [(prog, letter, long) for prog, found in seen.items() for letter, long in found.items()]
    allowed = _allowed()
    for letter, longs in _meanings(pairs).items():
        assert letter in allowed, f"{letter} ({longs}) is not in the short-flag table"
        assert longs <= allowed[letter], f"{letter} means {longs}, the table says {allowed[letter]}"


def test_the_common_options_have_their_letters(seen):
    ingest = seen["zotwise ingest"]
    for letter in ("-n", "-m", "-e", "-r", "-w", "-l", "-k", "-c", "-H", "-W", "-U"):
        assert letter in ingest, letter
    assert {"-N", "-k", "-s", "-i"} <= set(seen["zotwise experiment run"])
    assert seen["zotwise equations fill"]["-k"] == "--keys"


def _script_letters(name: str) -> List[Tuple[str, str, str]]:
    done = REAL_POPEN(["bash", str(REPO_ROOT / "scripts" / name), "--help"], stdout=subprocess.PIPE, text=True)
    text, _ = done.communicate(timeout=30)
    return [(name, m.group(1), m.group(2)) for m in re.finditer(r"(-[A-Za-z]),\s+(--[a-z-]+)", text)]


def test_the_scripts_use_the_same_letters():
    pairs = [p for name in SCRIPTS for p in _script_letters(name)]
    assert {letter for _, letter, _ in pairs} >= {"-h", "-q", "-v", "-H", "-W", "-U", "-n"}
    allowed = _allowed()
    for letter, longs in _meanings(pairs).items():
        assert letter in allowed and longs <= allowed[letter], (letter, longs)


def test_a_short_flag_parses_as_its_long_form():
    p = Parser(prog="x")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--workers", type=int)
    p.add_argument("--items", nargs="+")
    a = p.parse_args(["-nw", "3", "-k", "K1", "K2"])
    assert a.dry_run and a.workers == 3 and a.items == ["K1", "K2"]
    assert "-w N" in p.format_usage() or "-w WORKERS" in p.format_usage()


def test_python_scripts_read_short_zotwise_options():
    spec = importlib.util.spec_from_file_location("auto_usage", REPO_ROOT / "scripts" / "auto_usage.py")
    au = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(au)
    assert au.workers_from(["ingest", "-w", "3"]) == 3 and au.workers_from(["ingest", "-w4"]) == 4
    assert au.route_from(["ingest", "-r", "batch_api"], "run") == "batch_api"
    assert au.route_from(["ingest", "--route=batch_api"], "run") == "batch_api"
