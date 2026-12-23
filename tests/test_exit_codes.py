"""One set of exit codes across every command: 0 done, 1 any other stop, 2 Zotero or `claude` unreachable or not
signed in, 3 a usage cap or limit, 4 check thresholds unset, 5 a lock another process holds. The scripts and the
app act on these numbers, so a command that used its own would be misread."""

import ast
import io
import sys
from typing import List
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


def _target_name(target: ast.AST):
    """The name an assignment binds: `code`, `stop_code`, or the attribute of `t.code` and `self.o.code`."""
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def _bound(node: ast.AST):
    """(name, value) for each target of an assignment, tuple unpacking `a, b.code = x, 3` included."""
    if isinstance(node, ast.Assign):
        pairs = [(t, node.value) for t in node.targets]
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        pairs = [(node.target, node.value)]
    else:
        return
    for target, value in pairs:
        if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple):
            for t, v in zip(target.elts, value.elts):
                if _target_name(t) is not None:
                    yield _target_name(t), v
        elif _target_name(target) is not None:
            yield _target_name(target), value


def _exit_values(tree: ast.AST):
    """(node, expression) for every place a module gives an exit code: a return, an assignment to a name or
    attribute ending in `code` (`code`, `exit_code`, `stop_code`, `t.code`), and `sys.exit(...)` or
    `SystemExit(...)`."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Return) and node.value is not None:
            yield node, node.value
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for name, value in _bound(node):
                if name.endswith("code"):
                    yield node, value
        elif isinstance(node, ast.Call) and node.args and (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "exit"
                 and isinstance(node.func.value, ast.Name) and node.func.value.id == "sys")
                or (isinstance(node.func, ast.Name) and node.func.id == "SystemExit")):
            yield node, node.args[0]


def _code_names(node: ast.AST):
    """The names an exit expression can give, in the places `_literal_codes` reads numbers: `STOP_LIMIT`,
    `A if x else B`, `a or B`, `(B, result)`."""
    if isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, ast.IfExp):
        yield from _code_names(node.body)
        yield from _code_names(node.orelse)
    elif isinstance(node, ast.BoolOp):
        for value in node.values:
            yield from _code_names(value)
    elif isinstance(node, ast.Tuple) and node.elts:
        yield from _code_names(node.elts[0])


def test_no_command_writes_3_4_or_5_as_a_bare_number():
    # 3, 4 and 5 each mean one thing to the scripts and the app (a usage stop, the check thresholds unset, a held
    # lock), so they are always written by name: a bare 3 returned for some other stop would be waited out, a
    # bare 5 read as a lock. Returns, assignments to anything named `code` or ending in it (an attribute too),
    # plain, conditional or unpacked, and sys.exit or SystemExit are read. A bare 2 stays allowed: it is also
    # the code for arguments refused, as Python's own argument errors give it.
    bare = []
    for path, tree in _modules():
        for node, value in _exit_values(tree):
            if any(v in (3, 4, 5) for v in _literal_codes(value)):
                bare.append(f"{path.relative_to(SRC)}:{node.lineno}")
    assert bare == []


def _code_like(name: str) -> bool:
    return name.startswith(("STOP_", "EXIT")) or name.endswith("_CODE")


# Module names bound to a code number of their own and given as exit codes, each with the reason it stays.
OWN_NAMES_ALLOWED: dict = {}


def test_no_module_gives_an_exit_code_through_a_number_of_its_own():
    # `STOP_LOGIN, STOP_LIMIT = 2, 3` at module level and `t.code = STOP_LIMIT` later passes the bare-number
    # check, yet is a second copy of the codes that can drift. A module-level name that reads as a code
    # (`STOP_*`, `EXIT*`, `*_CODE`) bound to 2 to 5 and then returned or given to a `code` is flagged; one only
    # counted or compared (`STOP_AFTER_FAILURES = 3`) is not, nor a status that is no code (`WITHDRAWN = 2`).
    own = []
    for path, tree in _modules():
        rel = str(path.relative_to(SRC))
        if rel == "exit_codes.py":
            continue
        numbered = {name for node in tree.body for name, value in _bound(node)
                    if any(v in (2, 3, 4, 5) for v in _literal_codes(value)) and _code_like(name)}
        used = {n for _, value in _exit_values(tree) for n in _code_names(value)}
        for name in sorted((numbered & used) - OWN_NAMES_ALLOWED.get(rel, set())):
            own.append(f"{rel}: {name}")
    assert own == []


def _catches_lock_held(handler: ast.ExceptHandler) -> bool:
    kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(k, ast.Name) and k.id == "LockHeld" for k in kinds)


# The one handler that is not a stop: the nightly collect waits for the lock for hours, then gives up for the
# night as a normal outcome, so the script does not count it as a failure. Named by its file and the words it says,
# so another handler in the same file is held to exit 5 like any other.
GIVES_WAY = {("discovery/command.py", "collect only: gave up for now")}


def _next_after(tree: ast.AST, handler: ast.ExceptHandler) -> List[ast.stmt]:
    """The statements after the `try` that holds `handler`, in the same block."""
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if not isinstance(block, list):
                continue
            for i, stmt in enumerate(block):
                if isinstance(stmt, ast.Try) and handler in stmt.handlers:
                    return block[i + 1:]
    return []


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
                # A handler that only notes the lock and falls through: the statement right after its `try` must
                # be the one that returns exit 5, so a handler that logs and goes on to `return 0` is caught.
                after = _next_after(tree, node)
                if after and "EXIT_LOCK" in ast.unparse(after[0]) and \
                        any(isinstance(r, ast.Return) for r in ast.walk(after[0])):
                    continue
                wrong.append(f"{rel}:{node.lineno} falls through without returning exit 5 next")
                continue
            values = {ast.unparse(r.value) for r in returns if r.value is not None}
            if values == {"EXIT_LOCK"}:
                continue
            if values == {"0"} and any(rel == f and words in ast.unparse(node) for f, words in GIVES_WAY):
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
    assert wr.ADD_EXITS == {2: "Zotero did not answer", 5: "a lock was still held"}


def test_the_exit_code_table_in_the_docs_names_every_code_with_its_meaning():
    # The scripts, the app and anyone reading docs/commands.md act on these numbers: the table there lists each code
    # zotwise uses, no other, each with the meaning exit_codes gives it.
    import re
    from zotwise.config import REPO_ROOT
    text = (REPO_ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
    table = text.split("## Exit codes", 1)[1].split("\n## ", 1)[0]
    rows = dict(re.findall(r"^\| (\d+) \| (.+) \|$", table, flags=re.M))
    codes = {getattr(exit_codes, name) for name in exit_codes.__all__}
    assert {int(c) for c in rows} == codes
    meanings = {exit_codes.EXIT_OK: "nothing to do", exit_codes.EXIT_STOP: "any other stop",
                exit_codes.EXIT_UNREACHABLE: "unreachable", exit_codes.EXIT_LIMIT: "usage cap",
                exit_codes.EXIT_UNSET: "thresholds are not set", exit_codes.EXIT_LOCK: "holds a lock"}
    for code, words in meanings.items():
        assert words in rows[str(code)].lower(), (code, rows[str(code)])
