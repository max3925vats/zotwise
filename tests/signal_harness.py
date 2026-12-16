"""Runs one zotwise command through the real CLI entry (`zotwise.cli.main`) on a small library under a temp folder,
with the real session runner: whatever `claude` is first on PATH is what the command starts. The signal tests put a
stand-in there that records its pid and sleeps, then stop this process as the scripts and the app do.

    python tests/signal_harness.py COMMAND TMP

COMMAND is one of HARNESSES' keys. The library is built here, with the tests' fakes (Zotero, extraction, Crossref),
so the command finds work and starts a session; only `load_config` is replaced, so the command reads this library's
config. Nothing here reaches the network or the real data folder.
"""

import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _point(cfg: Any, *modules: Any) -> None:
    """Every named module reads this config."""
    for mod in modules:
        mod.load_config = lambda *a, **k: cfg


def summaries(tmp: Path) -> Tuple[Any, List[str]]:
    import zotwise.summaries.command as command
    from summaries_fakes import library
    cfg, _, _ = library(tmp)
    _point(cfg, command)
    return cfg, ["summaries", "--limit", "1"]


def equations(tmp: Path) -> Tuple[Any, List[str]]:
    import zotwise.equations.command as command
    import zotwise.equations.run as run
    from equations_fakes import FakeRenderer, add_item, environment, equation, write_record
    cfg, _ = environment(tmp)
    write_record(cfg, "AAAA0001", [equation("(1)")])
    add_item(cfg, "AAAA0001")
    # No pdftoppm: a stand-in page image.
    run.pdftoppm_renderer = lambda *a, **k: FakeRenderer()
    _point(cfg, command)
    return cfg, ["equations", "fill", "--limit", "1", "--no-render"]


def consolidate(tmp: Path) -> Tuple[Any, List[str]]:
    import zotwise.consolidate.command as command
    from consolidate_fakes import library
    cfg, _, _ = library(tmp)
    _point(cfg, command)
    return cfg, ["consolidate"]


def _discovery_main(factory: Any) -> None:
    """`zotwise discovery` with the fake embedder (the real one would load a model); the real session runner."""
    import zotwise.discovery.command as command
    real = command.discovery_main
    command.discovery_main = lambda argv, out=None: real(argv, out, factory)


def discovery_run(tmp: Path) -> Tuple[Any, List[str]]:
    import json
    import time
    import pytest
    import test_discovery_score_command as sc
    from zotwise.discovery import command, sunday
    from zotwise.net import reset_hosts
    from discovery_fakes import FakeWeb
    from related_fakes import FakeFactory
    from triage_fakes import write_hubs
    mp = pytest.MonkeyPatch()
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    web = FakeWeb({"api.crossref.org": sc._crossref, "api.openalex.org": sc._openalex},
                  headers={"api.openalex.org": sc.BUDGET})
    cfg = sc._setup(tmp, mp, web)
    write_hubs(cfg)
    library = json.loads((cfg.zotero_out_dir / "inventory.json").read_text())["items"]
    mp.setattr(sunday, "refresh_inventory", lambda c, fetch=None: library)
    mp.setattr(command, "ticks_step", lambda *a, **k: None)
    mp.setattr(time, "sleep", lambda s: None)
    _discovery_main(FakeFactory())
    return cfg, ["discovery", "run", "--feeds", "journal"]


def backlog_triage(tmp: Path) -> Tuple[Any, List[str]]:
    import time
    import pytest
    import test_discovery_backlog_triage as tb
    from zotwise.discovery import command
    from zotwise.discovery.backlog import triage as bt
    from triage_fakes import give_options, make_config, write_hubs
    mp = pytest.MonkeyPatch()
    cfg = make_config(tmp)
    write_hubs(cfg)
    give_options(mp)
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": []}')
    mp.setattr(command, "load_config", lambda: cfg)
    mp.setattr(bt, "SESSION_BATCH", 200)
    mp.setattr(time, "sleep", lambda s: None)
    tb._seed(cfg, 5)
    return cfg, ["discovery", "backlog", "triage", "--route", "subscription"]


HARNESSES: Dict[str, Callable[[Path], Tuple[Any, List[str]]]] = {
    "summaries": summaries,
    "equations": equations,
    "consolidate": consolidate,
    "discovery run": discovery_run,
    "backlog triage": backlog_triage,
}


def main(argv: List[str]) -> int:
    name, tmp = argv[0], Path(argv[1])
    tmp.mkdir(parents=True, exist_ok=True)
    # Session folders go to a system temp folder beside the library, as conftest sets it for in-process tests.
    import tempfile
    from ingest_fakes import system_temp_for
    system = system_temp_for(tmp)
    system.mkdir(exist_ok=True)
    tempfile.tempdir = str(system)
    cfg, args = HARNESSES[name](tmp)
    # The data folder, for the test to find the lock and the run log.
    (tmp / "data_dir").write_text(str(cfg.data_dir), encoding="utf-8")
    from zotwise.session_tmp import session_tmp
    (tmp / "session_tmp").write_text(str(session_tmp(cfg.data_dir)), encoding="utf-8")
    from zotwise.cli import main as cli_main
    return cli_main(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
