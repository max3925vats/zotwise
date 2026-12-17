"""Control jobs with fake commands: every refusal, the caps, the Batch API rules, detached jobs and their stop.

No real zotwise command runs: the launch prefixes point at a fake that prints its argv and environment, sleeps
and exits as told."""

import io
import json
import os
import signal
import subprocess
import threading
import sys
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

import pytest

from zotwise.config import Config
from zotwise.control import jobs as jobs_mod, records
from zotwise.control.jobs import Launch, job_log, jobs, start, stop

# The conftest guard refuses every subprocess; these tests start fake commands on purpose, and only those.
REAL_POPEN = subprocess.Popen
FAKE = textwrap.dedent("""
    import json, os, signal, sys, time
    if os.environ.get("FAKE_PIDFILE"):
        with open(os.environ["FAKE_PIDFILE"], "w") as f:
            f.write(str(os.getpid()))
    if os.environ.get("FAKE_SLOW_STOP"):
        # A command that takes a while to end once stopped, as the weekly run does (it stops its step and writes
        # its note): SIGTERM starts its cleanup, which outlasts the stop's own wait.
        def ending(signum, frame):
            time.sleep(float(os.environ["FAKE_SLOW_STOP"]))
            sys.exit(128 + signum)
        signal.signal(signal.SIGTERM, ending)
    print(json.dumps({"argv": sys.argv[1:], "only": os.environ.get("ZOTWISE_SUBSCRIPTION_ONLY")}), flush=True)
    time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
    sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
""")

pytestmark = pytest.mark.timeout(120)


@pytest.fixture(autouse=True)
def _fakes_may_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)


@pytest.fixture(autouse=True)
def _no_job_outlives_its_test(tmp_path: Path) -> Iterator[None]:
    """A detached job runs in its own session, so nothing ends it with the test: a test that fails before its own
    stop would leave its fake running. Every job record under this test's folder whose process still runs (its
    recorded start time matches, so never another process that reused the id) has its group killed."""
    yield
    for record in tmp_path.rglob("control/jobs/*.json"):
        job = records.load_job(record.parents[2], record.stem)
        if job is not None and job.running:
            try:
                os.killpg(int(job.record["pgid"]), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, KeyError, ValueError):
                pass


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    data.mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data)


@pytest.fixture
def launch(tmp_path: Path) -> Launch:
    fake = tmp_path / "fake.py"
    fake.write_text(FAKE)
    src = str(Path(__file__).resolve().parents[1] / "src")
    return Launch(zotwise=(sys.executable, str(fake)), script=(sys.executable, str(fake)),
                  extra_env=(("PYTHONPATH", src),))


def _with(launch: Launch, **env: str) -> Launch:
    return Launch(zotwise=launch.zotwise, script=launch.script, extra_env=(*launch.extra_env, *env.items()))


def _wait_until(test, timeout: float = 15.0) -> None:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if test():
            return
        time.sleep(0.1)
    raise AssertionError("condition not reached in time")


@pytest.fixture
def live_pid() -> Iterator[int]:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield proc.pid
    proc.kill()
    proc.wait()


# ---- refusals -----------------------------------------------------------------------------------------------------

def test_unknown_action_and_caller_are_refused(cfg: Config, launch: Launch) -> None:
    assert start(cfg, "ingest.clear-hold", {}, "app", launch=launch).outcome == "refused"
    assert "unknown caller" in start(cfg, "doctor", {}, "robot", launch=launch).message


def test_chat_starts_only_chat_actions(cfg: Config, launch: Launch) -> None:
    out = start(cfg, "ingest", {"limit": 2}, "chat", launch=launch)
    assert out.outcome == "refused" and "app or the terminal" in out.message
    assert start(cfg, "ingest.dry_run", {"limit": 2}, "chat", launch=launch).outcome == "ran"


def test_parameter_and_cap_refusals(cfg: Config, launch: Launch) -> None:
    assert "limit is required" in start(cfg, "ingest", {}, "app", launch=launch).message
    over = start(cfg, "ingest", {"limit": 41}, "app", launch=launch)
    assert over.outcome == "refused" and "max_papers in the [control] table" in over.message
    assert "not a valid key" in start(cfg, "ingest.clear_hold", {"keys": "nope"}, "app", launch=launch).message


