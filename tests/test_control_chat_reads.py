"""Every chat action, run for real on a fixture library: it leaves data/ and the vault as they were.

A chat may start only the actions marked `chat`, on the promise that they read and write nothing. A label can be
wrong (plain `discovery topics` took the discovery lock and opened its store read-write while marked read only),
so each zotwise chat action is run here, in this process, with the network and every child process refused, and
the files under the data folder and the vault are compared before and after. Only the command's own run log under
`logs/runs/` may appear. Each must also end with exit 0, or at the one stop this fixture is known to reach (STOPS),
so an action refused at parsing or stopped early cannot pass as having left everything alone. The scripts' checks (`scripts/*.sh --check`) run the repo's zotwise with its own
config.toml, so they cannot be pointed at a fixture here; their own tests cover them.
"""

import hashlib
import io
import json
import socket
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from zotwise import config as config_module
from zotwise.control.actions import actions
from zotwise.control.settings import ControlCaps
from zotwise.discovery.explore import tables as explore_tables

from sunday_fakes import add as add_candidate
from test_checks_calibrate import _fixture
from test_control_catalogue import _sample

CAPS = ControlCaps().as_dict()
# Values for the parameters an action cannot run without.
REQUIRED: Dict[str, Dict[str, Any]] = {
    "explore.estimate.dry_run": {"collection": "Chromatography"},
    "explore.show": {"name": "Look-around"},
    "explore.note.dry_run": {"name": "Look-around"},
    "ask.eval.report": {"name": "first"},
    "experiment.run.dry_run": {"name": "trial-1", "items": "PAPA0001", "repeats": 1},
    "experiment.consolidate.dry_run": {"name": "trial-1"},
    "experiment.summaries.dry_run": {"name": "trial-1", "route": "batch_api", "concepts": ["salt expulsion"]},
    "experiment.equations.dry_run": {"name": "trial-1", "route": "batch_api", "keys": "PAPA0001"},
    "ingest.rerun.dry_run": {"keys": "PAPA0001"},
    "ask.eval.dry_run": {"name": "trial-1"},
}


def _snapshot(*roots: Path) -> Dict[str, str]:
    """Every file under the roots and its content's hash, the command's own run logs left out."""
    out: Dict[str, str] = {}
    for root in roots:
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(root)
            if rel.parts[:2] == ("logs", "runs"):
                continue
            # SQLite's shared-memory index, and an empty write-ahead log, are what any reader of a WAL database
            # leaves beside it; a write shows in the database or in a log with frames.
            if p.name.endswith("-shm") or (p.name.endswith("-wal") and p.stat().st_size == 0):
                continue
            out[f"{root.name}/{rel}"] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _library(tmp_path: Path) -> Path:
    """config.toml for a fixture library: a corpus, a state database, an inventory and a discovery store."""
    data = _fixture(tmp_path)
    vault = tmp_path / "vault"
    vault.mkdir()
    from zotwise.discovery.store import open_store, store_path
    from zotwise.discovery.triage.store import ensure_tables
    conn = open_store(store_path(data))
    ensure_tables(conn)
    add_candidate(conn, "A fresh read paper", doi="10.9/fresh")
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 ("run1", "run", "2026-11-22T06:00:00+00:00", "2026-11-22T06:10:00+00:00", "ok",
                  json.dumps({"window": ["2026-11-08", "2026-11-22"]})))
    conn.execute("INSERT INTO topic_lists (computed_at, library_size, topics) VALUES (?, ?, ?)",
                 ("2026-11-21T00:00:00+00:00", 2, json.dumps([{"id": "T1", "name": "Topic", "papers": 5}])))
    # An explore run and an ask eval run, so the actions that name one read a real one.
    explore_tables.ensure(conn)
    conn.execute("INSERT INTO explore_runs (name, target, created_at, years, options, note_file, counts) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                 ("Look-around", "collection:Chromatography", "2026-12-01T10:00:00+00:00", 5, "{}",
                  "Literature/Discovery/Explore Look-around.md", "{}"))
    conn.commit()
    conn.close()
    # The explore estimate's collection, holding the first paper.
    inventory = data / "zotero" / "inventory.json"
    inv = json.loads(inventory.read_text(encoding="utf-8"))
    inv["collections"] = [{"key": "CHROM001", "name": "Chromatography", "parent_key": None}]
    inv["items"][0]["collections"] = ["CHROM001"]
    inventory.write_text(json.dumps(inv), encoding="utf-8")
    # One extraction JSON, of the inventory's first paper, in a version folder: the hubs dry run gets past its
    # corpus check and runs as far as this fixture lets it.
    record = json.loads((Path(__file__).parent / "fixtures" / "hand_made_0.6.0" / "TEST0103.json").read_text(
        encoding="utf-8"))
    key = inv["items"][0]["item_key"]
    record["source"]["item_key"] = key
    # Extracted from the PDF the inventory holds, so the paper is in the corpus, not held out as changed.
    record["source"]["pdf_sha256"] = inv["items"][0]["attachments"][0]["sha256"]
    version_dir = data / "out" / "0.6.0"
    version_dir.mkdir(parents=True, exist_ok=True)
    (version_dir / f"{key}.json").write_text(json.dumps(record), encoding="utf-8")
    run = data / "ask_eval" / "first"
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"name": "first", "model": "claude-opus-5-5", "questions": []}),
                                  encoding="utf-8")
    (run / "questions.yaml").write_text("questions:\n  - id: 1\n    type: value\n    question: Q\n",
                                        encoding="utf-8")
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "{vault}"\ndata_dir = "{data}"\nmodel = "claude-opus-5"\n'
                    # The fixture's one paper makes each of its concepts a summary candidate.
                    'summary_min_papers = 1\n'
                    f'zotero_api = "http://127.0.0.1:23119/api"\nzotero_data_dir = "{tmp_path / "Zotero"}"\n',
                    encoding="utf-8")
    _build(path)
    return path


