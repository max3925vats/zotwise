"""One set of exit codes across every command: 0 done, 1 any other stop, 2 Zotero or `claude` unreachable or not
signed in, 3 a usage cap or limit, 4 check thresholds unset, 5 a lock another process holds. The scripts and the
app act on these numbers, so a command that used its own would be misread."""

import ast
import io
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from map_fakes import make_db
from zotwise import exit_codes
from zotwise.conceptmap import run as map_run
from zotwise.conceptmap.grouping import group_hubs
from zotwise.conceptmap.inputs import read_inputs
from zotwise.conceptmap.place import fold_in
from zotwise.consolidate.session import AUTH, USAGE_LIMIT, SessionResult
from zotwise.lock import LIBRARY, lock_path, run_locked

SRC = Path(__file__).resolve().parents[1] / "src" / "zotwise"
sys.path.insert(0, str(SRC.parents[1] / "scripts"))
import weekly_report as wr  # noqa: E402


def test_the_numbers():
    assert (exit_codes.EXIT_OK, exit_codes.EXIT_STOP, exit_codes.EXIT_UNREACHABLE, exit_codes.EXIT_LIMIT,
            exit_codes.EXIT_UNSET, exit_codes.EXIT_LOCK) == (0, 1, 2, 3, 4, 5)


def _modules():
    for path in sorted(SRC.rglob("*.py")):
        yield path, ast.parse(path.read_text(encoding="utf-8"))


def test_no_module_numbers_an_exit_code_of_its_own():
    # A module-level `EXIT_X = 2` is how the codes drifted apart; every module imports them instead.
    own = []
    for path, tree in _modules():
        if path.name == "exit_codes.py":
            continue
        for node in tree.body:
            if isinstance(node, ast.Assign):
                names = [n.id for t in node.targets for n in ast.walk(t) if isinstance(n, ast.Name)]
                if any(n.startswith("EXIT_") for n in names):
                    own.append(f"{path.relative_to(SRC)}:{node.lineno}")
    assert own == []


def _literal_codes(node: ast.AST):
    """The integer constants an exit expression can give: `3`, `3 if x else 0`, `a or 3`, `(3, result)`."""
    if isinstance(node, ast.Constant) and type(node.value) is int:
        yield node.value
    elif isinstance(node, ast.IfExp):
        yield from _literal_codes(node.body)
        yield from _literal_codes(node.orelse)
    elif isinstance(node, ast.BoolOp):
        for value in node.values:
            yield from _literal_codes(value)
    elif isinstance(node, ast.Tuple) and node.elts:
        yield from _literal_codes(node.elts[0])


def test_no_command_writes_3_4_or_5_as_a_bare_number():
    # 3, 4 and 5 each mean one thing to the scripts and the app (a usage stop, the check thresholds unset, a held
    # lock), so they are always written by name: a bare 3 returned for some other stop would be waited out, a
    # bare 5 read as a lock. Returns and `code = ...` assignments, plain or conditional, are read.
    bare = []
    for path, tree in _modules():
        for node in ast.walk(tree):
            values: list = []
            if isinstance(node, ast.Return) and node.value is not None:
                values = list(_literal_codes(node.value))
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in ("code", "exit_code"):
                        values += list(_literal_codes(node.value))
                    elif isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                        values += [v for t, e in zip(target.elts, node.value.elts)
                                   if isinstance(t, ast.Name) and t.id == "code" for v in _literal_codes(e)]
            if any(v in (3, 4, 5) for v in values):
                bare.append(f"{path.relative_to(SRC)}:{node.lineno}")
    assert bare == []


def _catches_lock_held(handler: ast.ExceptHandler) -> bool:
    kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(k, ast.Name) and k.id == "LockHeld" for k in kinds)


# The one handler that is not a stop: the nightly collect waits for the lock for hours, then gives up for the
# night as a normal outcome, so the script does not count it as a failure.
GIVES_WAY = {"discovery/command.py"}


def test_every_held_lock_handler_returns_exit_5():
    wrong = []
    for path, tree in _modules():
        rel = str(path.relative_to(SRC))
        if rel == "lock.py":
            continue
        for node in ast.walk(tree):
            if not (isinstance(node, ast.ExceptHandler) and node.type is not None and _catches_lock_held(node)):
                continue
            # A handler that also catches another error would give that error exit 5 too.
            if isinstance(node.type, ast.Tuple):
                wrong.append(f"{rel}:{node.lineno} catches LockHeld with another error")
                continue
            returns = [r for r in ast.walk(node) if isinstance(r, ast.Return)]
            if not returns:
                continue
            values = {ast.unparse(r.value) for r in returns if r.value is not None}
            if values == {"EXIT_LOCK"}:
                continue
            if rel in GIVES_WAY and values == {"0"}:
                continue
            wrong.append(f"{rel}:{node.lineno} returns {sorted(values)}")
    assert wrong == []


def test_run_locked_returns_5_on_a_held_lock(tmp_path):
    path = lock_path(tmp_path, LIBRARY)
    path.write_text("pid 1 another run\n")   # pid 1 is always alive, so the lock is not stale
    said = []
    code = run_locked(tmp_path, (LIBRARY,), "test", lambda: 0, said.append)
    assert code == 5 and said and "holds" in said[0]


@pytest.fixture
def naming(tmp_path):
    inputs = read_inputs(make_db(tmp_path / "corpus.sqlite"), 3)
    g = group_hubs(inputs)
    cmap = fold_in(None, g, inputs)[0]
    cfg = SimpleNamespace(data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    return cfg, cmap, inputs


def _name(naming, monkeypatch, outcome=None, usage=None):
    cfg, cmap, inputs = naming
    calls = []

    def session(*args, **kwargs):
        calls.append(1)
        return SessionResult(outcome, "stopped", limit_text="limit text")

    monkeypatch.setattr(map_run, "_session", session)
    out = io.StringIO()
    opts = map_run.NameOptions("claude-opus-5-5", "high", usage=usage)
    code, named = map_run.name_groups(cfg, cmap, inputs, cmap.groups, out, opts, None, Path("skill"))
    return code, named, calls, out.getvalue()


def test_map_naming_stops_at_a_cap_with_exit_3(naming, monkeypatch):
    monkeypatch.setattr(map_run, "skill_tag", lambda _d: "0.1.0")
    code, named, calls, text = _name(naming, monkeypatch, usage=lambda: "usage threshold: weekly 81%")
    assert code == 3 and named is None and calls == [] and "Stopped: usage threshold" in text


@pytest.mark.parametrize("outcome, code", [(USAGE_LIMIT, 3), (AUTH, 2)])
def test_map_naming_stops_at_a_limit_with_3_and_at_a_lost_login_with_2(naming, monkeypatch, outcome, code):
    monkeypatch.setattr(map_run, "skill_tag", lambda _d: "0.1.0")
    monkeypatch.setattr(map_run, "skill_hash", lambda _d: "0" * 16)
    got, named, calls, _ = _name(naming, monkeypatch, outcome=outcome)
    assert (got, named, calls) == (code, None, [1])


def test_the_weekly_note_names_each_code():
    assert wr.code_step("check", 5)["why"] == "zotwise check stopped: another zotwise run holds a lock"
    assert "usage limit" in wr.code_step("consolidate", 3)["why"]
    assert "not logged in" in wr.code_step("consolidate", 2)["why"]
    # `all` and `check` start no model session, so a 2 is never a login problem there.
    assert "not logged in" not in wr.code_step("all", 2)["why"]
    assert wr.ADD_EXITS == {2: "Zotero did not answer", 5: "a lock was held"}