def test_batch_api_refused_without_permission(cfg: Config, launch: Launch) -> None:
    out = start(cfg, "ingest", {"limit": 2, "route": "batch_api"}, "app", launch=launch)
    assert out.outcome == "refused" and "Batch API" in out.message
    out = start(cfg, "backlog.triage", {"limit": 5, "fallback": "batch_api"}, "app", launch=launch)
    assert out.outcome == "refused" and "Batch API" in out.message and "allowed" in out.message
    out = start(cfg, "experiment.api", {"name": "x", "items": "ABCD1234", "usd_total": 1}, "app", launch=launch)
    assert out.outcome == "refused" and "paid API" in out.message
    out = start(cfg, "ingest.dry_run", {"limit": 2}, "chat", allow_batch=True, launch=launch)
    assert out.outcome == "refused" and "never starts Batch API" in out.message


def test_lock_held_names_its_holder(cfg: Config, launch: Launch, live_pid: int) -> None:
    (cfg.data_dir / "library.lock").write_text(f"pid {live_pid} ingest 20261208T150200Z\n")
    out = start(cfg, "ingest", {"limit": 2}, "app", launch=launch)
    assert out.outcome == "refused" and "library lock is held by ingest 20261208T150200Z" in out.message
    # An action that takes no lock is not held up.
    assert start(cfg, "ingest.status", {}, "app", launch=launch).outcome == "ran"


def test_usage_caps_reached_refuse_model_work(cfg: Config, launch: Launch) -> None:
    resets = time.time() + 3600 * 24
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.1, "resetsAt": resets}, "seven_day": {"utilization": 0.7, "resetsAt": resets}}}}
    (cfg.data_dir / "logs").mkdir()
    (cfg.data_dir / "logs" / "session.log").write_text(json.dumps(event) + "\n")
    out = start(cfg, "ingest", {"limit": 2}, "app", launch=launch)
    assert out.outcome == "refused" and "weekly cap reached" in out.message
    # The start's own cap option passes it, as on the command line.
    assert start(cfg, "ingest", {"limit": 2, "weekly_max": 80}, "app", execute=False,
                 launch=launch).outcome == "planned"
    # No model work, no usage check.
    assert start(cfg, "db.status", {}, "app", launch=launch).outcome == "ran"


def test_weekly_run_now_checks_the_usage_caps_at_its_start(cfg: Config, launch: Launch) -> None:
    resets = time.time() + 3600 * 24
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.1, "resetsAt": resets}, "seven_day": {"utilization": 0.7, "resetsAt": resets}}}}
    (cfg.data_dir / "logs").mkdir()
    (cfg.data_dir / "logs" / "session.log").write_text(json.dumps(event) + "\n")
    out = start(cfg, "weekly_run.now", {}, "app", launch=launch)
    assert out.outcome == "refused" and "weekly cap reached" in out.message
    # The weekly run takes no cap option: the refusal names the cap and where it is set, never a flag past it.
    assert "(ingest cap" in out.message and "--weekly-max" not in out.message


def test_a_discovery_run_at_the_triage_cap_is_not_refused_before_it_collects(cfg: Config, launch: Launch) -> None:
    resets = time.time() + 3600 * 24
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.1, "resetsAt": resets}, "seven_day": {"utilization": 0.7, "resetsAt": resets}}}}
    (cfg.data_dir / "logs").mkdir()
    (cfg.data_dir / "logs" / "session.log").write_text(json.dumps(event) + "\n")
    # Collecting and scoring use no model; the run's triage stops at the cap itself and names it.
    for name in ("discovery_run.now", "discovery.run"):
        assert start(cfg, name, {}, "app", execute=False, launch=launch).outcome == "planned", name
    # Triage on its own is still refused at the cap.
    out = start(cfg, "discovery.triage", {"limit": 5}, "app", launch=launch)
    assert out.outcome == "refused" and "weekly cap reached" in out.message