def _build(config: Path) -> None:
    """The concept index and the corpus database, built by their own commands from the fixture's extraction, so
    the actions that read them (hubs, map, summaries, consolidate, db status) run to their end, not to a missing
    table."""
    from zotwise.cli import main
    saved = config_module.load_config.__defaults__
    config_module.load_config.__defaults__ = (config,)
    sink = io.StringIO()
    try:
        with redirect_stdout(sink), redirect_stderr(sink):
            for argv in (["index"], ["db", "build"]):
                assert main(argv) == 0, sink.getvalue()
    finally:
        config_module.load_config.__defaults__ = saved


# The chat actions this fixture cannot carry to the end, each with its exit code and the line that says where it
# stopped: what they read before that stop is still compared. Any other stop, an exit at argument parsing among
# them, fails the test.
STOPS: Dict[str, Tuple[int, str]] = {
    # Zotero's local API is refused here, as every network call is.
    "ingest.dry_run": (2, "no answer from http://127.0.0.1:23119"),
    "ingest.refused.dry_run": (2, "no answer from http://127.0.0.1:23119"),
    "ingest.rerun.dry_run": (2, "no answer from http://127.0.0.1:23119"),
    "ingest.rerun_older.dry_run": (2, "no answer from http://127.0.0.1:23119"),
    "ingest.rerun_model.dry_run": (2, "no answer from http://127.0.0.1:23119"),
    "explore.estimate.dry_run": (1, "no seed in the collection Chromatography"),
    # Naming and placing need a map, which only a real `map build` writes (embeddings of every hub, more than this
    # fixture's one paper can group). Each stops when it reads the map file, after its hub inputs and before
    # anything it could write.
    "map.name.dry_run": (1, "No map yet: run `zotwise map build` first."),
    "map.place.dry_run": (1, "No map yet: run `zotwise map build` first."),
    # The fixture's one paper has no equation left empty.
    "experiment.equations.dry_run": (1, "no equation of these items can be transcribed"),
    # Files written by hand, which the fixture has none of.
    "discovery.run.plan": (1, "watchlist.toml: not found"),
    "ask.eval.dry_run": (1, "no questions file or skill folder"),
    # Doctor finds faults on a fixture (no claude, no Zotero); a fault is exit 1. Which ones: DOCTOR_FAILS.
    # The claude check's reason differs by machine (a command that fails here, none on the PATH on CI): the
    # check is named, not its reason.
    "doctor": (1, "fail  claude: "),
    "doctor.no_zotero": (1, "fail  claude: "),
}
# The checks doctor fails on this fixture, by name: no claude command can run here, so it cannot say it is signed
# in, and Zotero's local API is refused (the no-Zotero doctor skips that check).
DOCTOR_FAILS: Dict[str, set] = {"doctor": {"claude", "claude login", "zotero"},
                                "doctor.no_zotero": {"claude", "claude login"}}
