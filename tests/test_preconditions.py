"""scripts/preconditions.sh's login check, run in bash against fake `claude` binaries. The check reads
`claude auth status --json`, passes only on `"loggedIn": true`, and never repeats what claude printed: the status
names the account. Nothing here starts a real claude.
"""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict

import pytest

from zotwise.config import REPO_ROOT

from test_weekly_run import REAL_POPEN

PRECONDITIONS = REPO_ROOT / "scripts" / "preconditions.sh"
# Stands in for the account details the real status JSON carries; it must never appear in the check's output.
ACCOUNT = "someone@example.org"
# The check reads the flag with the project's Python through uv, so the narrow PATH below must still find uv, on
# macOS (Homebrew) and on CI's Linux alike.
_UV = shutil.which("uv")
UV_DIR = str(Path(_UV).parent) if _UV else ""


def _env(*first: Path) -> Dict[str, str]:
    """A narrow PATH (the fakes, then uv's folder and the system's) and HOME, which uv needs for its cache."""
    parts = [str(d) for d in first] + ([UV_DIR] if UV_DIR else []) + ["/usr/bin", "/bin"]
    return {"PATH": ":".join(parts), "HOME": os.environ.get("HOME", "/tmp")}


def _check(tmp_path: Path, said: str, code: int = 0, plutil: bool = False) -> Dict[str, object]:
    """Runs claude_check with a fake claude whose `auth status` prints `said` and exits `code`. With `plutil`, a
    `plutil` that always fails comes first on PATH, as on a system without the macOS tool."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    if plutil:
        fake = bin_dir / "plutil"
        fake.write_text("#!/usr/bin/env bash\nexit 127\n")
        fake.chmod(0o755)
    args_file = tmp_path / "claude_args"
    claude = bin_dir / "claude"
    claude.write_text(f"#!/usr/bin/env bash\necho \"$*\" >> '{args_file}'\ncat <<'EOF'\n{said}\nEOF\nexit {code}\n")
    claude.chmod(0o755)
    script = f"source '{PRECONDITIONS}'\nclaude_check\n"
    proc = REAL_POPEN(["bash", "-c", script], env=_env(bin_dir), stdout=subprocess.PIPE,
                      stderr=subprocess.STDOUT, text=True)
    out, _ = proc.communicate(timeout=60)
    args = args_file.read_text().splitlines() if args_file.exists() else []
    return {"code": proc.returncode, "out": out, "args": args}


def test_logged_in_true_passes_and_asks_for_json(tmp_path):
    r = _check(tmp_path, f'{{"loggedIn": true, "authMethod": "claude.ai", "email": "{ACCOUNT}"}}')
    assert r["code"] == 0 and r["out"] == ""
    assert r["args"] == ["auth status --json"]


def test_logged_in_true_passes_without_the_macos_plutil(tmp_path):
    """The flag is read with the project's Python, so the check behaves the same where plutil is missing (Linux)."""
    r = _check(tmp_path, f'{{"loggedIn": true, "email": "{ACCOUNT}"}}', plutil=True)
    assert r["code"] == 0 and r["out"] == ""


@pytest.mark.parametrize("said,code", [
    (f'{{"loggedIn": false, "email": "{ACCOUNT}"}}', 1),
    (f'{{"loggedIn": false, "email": "{ACCOUNT}"}}', 0),
    (f'{{"loggedIn": "true", "email": "{ACCOUNT}"}}', 0),          # a string is not the flag
    (f'{{"account": {{"loggedIn": true, "email": "{ACCOUNT}"}}}}', 0),  # nested is not the top-level flag
    (f"Logged in as {ACCOUNT}", 0),                                # not JSON at all
    (f'{{"loggedIn": true, "email": "{ACCOUNT}"}}', 1),           # a failed command never passes
])
def test_anything_but_logged_in_true_refuses_without_repeating_what_claude_said(tmp_path, said, code):
    r = _check(tmp_path, said, code)
    assert r["code"] == 1
    assert r["out"].strip() == "Claude is not signed in (run claude, then /login)"
    assert ACCOUNT not in r["out"] and "loggedIn" not in r["out"]


def test_no_claude_command_says_so(tmp_path):
    proc = REAL_POPEN(["bash", "-c", f"source '{PRECONDITIONS}'\nclaude_check\n"], env={"PATH": "/usr/bin:/bin"},
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 1 and "claude command not found" in out