@pytest.mark.parametrize("caller", ["app", "cli", "chat"])
def test_the_parked_benchmark_cannot_be_started_by_anyone(cfg: Config, launch: Launch, caller: str) -> None:
    for name, params in (("ask.bench.index", {}), ("ask.bench.run", {"name": "x", "usd_total": 1})):
        out = start(cfg, name, params, caller, allow_batch=caller != "chat", execute=False, launch=launch)
        assert out.outcome == "refused" and "parked" in out.message, (name, out.message)
    # Its dry runs still work.
    assert start(cfg, "ask.bench.index.dry_run", {}, "app", execute=False, launch=launch).outcome == "planned"


# ---- routes and the subscription-only environment ----------------------------------------------------------------

def test_model_start_without_batch_is_forced_to_the_subscription(cfg: Config, launch: Launch) -> None:
    out = start(cfg, "ingest", {"limit": 2}, "app", launch=_with(launch, FAKE_SLEEP="0"))
    assert out.outcome == "started"
    assert out.argv[-2:] == ["--route", "subscription"]
    job = records.load_job(cfg.data_dir, out.job_id or "")
    assert job is not None
    _wait_until(lambda: not job.running)
    printed = json.loads(job_log(cfg, job.id).splitlines()[0])  # type: ignore[union-attr]
    assert printed["only"] == "1" and printed["argv"][-2:] == ["--route", "subscription"]


def test_batch_with_permission_keeps_its_route(cfg: Config, launch: Launch) -> None:
    out = start(cfg, "summaries", {"limit": 3, "route": "batch_api", "usd_total": 2}, "app", allow_batch=True,
                launch=launch)
    assert out.outcome == "started" and "--route" in out.argv
    assert out.argv[out.argv.index("--route") + 1] == "batch_api" and out.argv[-1] != "subscription"
    job = records.load_job(cfg.data_dir, out.job_id or "")
    assert job is not None
    _wait_until(lambda: not job.running)
    assert json.loads(job_log(cfg, job.id).splitlines()[0])["only"] is None  # type: ignore[union-attr]


def test_scripts_get_the_route_after_their_zotwise_words(cfg: Config, launch: Launch) -> None:
    out = start(cfg, "auto_run.ingest", {"total": 10}, "app", execute=False, launch=launch)
    assert out.outcome == "planned"
    assert out.argv[-4:] == ["--", "ingest", "--route", "subscription"]
    assert out.argv[2].endswith("scripts/auto_run.sh") and "--total" in out.argv


def test_subscription_only_overrides_config_and_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from zotwise.config import load_config
    from zotwise.discovery.triage.apikey import KeyFailure, keychain_key
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "{tmp_path}"\ndata_dir = "{tmp_path}"\nextract_route = "batch_api"\n'
                    'summary_fallback = "batch_api"\ntriage_mode = "batch_api"\n')
    assert load_config(path).extract_route == "batch_api"
    monkeypatch.setenv("ZOTWISE_SUBSCRIPTION_ONLY", "1")
    cfg = load_config(path)
    assert (cfg.extract_route, cfg.summary_fallback, cfg.triage_mode, cfg.triage_fallback) == (
        "subscription", "none", "subscription", "none")

    def runner(*a: object, **k: object) -> object:
        raise AssertionError("the Keychain is never read")
    with pytest.raises(KeyFailure, match="started without Batch API permission"):
        keychain_key(runner)


# ---- short and long jobs ------------------------------------------------------------------------------------------

def test_short_action_returns_its_output(cfg: Config, launch: Launch) -> None:
    out = start(cfg, "doctor.no_zotero", {}, "cli", launch=_with(launch, FAKE_EXIT="1"))
    assert out.outcome == "ran" and out.code == 1
    assert json.loads(out.stdout)["argv"] == ["doctor", "--no-zotero"]


def test_planned_start_runs_nothing(cfg: Config, launch: Launch) -> None:
    out = start(cfg, "ingest", {"limit": 2}, "cli", execute=False, launch=launch)
    assert out.outcome == "planned" and "would run" in out.message
    assert not records.job_dir(cfg.data_dir).exists()


