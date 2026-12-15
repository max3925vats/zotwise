"""scripts/redesign_test.sh on a fake zotwise and a fake auto_run.sh: the steps in order, an arm already done is
skipped, an arm left unfinished stops the script, and arm D needs the interests file."""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict

import pytest

# Taken at import, before the guard that keeps tests from starting processes is in place, as the other script
# tests do: these run only the script under test, on fakes.
REAL_POPEN = subprocess.Popen
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "redesign_test.sh"

# State: $FAKE_DIR/done_<arm> marks an arm judged. --left prints what is left; the interests key comes from env.
FAKE_ZOTWISE = r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/calls"
if [[ "$1 $2" == "config show" ]]; then
  # An unset key reads as null in `config show --json`, as the real command writes it.
  if [[ -n "${FAKE_INTERESTS:-}" ]]; then interests="\"$FAKE_INTERESTS\""; else interests=null; fi
  printf '{"keys": [{"key": "data_dir", "value": "%s"}, {"key": "triage_interests_file", "value": %s}]}\n' \
    "$FAKE_DATA" "$interests"
  exit 0
fi
for a in "$@"; do
  if [[ "$a" == --left ]]; then
    arm=""; prev=""
    for b in "$@"; do [[ "$prev" == --variant ]] && arm="$b"; prev="$b"; done
    if [[ -f "$FAKE_DIR/done_$arm" ]]; then echo "arm $arm (m:e, skill 0.3.0): 500 of 500 judged, 0 left"
    else echo "arm $arm (m:e, skill 0.3.0): 0 of 500 judged, 500 left"; fi
    echo "Log: x"
    exit 0
  fi
done
exit 0
"""
FAKE_AUTO_RUN = r"""#!/usr/bin/env bash
echo "auto_run $*" >> "$FAKE_DIR/calls"
arm=""; prev=""
for b in "$@"; do [[ "$prev" == --variant ]] && arm="$b"; prev="$b"; done
[[ "$arm" == "${FAKE_STOP_AT:-}" ]] && exit 0
touch "$FAKE_DIR/done_$arm"
"""


@pytest.fixture()
def fake(tmp_path):
    repo, bin_dir, fake_dir, data = tmp_path / "repo", tmp_path / "bin", tmp_path / "fake", tmp_path / "data"
    for d in (repo / "scripts", bin_dir, fake_dir, data):
        d.mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "scripts" / "redesign_test.sh")
    (repo / "scripts" / "auto_run.sh").write_text(FAKE_AUTO_RUN)
    (bin_dir / "zotwise").write_text(FAKE_ZOTWISE)
    (bin_dir / "zotwise").chmod(0o755)
    (bin_dir / "osascript").write_text("#!/usr/bin/env bash\necho \"$*\" >> \"$FAKE_DIR/notes\"\n")
    (bin_dir / "osascript").chmod(0o755)
    skill = repo / "data" / "skills" / "paper-triage-v0.3.0"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# paper-triage\n\nVersion 0.3.0.\n")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(fake_dir),
           "FAKE_DATA": str(data), "FAKE_INTERESTS": "/x/interests_v1.md"}
    return {"repo": repo, "dir": fake_dir, "data": data, "env": env}


def _run(fake, *args: str, **env: str) -> Dict[str, Any]:
    proc = REAL_POPEN(["bash", str(fake["repo"] / "scripts" / "redesign_test.sh"), *args], env={**fake["env"], **env},
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out, _ = proc.communicate(timeout=60)

    def read(name: str) -> list:
        path = fake["dir"] / name
        return path.read_text().splitlines() if path.exists() else []
    return {"code": proc.returncode, "out": out, "calls": read("calls"), "notes": read("notes")}


def test_runs_every_step_in_order_and_notifies(fake):
    r = _run(fake)
    assert r["code"] == 0, r["out"]
    steps = [c for c in r["calls"] if not c.startswith("config show") and "--left" not in c]
    # The tick files live under the configured data folder, wherever that is, not under the checkout's data/.
    ticks = f"{fake['data']}/tmp_design/discovery_rethink"
    assert steps[:4] == [
        f"discovery ticks import {ticks}/close_papers.md --list close-2026-12",
        f"discovery ticks import {ticks}/adjacent_sample_300.md --list adjacent-sample-2026-12 --all-seen",
        f"discovery ticks import {ticks}/not_sample_200.md --list not-sample-2026-12 --all-seen",
        "discovery triage-trial --sample redesign-2026-12 --from-ticks"]
    assert [s.split("--variant ")[1][0] for s in steps[4:7]] == ["B", "C", "D"]
    assert all("-r subscription --skill-dir data/skills/paper-triage-v0.3.0" in s for s in steps[4:7])
    assert steps[7] == "discovery triage-trial --sample redesign-2026-12 --score-ticks"
    assert "Done. Report:" in r["notes"][0]
    assert (fake["data"] / "discovery" / "redesign_test.log").exists()


def test_resumes_past_done_arms_and_stops_on_an_unfinished_one(fake):
    (fake["dir"] / "done_B").touch()
    r = _run(fake, "-W", "50", FAKE_STOP_AT="C")
    assert r["code"] == 1
    arms = [c for c in r["calls"] if c.startswith("auto_run")]
    assert len(arms) == 1 and "-W 50" in arms[0] and "--variant C" in arms[0]
    assert "arm B: already judged its whole sample, skipped" in r["out"]
    assert "Stopped at arm C, 500 left" in r["notes"][0]


def test_arm_d_needs_the_interests_file(fake):
    r = _run(fake, FAKE_INTERESTS="")
    assert r["code"] == 1 and "triage_interests_file is not set" in r["notes"][0]
    assert not any("--variant D" in c and c.startswith("auto_run") for c in r["calls"])


def test_check_runs_nothing(fake):
    r = _run(fake, "--check")
    assert r["code"] == 0 and not any(c.startswith("auto_run ") and "--check" not in c for c in r["calls"])
    assert "--dry-run" in r["out"] and "arm B:      the sample is not drawn yet" not in r["out"]
    assert not r["notes"]
