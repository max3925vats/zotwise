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
    first = versions.section(root)
    assert first["loaded_commit"] == A and first["commit"] == A and first["version"]
    # A pull after the server started: this process still runs the code it loaded.
    _repo(root, B)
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
# A commit after the server started, before its first status call.
(root / ".git" / "refs" / "heads" / "main").write_text(sys.argv[2] + "\\n")
from zotwise.control import status
print(json.dumps({"at_import": at_import, "section": status.zotwise(None)}))
"""


def test_the_chat_server_reads_the_loaded_commit_when_it_starts_not_at_its_first_status(tmp_path: Path) -> None:
    import subprocess as sp
    from conftest import _POPEN_FOR_PIDS
    root = _repo(tmp_path / "repo", A)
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



# Behind only when the code a process loads changed: `src/` or `scripts/` differ between the loaded commit and the
# repository's, read from git's own object files (loose, or packed as deltas), never by running git.

def _git(root: Path, *args: str) -> str:
    import subprocess as sp
    from conftest import _POPEN_FOR_PIDS
    proc = _POPEN_FOR_PIDS(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com",
                            "-c", "commit.gpgsign=false", *args], stdout=sp.PIPE, stderr=sp.PIPE, text=True)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err
    return out.strip()


def _commit(root: Path, files: dict) -> str:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "x")
    return _git(root, "rev-parse", "HEAD")


def _real_repo(tmp_path: Path) -> Path:
    import shutil
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    root = tmp_path / "real"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    # Long enough that a later change is stored as a delta once packed.
    body = "".join(f"line {i}\n" for i in range(400))
    # Many top-level entries, so that once packed the root tree of a later commit is stored as a delta too.
    _commit(root, {"src/zotwise/a.py": body, "scripts/run.sh": body, "notes/plan.md": body, "docs/d.md": body,
                   **{f"file_{i:03d}_with_a_long_name.txt": str(i) for i in range(120)}})
    return root


def _repack(root: Path) -> None:
    _git(root, "repack", "-a", "-d", "-f", "-q")
    assert not list((root / ".git" / "objects").glob("??/*"))       # every object is in the pack now
    # The pack stores a tree as a delta against another, so reading it goes through the delta path.
    listed = _git(root, "verify-pack", "-v", *map(str, (root / ".git" / "objects" / "pack").glob("*.idx")))
    assert any(len(x.split()) >= 7 and x.split()[1] == "tree" for x in listed.splitlines()), listed


@pytest.mark.parametrize("packed", [False, True])
def test_a_commit_that_touches_only_specs_or_docs_is_not_behind(tmp_path: Path, packed: bool) -> None:
    root = _real_repo(tmp_path)
    loaded = versions.section(root)["loaded_commit"]
    body = "".join(f"line {i}\n" for i in range(400))
    later = _commit(root, {"notes/plan.md": body + "decided\n", "docs/d.md": body + "more\n"})
    if packed:
        _repack(root)
    found = versions.section(root)
    assert found["loaded_commit"] == loaded and found["commit"] == later and found["behind"] is False


@pytest.mark.parametrize("packed", [False, True])
@pytest.mark.parametrize("path", ["src/zotwise/a.py", "scripts/run.sh", "src/zotwise/new.py"])
def test_a_commit_that_changes_src_or_scripts_is_behind(tmp_path: Path, packed: bool, path: str) -> None:
    root = _real_repo(tmp_path)
    versions.section(root)
    body = "".join(f"line {i}\n" for i in range(400))
    _commit(root, {path: body + "changed\n"})
    if packed:
        _repack(root)
    assert versions.section(root)["behind"] is True


def test_the_code_comparison_runs_no_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite's guard refuses every process this test does not start itself: the status reads files only.
    import subprocess
    root = _real_repo(tmp_path)
    versions.section(root)
    _commit(root, {"src/zotwise/a.py": "changed\n"})
    _git(root, "repack", "-a", "-d", "-q")

    def refuse(*args, **kwargs):
        raise AssertionError("the status started a process")
    monkeypatch.setattr(subprocess, "Popen", refuse)
    assert versions.section(root)["behind"] is True


def test_commits_whose_objects_cannot_be_read_count_as_behind_when_they_differ(tmp_path: Path) -> None:
    # A ref with no objects behind it (as in a damaged or shallow copy): the code may have changed, so say so.
    root = _repo(tmp_path / "repo", A)
    versions.section(root)
    _repo(root, B)
    assert versions.section(root)["behind"] is True