def test_detached_job_survives_its_caller_and_stops_by_group(cfg: Config, launch: Launch, tmp_path: Path) -> None:
    caller = textwrap.dedent(f"""
        import json, sys
        from pathlib import Path
        from zotwise.config import Config
        from zotwise.control.jobs import Launch, start
        cfg = Config(vault_root=Path({str(tmp_path / 'vault')!r}), data_dir=Path({str(cfg.data_dir)!r}))
        launch = Launch(zotwise={launch.zotwise!r}, extra_env=(*{launch.extra_env!r}, ("FAKE_SLEEP", "60")))
        print(start(cfg, "db.build", {{}}, "app", launch=launch).job_id)
    """)
    env = {**os.environ, "PYTHONPATH": dict(launch.extra_env)["PYTHONPATH"]}
    done = subprocess.run([sys.executable, "-c", caller], capture_output=True, text=True, env=env, check=True)
    job_id = done.stdout.strip()
    # The caller has exited; the job is still running in its own process group.
    job = records.load_job(cfg.data_dir, job_id)
    assert job is not None and job.running and job.record["caller"] == "app"
    assert os.getpgid(job.record["pid"]) == job.record["pgid"] != os.getpgid(0)
    # Stopped once the command itself runs, so the group signal is what ends it.
    _wait_until(lambda: bool(job_log(cfg, job_id)))
    out = stop(cfg, job_id)
    assert out.outcome == "stopped" and "code 143" in out.message
    assert job.state == "finished" and job.exit_code == 143
    assert stop(cfg, job_id).outcome == "refused"


def test_job_record_after_the_process_ends(cfg: Config, launch: Launch) -> None:
    out = start(cfg, "db.build", {}, "app", launch=_with(launch, FAKE_EXIT="3"))
    job = records.load_job(cfg.data_dir, out.job_id or "")
    assert job is not None
    _wait_until(lambda: job.exit_code is not None)
    listed = jobs(cfg)[0]
    assert listed["id"] == out.job_id and listed["state"] == "finished" and listed["exit_code"] == 3
    assert listed["argv"][-2:] == ["db", "build"] and listed["ended"]


def test_stop_touches_only_running_control_jobs(cfg: Config, launch: Launch) -> None:
    assert "no control job" in stop(cfg, "20261208T1502Z-ingest").message
    assert stop(cfg, "../../etc/passwd").outcome == "refused"
    out = start(cfg, "db.build", {}, "app", launch=_with(launch, FAKE_SLEEP="30"))
    assert "chat does not stop" in stop(cfg, out.job_id or "", caller="chat").message
    # A stop right after the start, before the command may have started, still ends the job and records it.
    stopped = stop(cfg, out.job_id or "")
    assert stopped.outcome == "stopped" and stopped.code == 143


def test_job_ids_never_collide(cfg: Config, launch: Launch) -> None:
    when = datetime(2026, 12, 8, 15, 2, tzinfo=timezone.utc)
    first = start(cfg, "db.build", {}, "app", launch=launch, now=when)
    second = start(cfg, "db.build", {}, "app", launch=launch, now=when)
    assert first.job_id == "20261208T1502Z-db.build" and second.job_id == "20261208T1502Z-db.build-2"


# ---- the action log -----------------------------------------------------------------------------------------------

def test_every_start_refusal_and_stop_is_logged_and_old_lines_pruned(cfg: Config, launch: Launch) -> None:
    path = records.actions_log(cfg.data_dir)
    path.parent.mkdir(parents=True)
    old = (datetime.now(timezone.utc) - timedelta(days=91)).isoformat(timespec="seconds")
    path.write_text(json.dumps({"time": old, "action": "old"}) + "\nnot json\n")
    start(cfg, "ingest", {"limit": 99}, "app", launch=launch)
    start(cfg, "db.status", {}, "chat", launch=launch)
    stop(cfg, "20261208T1502Z-ingest")
    lines = path.read_text().splitlines()
    assert lines[0] == "not json"
    entries = [json.loads(line) for line in lines[1:]]
    assert [(e["caller"], e["action"], e["outcome"]) for e in entries] == [
        ("app", "ingest", "refused"), ("chat", "db.status", "ran"), ("app", "stop", "refused")]
    assert entries[0]["params"] == {"limit": 99}


