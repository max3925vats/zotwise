"""Which zotwise is running: the package version, the commit this process loaded when it started and the
repository's commit now, for the status, `zotwise --version` and the app's Settings line. The commit is read from
the repository's files (no git run). Temp folders only."""

import json
import sys
from pathlib import Path

import pytest

from zotwise.config import Config
from zotwise.control import status, versions

A = "a" * 40
B = "b" * 40
C = "c" * 40


def _repo(root: Path, commit: str, branch: str = "main") -> Path:
    git = root / ".git"
    (git / "refs" / "heads").mkdir(parents=True, exist_ok=True)
    (git / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
    (git / "refs" / "heads" / branch).write_text(commit + "\n")
    return root


def _code(root: Path, files: dict) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def test_the_commit_is_read_from_a_branch_a_packed_ref_a_detached_head_and_a_worktree(tmp_path: Path) -> None:
    root = _repo(tmp_path / "plain", A)
    assert versions.read_commit(root) == A
    # A packed branch has no file of its own.
    packed = tmp_path / "packed"
    (packed / ".git").mkdir(parents=True)
    (packed / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (packed / ".git" / "packed-refs").write_text(f"# pack-refs with: peeled\n{B} refs/heads/main\n")
    assert versions.read_commit(packed) == B
    detached = tmp_path / "detached"
    (detached / ".git").mkdir(parents=True)
    (detached / ".git" / "HEAD").write_text(C + "\n")
    assert versions.read_commit(detached) == C
    # A worktree's .git is a file naming its own folder, whose branches live in the main repository's.
    main = _repo(tmp_path / "main", A, "side")
    wt_git = main / ".git" / "worktrees" / "wt"
    wt_git.mkdir(parents=True)
    (wt_git / "HEAD").write_text("ref: refs/heads/side\n")
    (wt_git / "commondir").write_text("../..\n")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_git}\n")
    assert versions.read_commit(wt) == A
    # Not a repository (an installed copy): no commit, never an error.
    assert versions.read_commit(tmp_path / "nowhere") is None


def test_the_loaded_commit_stays_while_the_repository_moves_on(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo", A)
    _code(root, {"src/zotwise/a.py": "one\n"})
    first = versions.section(root)
    assert first["loaded_commit"] == A and first["commit"] == A and first["version"] and first["behind"] is False
    # A pull after the server started that changed the code: this process still runs the code it loaded.
    _repo(root, B)
    _code(root, {"src/zotwise/a.py": "two\n"})
    later = versions.section(root)
    assert later["loaded_commit"] == A and later["commit"] == B and later["behind"] is True


def test_the_status_has_a_zotwise_section(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "vault").mkdir()
    snap = status.snapshot(Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data"))
    value = snap["zotwise"]["value"]
    assert {"version", "loaded_commit", "commit", "behind", "app_sha256"} <= set(value)
    assert value["loaded_commit"] == value["commit"]          # this process loaded the repository as it is
    assert snap["schema"] == 2 and "zotwise.loaded_commit" in snap["describe"] and "zotwise.app_sha256" in snap["describe"]


def test_the_text_status_says_when_the_running_code_is_behind() -> None:
    from zotwise.control.text import status_lines
    same = {"zotwise": {"ok": True, "value": {"version": "0.1.0", "loaded_commit": A, "commit": A, "behind": False}}}
    assert status_lines(same)[0] == f"zotwise 0.1.0 ({A[:7]})"
    moved = {"zotwise": {"ok": True, "value": {"version": "0.1.0", "loaded_commit": A, "commit": B, "behind": True}}}
    line = status_lines(moved)[0]
    assert A[:7] in line and B[:7] in line and "restart the Claude app" in line


def test_zotwise_version_prints_the_version_and_commit(capsys: pytest.CaptureFixture) -> None:
    from zotwise import cli
    assert cli.main(["--version"]) == 0
    out = capsys.readouterr().out.strip()
    commit = versions.read_commit(versions.REPO_ROOT)
    assert out.startswith("zotwise ") and (commit is None or f"({commit[:7]})" in out)


def test_the_stamp_step_writes_the_publish_copy_with_the_commit_and_date(tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    try:
        import app_stamp
    finally:
        sys.path.pop(0)
    page = Path(__file__).resolve().parents[1] / "app" / "zotwise.html"
    text = page.read_text(encoding="utf-8")
    assert app_stamp.MARK in text                      # the page as committed is unstamped
    out = tmp_path / "data" / ".app_publish.html"
    app_stamp.stamp(page, out, A, "2026-12-16T13:00:00+00:00")
    stamped = out.read_text(encoding="utf-8")
    assert app_stamp.MARK not in stamped
    build = json.loads(stamped.split("const APP_BUILD = ", 1)[1].split(";\n", 1)[0])
    # The page's hash as it is in the repository, before the stamp changes its build line.
    import hashlib
    assert build == {"commit": A, "date": "2026-12-16T13:00:00+00:00",
                     "app_sha256": hashlib.sha256(page.read_bytes()).hexdigest()}
    # Only the mark changes; the page in the repository is left as it is.
    assert stamped.replace(f"const APP_BUILD = {json.dumps(build)};", app_stamp.MARK) == text
    assert page.read_text(encoding="utf-8") == text


def test_the_stamp_script_refuses_a_page_without_its_mark(tmp_path: Path) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    try:
        import app_stamp
    finally:
        sys.path.pop(0)
    page = tmp_path / "page.html"
    page.write_text("<html></html>")
    with pytest.raises(ValueError):
        app_stamp.stamp(page, tmp_path / "out.html", A, "2026-12-16")
    assert not (tmp_path / "out.html").exists()


_FRESH = """
import json, sys
from pathlib import Path
import zotwise.config
root = Path(sys.argv[1])
# The repository this process serves, set before any zotwise.control module loads.
zotwise.config.REPO_ROOT = root
import zotwise.control.server
at_import = "zotwise.control.versions" in sys.modules
# A commit that changed the code after the server started, before its first status call.
(root / ".git" / "refs" / "heads" / "main").write_text(sys.argv[2] + "\\n")
(root / "src" / "zotwise" / "a.py").write_text("two\\n")
from zotwise.control import status
print(json.dumps({"at_import": at_import, "section": status.zotwise(None)}))
"""


def test_the_chat_server_reads_the_loaded_commit_when_it_starts_not_at_its_first_status(tmp_path: Path) -> None:
    import subprocess as sp
    from conftest import _POPEN_FOR_PIDS
    root = _repo(tmp_path / "repo", A)
    _code(root, {"src/zotwise/a.py": "one\n"})
    proc = _POPEN_FOR_PIDS([sys.executable, "-c", _FRESH, str(root), B], stdout=sp.PIPE, stderr=sp.PIPE, text=True)
    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 0, err
    got = json.loads(out.strip().splitlines()[-1])
    # Read when the server's modules loaded; a commit after that leaves it, and the repository's moves on.
    assert got["at_import"] is True
    assert got["section"]["loaded_commit"] == A and got["section"]["commit"] == B and got["section"]["behind"]


def _stamp_module():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    try:
        import app_stamp
    finally:
        sys.path.pop(0)
    return app_stamp


def _fake_git(answers):
    def git(*args: str) -> str:
        found = answers[args[0]]
        if isinstance(found, Exception):
            raise found
        return found
    return git


def test_the_stamp_step_writes_beside_the_main_checkouts_data_by_default(tmp_path: Path, monkeypatch, capsys) -> None:
    app_stamp = _stamp_module()
    main = tmp_path / "main"
    monkeypatch.setattr(app_stamp, "_git", _fake_git({"rev-parse": A, "status": ""}))
    monkeypatch.setattr(app_stamp, "_main_checkout", lambda: main)
    assert app_stamp.main([]) == 0
    out = main / "data" / ".app_publish.html"
    assert A in out.read_text(encoding="utf-8") and '"app_sha256": "' in out.read_text(encoding="utf-8")
    got = capsys.readouterr()
    assert str(out) in got.out and got.err == ""


def test_the_stamp_step_refuses_a_page_with_changes_not_committed(tmp_path: Path, monkeypatch, capsys) -> None:
    app_stamp = _stamp_module()
    monkeypatch.setattr(app_stamp, "_git", _fake_git({"rev-parse": A, "status": " M app/zotwise.html"}))
    out = tmp_path / "out.html"
    assert app_stamp.main(["--out", str(out)]) == 1
    got = capsys.readouterr()
    assert "not committed" in got.err and got.out == "" and not out.exists()
    # --allow-changes stamps it anyway.
    assert app_stamp.main(["--out", str(out), "--allow-changes"]) == 0 and out.exists()


def test_the_stamp_step_says_when_git_cannot_be_read(tmp_path: Path, monkeypatch, capsys) -> None:
    import subprocess as sp
    app_stamp = _stamp_module()
    monkeypatch.setattr(app_stamp, "_git", _fake_git({"rev-parse": sp.CalledProcessError(128, "git"), "status": ""}))
    assert app_stamp.main(["--out", str(tmp_path / "out.html")]) == 1
    got = capsys.readouterr()
    assert "could not read the commit" in got.err and got.out == ""


def test_the_app_page_hash_follows_the_page_alone(tmp_path: Path) -> None:
    import hashlib
    root = _repo(tmp_path / "repo", A)
    (root / "app").mkdir()
    page = root / "app" / "zotwise.html"
    page.write_text("one")
    first = versions.section(root)["app_sha256"]
    assert first == hashlib.sha256(b"one").hexdigest()
    # A commit elsewhere changes nothing the app compares.
    _repo(root, B)
    (root / "README").write_text("other")
    assert versions.section(root)["app_sha256"] == first
    page.write_text("two")
    assert versions.section(root)["app_sha256"] == hashlib.sha256(b"two").hexdigest()
    # No page there (an installed copy): none, never an error.
    assert versions.section(tmp_path / "nowhere")["app_sha256"] is None



# Behind only when the code a process loads changed: the files under `src/` and `scripts/`, paths and contents, read
# when the process started and again now. Commits alone, and files outside those folders, do not count.

def _loaded(tmp_path: Path) -> Path:
    root = _repo(tmp_path / "repo", A)
    _code(root, {"src/zotwise/a.py": "one\n", "scripts/run.sh": "echo\n", "notes/plan.md": "plan\n",
                 "docs/d.md": "doc\n"})
    assert versions.section(root)["behind"] is False
    return root


def test_a_commit_that_touches_only_specs_or_docs_is_not_behind(tmp_path: Path) -> None:
    root = _loaded(tmp_path)
    _repo(root, B)
    _code(root, {"notes/plan.md": "decided\n", "docs/d.md": "more\n", "README.md": "new\n"})
    found = versions.section(root)
    assert found["loaded_commit"] == A and found["commit"] == B and found["behind"] is False


@pytest.mark.parametrize("path", ["src/zotwise/a.py", "scripts/run.sh", "src/zotwise/new.py", "scripts/new.py"])
def test_an_edit_under_src_or_scripts_is_behind_committed_or_not(tmp_path: Path, path: str) -> None:
    root = _loaded(tmp_path)
    # Not committed: the commit stays, but the code this process would load now is not what it loaded.
    _code(root, {path: "changed\n"})
    found = versions.section(root)
    assert found["commit"] == found["loaded_commit"] == A and found["behind"] is True


def test_a_file_removed_or_renamed_under_src_is_behind(tmp_path: Path) -> None:
    root = _loaded(tmp_path)
    (root / "src" / "zotwise" / "a.py").rename(root / "src" / "zotwise" / "b.py")
    assert versions.section(root)["behind"] is True
    (root / "src" / "zotwise" / "b.py").rename(root / "src" / "zotwise" / "a.py")
    assert versions.section(root)["behind"] is False
    (root / "scripts" / "run.sh").unlink()
    assert versions.section(root)["behind"] is True


def test_caches_and_hidden_files_under_the_code_folders_do_not_count(tmp_path: Path) -> None:
    # Importing a module writes its bytecode, and mypy, ruff and Finder leave their own files: none is code.
    root = _loaded(tmp_path)
    _code(root, {"src/zotwise/__pycache__/a.cpython-311.pyc": "bytes", "scripts/.mypy_cache/x.json": "{}",
                 "src/.DS_Store": "x", "scripts/__pycache__/run.cpython-311.pyc": "bytes"})
    assert versions.section(root)["behind"] is False


def test_the_code_digest_runs_no_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    root = _loaded(tmp_path)
    _code(root, {"src/zotwise/a.py": "changed\n"})

    def refuse(*args, **kwargs):
        raise AssertionError("the status started a process")
    monkeypatch.setattr(subprocess, "Popen", refuse)
    assert versions.section(root)["behind"] is True


def test_an_installed_copy_with_no_git_still_reads_behind_from_its_code(tmp_path: Path) -> None:
    root = tmp_path / "installed"
    _code(root, {"src/zotwise/a.py": "one\n"})
    assert versions.section(root)["behind"] is False and versions.section(root)["commit"] is None
    _code(root, {"src/zotwise/a.py": "two\n"})
    assert versions.section(root)["behind"] is True



# The stamp step run for real, with git, in a repository with a worktree: where it writes, which changes stop it,
# and the warning when the main checkout's page is not the one stamped.

def _git_in(root: Path, *args: str) -> str:
    import subprocess as sp
    from conftest import _POPEN_FOR_PIDS
    proc = _POPEN_FOR_PIDS(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com",
                            "-c", "commit.gpgsign=false", *args], stdout=sp.PIPE, stderr=sp.PIPE, text=True)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err
    return out.strip()


@pytest.fixture
def stamp_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import shutil
    import subprocess as sp
    from conftest import _POPEN_FOR_PIDS
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    monkeypatch.setattr(sp, "Popen", _POPEN_FOR_PIDS)     # the stamp step runs git, as it does for real
    app_stamp = _stamp_module()
    page = (Path(__file__).resolve().parents[1] / "app" / "zotwise.html").read_text(encoding="utf-8")
    main = tmp_path / "main"
    (main / "app").mkdir(parents=True)
    (main / "app" / "zotwise.html").write_text(page, encoding="utf-8")
    (main / "README.md").write_text("readme\n")
    _git_in(main, "init", "-q", "-b", "main")
    _git_in(main, "add", "-A")
    _git_in(main, "commit", "-q", "-m", "x")
    wt = tmp_path / "wt"
    _git_in(main, "worktree", "add", "-q", "-b", "side", str(wt))
    monkeypatch.setattr(app_stamp, "ROOT", wt)
    monkeypatch.setattr(app_stamp, "PAGE", wt / "app" / "zotwise.html")
    return app_stamp, main, wt


def test_the_stamp_step_from_a_worktree_writes_into_the_main_checkouts_data(stamp_repo, capsys) -> None:
    app_stamp, main, wt = stamp_repo
    # Another file not committed never stops the stamp: only the page's own changes do.
    (wt / "README.md").write_text("edited\n")
    assert app_stamp.main([]) == 0, capsys.readouterr().err
    out = main / "data" / ".app_publish.html"
    assert out.exists() and not (wt / "data").exists()
    got = capsys.readouterr()
    assert str(out) in got.out and got.err == ""
    (wt / "app" / "zotwise.html").write_text((wt / "app" / "zotwise.html").read_text() + "\n")
    assert app_stamp.main([]) == 1 and "not committed" in capsys.readouterr().err


def test_the_stamp_step_warns_when_the_main_checkouts_page_differs(stamp_repo, capsys) -> None:
    # The installed app compares its stamp with the page in the folder Setup points at, the main checkout: a page
    # stamped from a worktree that main does not have yet would read "changed" there at once.
    app_stamp, main, wt = stamp_repo
    page = wt / "app" / "zotwise.html"
    page.write_text(page.read_text() + "<!-- newer -->\n")
    _git_in(wt, "commit", "-q", "-am", "newer page")
    assert app_stamp.main([]) == 0
    err = capsys.readouterr().err
    assert "warning:" in err and str(main / "app" / "zotwise.html") in err and "differs" in err