# Stops that end in an exception, not an exit code: listed so each one is seen, and fails the day it changes.
RAISES: Dict[str, Tuple[type, str]] = {}


def _refuse(*_a: Any, **_k: Any) -> Any:
    raise OSError("refused in this test")


def _chat_actions() -> List[Any]:
    return [a for a in actions() if a.chat and a.program == "zotwise"]


def test_the_chat_actions_are_labelled_reads() -> None:
    chat = [a for a in actions() if a.chat]
    assert len(chat) > 20 and len(_chat_actions()) > 40
    for a in chat:
        assert a.kind == "read" and a.model_task is None and a.paid == "" and not a.network, a.name
        # No flag that makes a command write.
        assert not set(a.fixed) & {"--apply", "--fill", "--recompute", "--now", "--install", "--uninstall",
                                   "--refresh", "--redo", "--override"}, a.name


@pytest.mark.parametrize("action", _chat_actions(), ids=lambda a: a.name)
def test_a_chat_action_leaves_the_library_as_it_was(action: Any, tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    from zotwise.cli import main
    from zotwise.doctor import checks, command as doctor_command
    config = _library(tmp_path)
    # Every reader of config.toml reads the fixture's: the loaders take the path as a default argument.
    monkeypatch.setattr(config_module.load_config, "__defaults__", (config,))
    monkeypatch.setattr(checks.config, "__defaults__", (config,))
    for fn in (doctor_command.run_checks, doctor_command.doctor_main):
        defaults = tuple(config if d == config_module.CONFIG_PATH else d for d in fn.__defaults__ or ())
        monkeypatch.setattr(fn, "__defaults__", defaults)
    # The equations actions look for poppler's pdftoppm before anything else; CI's runner has none. A path that is
    # never run (no child process may start below) lets them reach the stop this fixture is known to reach.
    from zotwise.equations import pages as equation_pages, run as equations_run
    monkeypatch.setattr(equation_pages, "find_pdftoppm", lambda: Path("/nonexistent/pdftoppm"))
    monkeypatch.setattr(equations_run, "find_pdftoppm", lambda: Path("/nonexistent/pdftoppm"))
    # No network and no child process (claude, Zotero, git): a chat action must not need them to stay a read.
    monkeypatch.setattr(socket.socket, "connect", _refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", _refuse)
    monkeypatch.setattr(subprocess, "run", _refuse)
    monkeypatch.setattr(subprocess, "Popen", _refuse)
    data, vault = tmp_path / "data", tmp_path / "vault"
    given = {q.name: _sample(q) for q in action.all_params() if q.required or q.cap}
    given = {k: v for k, v in given.items() if k not in action.one_of}
    argv, _ = action.argv({**given, **REQUIRED.get(action.name, {})}, CAPS, prefix=["zotwise"])
    before = _snapshot(data, vault)
    sink = io.StringIO()
    raised: Optional[BaseException] = None
    with redirect_stdout(sink), redirect_stderr(sink):
        try:
            code: Any = main(argv[1:])
        except SystemExit as exc:
            code = exc.code
        except Exception as exc:   # noqa: BLE001 (kept so the files are still compared, then checked below)
            code, raised = None, exc
    said = sink.getvalue()
    if action.name in RAISES:
        kind, text = RAISES[action.name]
        assert isinstance(raised, kind) and text in str(raised), f"{action.name}: {raised!r}\n{said[-2000:]}"
    else:
        assert raised is None, f"{action.name} raised {raised!r}\n{said[-2000:]}"
        want, text = STOPS.get(action.name, (0, ""))
        assert code == want and text in said, f"{action.name} ({' '.join(argv)}) exited {code}\n{said[-2000:]}"
        if action.name in DOCTOR_FAILS:
            # Exit 1 for the faults this fixture has, and those only: a check failing for another reason is a bug.
            failed = {line[len("fail  "):].split(":", 1)[0] for line in said.splitlines() if line.startswith("fail  ")}
            assert failed == DOCTOR_FAILS[action.name], f"{action.name}: {failed}\n{said[-2000:]}"
    after = _snapshot(data, vault)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert not changed, f"{action.name} ({' '.join(argv)}) changed {changed}\n{sink.getvalue()[-2000:]}"