def test_a_check_without_yes_writes_nothing_to_the_action_log(cfg: Config, launch: Launch) -> None:
    # A start without --yes is a check: a planned start and a refused one both leave actions.jsonl untouched,
    # and an old line is not pruned either.
    log = cfg.data_dir / "logs" / "control" / "actions.jsonl"
    log.parent.mkdir(parents=True)
    old = json.dumps({"time": "2020-01-01T00:00:00+00:00", "caller": "cli", "action": "x"}) + "\n"
    log.write_text(old)
    assert start(cfg, "ingest", {"limit": 2}, "cli", execute=False, launch=launch).outcome == "planned"
    assert start(cfg, "no.such.action", {}, "cli", execute=False, launch=launch).outcome == "refused"
    assert log.read_text() == old


def test_a_chat_dry_run_records_nothing_and_runs_to_its_end(cfg: Config, launch: Launch) -> None:
    # The chat's dry run is read-only: no action line, no job record, even for a long action.
    out = start(cfg, "weekly_run.dry_run", {}, "chat", launch=launch, record=False)
    assert out.outcome == "ran" and out.code == 0 and out.job_id is None
    assert not records.job_dir(cfg.data_dir).exists()
    assert not (cfg.data_dir / "logs" / "control").exists()


def test_a_check_twin_with_no_route_chosen_checks_the_subscription_route(cfg: Config, launch: Launch) -> None:
    # The backlog script refuses without a route, and the app leaves the route empty for the subscription.
    out = start(cfg, "auto_run.backlog_triage.dry_run", {"total": 10, "route": ""}, "app", execute=False,
                launch=launch)
    assert out.outcome == "planned" and "--check" in out.argv
    assert out.argv[-2:] == ["--route", "subscription"]
    # As the app sends it: the whole run's total and the per-batch cap prefilled from api_usd_cap_per_run, which
    # the script takes together (test_auto_backlog runs the script on both).
    chosen = start(cfg, "auto_run.backlog_triage.dry_run",
                   {"total": 10, "route": "batch_api", "usd_total": 3, "usd_cap": 20}, "app", execute=False,
                   launch=launch)
    assert chosen.outcome == "planned" and chosen.argv is not None and chosen.argv.count("--route") == 1
    assert chosen.argv[chosen.argv.index("--route") + 1] == "batch_api"
    assert chosen.argv[chosen.argv.index("--usd-total") + 1] == "3"
    assert chosen.argv[chosen.argv.index("--usd-cap") + 1] in ("20", "20.0")


def test_a_short_run_that_times_out_is_timed_out_not_refused(cfg: Config, launch: Launch) -> None:
    slow = Launch(zotwise=launch.zotwise, script=launch.script, short_timeout=0.5,
                  extra_env=(*launch.extra_env, ("FAKE_SLEEP", "30")))
    out = start(cfg, "db.status", {}, "app", launch=slow)
    assert out.outcome == "timed_out" and "ran partly" in out.message and "0.5 s" in out.message


def test_a_batch_start_with_no_route_chosen_runs_its_main_route_on_the_subscription(cfg: Config,
                                                                                    launch: Launch) -> None:
    # The app's route menu calls its empty option "your subscription"; with the fallback at the Batch API the start
    # is allowed the Batch API, and backlog triage refuses to run with no route at all.
    out = start(cfg, "backlog.triage", {"limit": 10, "fallback": "batch_api", "usd_cap": 5}, "app",
                allow_batch=True, execute=False, launch=launch)
    assert out.outcome == "planned"
    assert out.argv.count("--route") == 1 and out.argv[out.argv.index("--route") + 1] == "subscription"
    assert out.argv[out.argv.index("--fallback") + 1] == "batch_api"
    # A route the caller chose is kept as it is.
    chosen = start(cfg, "backlog.triage", {"limit": 10, "route": "batch_api", "usd_cap": 5}, "app",
                   allow_batch=True, execute=False, launch=launch)
    assert chosen.argv.count("--route") == 1 and chosen.argv[chosen.argv.index("--route") + 1] == "batch_api"


PARENT = textwrap.dedent("""
    import os, subprocess, sys, time
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(os.environ["FAKE_CHILD_PID"], "w") as f:
        f.write(str(child.pid))
    print("started the slow part", flush=True)
    time.sleep(60)
""")


def test_a_timed_out_run_takes_its_children_with_it_and_keeps_what_it_printed(cfg: Config, launch: Launch,
                                                                              tmp_path: Path) -> None:
    # `uv run` and the scripts start zotwise as a child of their own; a timeout must not leave that one running.
    parent = tmp_path / "parent.py"
    parent.write_text(PARENT)
    pid_file = tmp_path / "child.pid"
    slow = Launch(zotwise=(sys.executable, str(parent)), script=launch.script, short_timeout=2,
                  extra_env=(*launch.extra_env, ("FAKE_CHILD_PID", str(pid_file))))
    out = start(cfg, "db.status", {}, "app", launch=slow)
    assert out.outcome == "timed_out"
    assert "started the slow part" in out.stdout
    child = int(pid_file.read_text())

    def gone() -> bool:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return True
        return False
    try:
        _wait_until(gone, timeout=5)
    finally:
        if not gone():
            os.kill(child, 9)


ESCAPER = textwrap.dedent("""
    import os, subprocess, sys, time
    # A child in a session of its own, outside the group a timeout ends, that keeps the output pipes open.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(40)"], start_new_session=True)
    with open(os.environ["FAKE_CHILD_PID"], "w") as f:
        f.write(str(child.pid))
    print("started the slow part", flush=True)
    time.sleep(40)
""")


def test_a_timed_out_run_is_not_held_up_by_a_child_that_escaped_its_group(cfg: Config, launch: Launch,
                                                                          tmp_path: Path) -> None:
    # The chat's dry run waits for the answer: once the group is ended, what is left of the output is read for a
    # few seconds at most, never for as long as an escaped child keeps the pipes open.
    parent = tmp_path / "escaper.py"
    parent.write_text(ESCAPER)
    pid_file = tmp_path / "child.pid"
    slow = Launch(zotwise=(sys.executable, str(parent)), script=launch.script, short_timeout=2,
                  extra_env=(*launch.extra_env, ("FAKE_CHILD_PID", str(pid_file))))
    began = time.monotonic()
    try:
        out = start(cfg, "db.status", {}, "app", launch=slow)
        took = time.monotonic() - began
    finally:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), 9)
            except ProcessLookupError:
                pass
    assert out.outcome == "timed_out" and "started the slow part" in out.stdout
    assert took < 2 + jobs_mod.DRAIN_TIMEOUT + 5, took


def test_the_review_dry_run_of_the_weekly_run_runs_in_the_foreground_and_starts_no_job(cfg: Config,
                                                                                        launch: Launch) -> None:
    # The review before "The weekly run, now" shows its dry-run twin's text; a long read action would otherwise
    # start as a detached job the review never shows.
    out = start(cfg, "weekly_run.dry_run", {}, "app", launch=launch, foreground=True)
    assert out.outcome == "ran" and out.code == 0 and out.job_id is None, out
    assert "--dry-run" in json.loads(out.stdout)["argv"]
    assert not records.job_dir(cfg.data_dir).exists() or not any(records.job_dir(cfg.data_dir).iterdir())
    # Only a read action runs this way: a write action in the foreground is refused, never run.
    refused = start(cfg, "weekly_run.now", {}, "app", launch=launch, foreground=True)
    assert refused.outcome == "refused" and "foreground" in refused.message


def test_control_start_takes_foreground(cfg: Config, launch: Launch, monkeypatch: pytest.MonkeyPatch) -> None:
    from zotwise.control import command as control_command
    seen = {}

    def fake_start(*args, **kwargs):  # type: ignore[no-untyped-def]
        seen.update(kwargs)
        return jobs_mod_outcome()
    monkeypatch.setattr(control_command.jobs_mod, "start", fake_start)
    monkeypatch.setattr(control_command, "load_config", lambda: cfg)
    out = io.StringIO()
    control_command.control_main(["start", "weekly_run.dry_run", "--yes", "--foreground", "--json"], out)
    assert seen.get("foreground") is True


def jobs_mod_outcome():  # type: ignore[no-untyped-def]
    from zotwise.control.jobs import Outcome
    return Outcome("ran", "ran", "weekly_run.dry_run", code=0)



# ---- a job that takes a while to end, Ctrl-C, the foreground check ------------------------------------------------

@pytest.mark.parametrize("action,weekly", [("db.build", False), ("weekly_run.now", True)])
def test_a_job_still_ending_is_said_so_in_its_own_words_and_says_how_to_force_it(
        cfg: Config, launch: Launch, action: str, weekly: bool) -> None:
    out = start(cfg, action, {}, "app", launch=_with(launch, FAKE_SLEEP="60", FAKE_SLOW_STOP="30"))
    assert out.outcome == "started", out
    job_id = out.job_id or ""
    _wait_until(lambda: bool(job_log(cfg, job_id)))
    first = stop(cfg, job_id, wait=0.5)
    assert first.outcome == "stopped" and "still ending" in first.message
    # Only a weekly run stops its step and writes its note first; any job still ending can be ended at once.
    assert ("writes its note" in first.message) is weekly
    job = records.load_job(cfg.data_dir, job_id)
    assert job is not None and f"kill -9 -{job.record['pgid']}" in first.message
    # A second stop sends the same signal again: it says so, and how to end it at once, rather than claiming more.
    second = stop(cfg, job_id, wait=0.5)
    assert second.outcome == "stopped" and "still ending" in second.message and "kill -9" in second.message


def test_a_write_action_is_refused_in_the_foreground_when_only_checked_too(cfg: Config, launch: Launch) -> None:
    # The check without --yes answers as the real start would: refused, not "would run".
    checked = start(cfg, "ingest", {"limit": 2}, "cli", execute=False, launch=launch, foreground=True)
    assert checked.outcome == "refused" and "foreground" in checked.message
    assert not records.actions_log(cfg.data_dir).exists()           # a check writes nothing
    # A read action is only checked as before.
    read = start(cfg, "weekly_run.dry_run", {}, "cli", execute=False, launch=launch, foreground=True)
    assert read.outcome == "planned"


def test_ctrl_c_during_a_short_run_ends_its_group_and_records_the_stop(cfg: Config, launch: Launch,
                                                                     tmp_path: Path) -> None:
    pidfile = tmp_path / "fake.pid"
    slow = _with(launch, FAKE_SLEEP="30", FAKE_PIDFILE=str(pidfile))
    # Ctrl-C in the terminal: SIGINT to this process while it waits for the command.
    timer = threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGINT))
    started = None
    try:
        timer.start()
        with pytest.raises(KeyboardInterrupt):
            start(cfg, "db.status", {}, "cli", launch=slow)
        started = int(pidfile.read_text())
        # The command ran in its own group; it is ended with the start, not left running unseen.
        _wait_until(lambda: not _alive(started), timeout=10)
        lines = [json.loads(x) for x in records.actions_log(cfg.data_dir).read_text().splitlines()]
        assert lines[-1]["action"] == "db.status" and lines[-1]["outcome"] == "stopped"
        assert "Ctrl-C" in lines[-1]["message"]
    finally:
        timer.cancel()
        if started is not None and _alive(started):
            os.killpg(started, signal.SIGKILL)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers; reaped by its parent (the start) it is gone.
    done = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return bool(done.stdout.strip()) and not done.stdout.strip().startswith("Z")


# ---- the wrapper's own exit codes ---------------------------------------------------------------------------------

def test_the_wrapper_exits_2_on_a_wrong_command_line(capsys: pytest.CaptureFixture) -> None:
    from zotwise.control import wrapper
    assert wrapper.main([]) == 2
    assert wrapper.main(["exit.txt", "ingest"]) == 2            # no `--` before the command
    assert "usage: python -m zotwise.control.wrapper" in capsys.readouterr().err


def test_a_command_that_cannot_start_records_127_as_a_shell_does(tmp_path: Path,
                                                                 capsys: pytest.CaptureFixture) -> None:
    from zotwise.control import wrapper
    exit_file = tmp_path / "job.exit"
    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        assert wrapper.main([str(exit_file), "--", str(tmp_path / "no-such-command")]) == 0
    finally:
        # The wrapper ignores the stop signals for its own life; this test runs it in-process.
        for s, h in previous.items():
            signal.signal(s, h)
    assert exit_file.read_text() == "127\n"
    assert "could not start" in capsys.readouterr().err
