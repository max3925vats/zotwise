"""The checks `zotwise doctor` runs, each returning one line: ok, warn, fail or skipped.

Every check only reads, except the writable-folder checks, which create one temporary file and remove it at
once. Nothing here reaches the network beyond Zotero's local API on localhost, and nothing starts a model
session: `claude --version` and `claude auth status --json` are the only calls to claude. Outside processes and the local API go through Probes,
so tests replace them with fakes.
"""

import hashlib
import json
import importlib
import os
import plistlib
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from ..config import CONFIG_PATH, REPO_ROOT, Config, ConfigError, account_tag, load_config
from ..discovery.triage.prices import MIN_CLAUDE_CODE
from ..discovery_schedule import too_close
from ..experiment.plan import skill_hash
from ..launch_agents import (AGENTS as LAUNCH_AGENTS, NIGHTLY, STOP_GRACE_SECONDS, agent_path, configured_when,
                             installed_daily, installed_when, nightly_state)
from ..legacy_names import OLD_AGENT_LABELS, keychain_services, resave_line
from ..lock import EMPTY_STALE_SECONDS, LEGACY_LOCK, LOCK_FILES, boot_time, process_start, reused
from ..logs.inventory import any_unslimmed, size_text, total_size
from ..waiting import WEEKLY_FIX, stopped_by_signal, weekly_block, weekly_log_tail
from .pins import PINNED_HASHES

OK, WARN, FAIL = "ok", "warn", "fail"
# A check not run (Zotero's under --no-zotero): never shown as ok, so an ok line always means it was checked.
SKIPPED = "skipped"

# The template's placeholders: "/path/to/..." or "<...>" in a value of a line that is not commented out.
PLACEHOLDER = re.compile(r'=\s*\[?\s*"(/path/to/[^"]*|<[^">]*>[^"]*)"')
_VERSION = re.compile(r"\s*v?(\d+)\.(\d+)\.(\d+)")      # what `claude --version` starts with
_PID = re.compile(r"^pid (\d+) ")
ANTHROPIC_SERVICE = "zotwise-anthropic-api"
IMAP_SERVICE = "zotwise-scholar-imap"
# The commands that store each Keychain item; -w with no value makes `security` ask for it, so the secret never
# lands in the shell's history. The alerts address is the person's to type.
ANTHROPIC_STORE = f"security add-generic-password -U -s {ANTHROPIC_SERVICE} -a zotwise -w"
IMAP_STORE = f"security add-generic-password -U -s {IMAP_SERVICE} -a <alerts address> -w"
REQUIRED_MODULES = (("rapidfuzz", "RapidFuzz"), ("pypdf", "pypdf"), ("fontTools", "fontTools"))


@dataclass(frozen=True)
class Check:
    """One result line."""

    status: str
    name: str
    detail: str
    fix: str = ""       # the command that fixes a warn or fail, for the app's fix panel; "" when none is one line

    def line(self) -> str:
        return f"{self.status:<4}  {self.name}: {self.detail}"


def _run(cmd: Sequence[str]) -> Tuple[int, str]:
    try:
        done = subprocess.run(list(cmd), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, type(exc).__name__
    return done.returncode, (done.stdout or done.stderr).strip()


def _http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return 200 <= response.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


@dataclass(frozen=True)
class Probes:
    """What the checks ask the outside world: commands, Zotero's local API, paths."""

    run: Callable[[Sequence[str]], Tuple[int, str]] = _run
    http_ok: Callable[[str], bool] = _http_ok
    which: Callable[[str], Optional[str]] = shutil.which
    alive: Callable[[int], bool] = field(default=lambda pid: _alive(pid))
    # When the process with an id started, or None: an id alive now may have been handed to a later process.
    started: Callable[[int], Optional[float]] = field(default=lambda pid: process_start(pid))
    # Whether the running Zotero takes local writes at a local API root: "yes", "no" (an older Zotero) or "down"
    # (not answering).
    local_writes: Callable[[str], str] = field(default=lambda root: _local_writes(root))
    home: Path = field(default_factory=Path.home)
    is_macos: bool = sys.platform == "darwin"


def _local_writes(root: str) -> str:
    from ..zotero.localwrite import ZoteroNotAnswering, server_id
    try:
        return "yes" if server_id(root=root) else "no"
    except ZoteroNotAnswering:
        return "down"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def python_and_package() -> List[Check]:
    version = platform.python_version()
    ok = sys.version_info[:2] == (3, 11)
    out = [Check(OK if ok else FAIL, "python", version + ("" if ok else " (zotwise needs 3.11)"))]
    try:
        importlib.import_module("zotwise.cli")
        out.append(Check(OK, "package", "zotwise imports"))
    except ImportError as exc:
        out.append(Check(FAIL, "package", f"zotwise does not import: {exc}"))
    return out


def modules() -> List[Check]:
    out = []
    for module, label in REQUIRED_MODULES:
        try:
            importlib.import_module(module)
            out.append(Check(OK, label, "imports"))
        except ImportError:
            out.append(Check(FAIL, label, "missing (run uv sync)"))
    return out


def config(path: Path = CONFIG_PATH) -> Tuple[List[Check], Optional[Config]]:
    """Present, parses, every required key set, no placeholder left uncommented."""
    if not path.is_file():
        return [Check(FAIL, "config", f"{path} not found (copy config.example.toml to it and fill it in)",
                      "zotwise config init")], None
    left = [n for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
            if not line.lstrip().startswith("#") and PLACEHOLDER.search(line)]
    if left:
        lines = ", ".join(str(n) for n in left)
        return [Check(FAIL, "config", f"placeholders left on line{'s' if len(left) > 1 else ''} {lines}")], None
    try:
        cfg = load_config(path)
    except ConfigError as exc:
        return [Check(FAIL, "config", str(exc))], None
    return [Check(OK, "config", f"{path.name} parses, required keys set")], cfg


def writable(name: str, folder: Path) -> Check:
    """The folder exists and takes a new file (created and removed at once)."""
    if not folder.is_dir():
        return Check(FAIL, name, f"{folder} does not exist")
    try:
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".zotwise-doctor-"):
            pass
    except OSError as exc:
        return Check(FAIL, name, f"{folder} is not writable ({type(exc).__name__})")
    return Check(OK, name, f"{folder} exists and is writable")


def _configured_models(cfg: Config) -> List[str]:
    """Every model a setting names, the fallback lists included. Read off the field names, so a step added later
    counts too; the few that are not Claude models (embedding_model) have no minimum version and fall out."""
    found: List[str] = []
    for f in fields(cfg):
        value = getattr(cfg, f.name)
        if f.name.endswith("_refusal_models"):
            found += [model for model, _effort in value]
        elif (f.name == "model" or f.name.endswith("_model")) and isinstance(value, str):
            found.append(value)
    return list(dict.fromkeys(found))


def _too_old(cfg: Config, version: str) -> List[str]:
    """`MODEL needs X.Y.Z` for each configured model the installed Claude Code is too old for; none when the
    version cannot be read."""
    read = _VERSION.match(version)
    if read is None:
        return []
    have = tuple(int(n) for n in read.groups())
    return [f"{m} needs {'.'.join(map(str, MIN_CLAUDE_CODE[m]))}" for m in _configured_models(cfg)
            if m in MIN_CLAUDE_CODE and have < MIN_CLAUDE_CODE[m]]


def claude_cli(p: Probes, cfg: Optional[Config] = None) -> Check:
    """The command is there and answers, and is new enough for the models `cfg` names (None: not checked)."""
    if p.which("claude") is None:
        return Check(FAIL, "claude", "the claude command is not on the PATH (install Claude Code)")
    code, text = p.run(["claude", "--version"])
    if code != 0:
        return Check(FAIL, "claude", f"claude --version failed: {text[:120]}")
    installed = text.splitlines()[0] if text else ""
    old = _too_old(cfg, installed) if cfg is not None else []
    if old:
        return Check(WARN, "claude", f"{', '.join(old)} or later; installed: {installed} (claude update)",
                     "claude update")
    return Check(OK, "claude", installed or "answers")


def claude_login(p: Probes) -> Check:
    """Signed in to the account the subscription sessions run on. Only the two flags are read: the status JSON
    also names the account, which is never printed."""
    if p.which("claude") is None:
        return Check(FAIL, "claude login", "no claude command to ask", "")
    code, text = p.run(["claude", "auth", "status", "--json"])
    try:
        found = json.loads(text) if code == 0 else {}
    except ValueError:
        found = {}
    if isinstance(found, dict) and found.get("loggedIn") is True:
        # Worded like the `zotero writes` line: doctor reads the sign-in, it never starts a session.
        return Check(OK, "claude login", f"signed in (not tried); {found.get('authMethod') or 'unknown method'}")
    return Check(FAIL, "claude login", "not signed in: model sessions cannot start", "claude auth login")


def _pinned(folder: Path) -> Check:
    """A pinned or exported skill folder against the hash its PINNED file implies."""
    name = f"skill {folder.name}"
    try:
        words = (folder / "PINNED").read_text(encoding="utf-8").split()
    except OSError:
        return Check(FAIL, name, "no PINNED file")
    if words[:3] == ["public", "variant", "of"] and "sha256" in words:
        # An exported public variant: its SKILL.md was rewritten, so the hash is of that file alone.
        want = words[words.index("sha256") + 1]
        got = hashlib.sha256((folder / "SKILL.md").read_bytes()).hexdigest()
        return Check(OK, name, f"public variant of {words[3]}") if got == want else \
            Check(FAIL, name, f"SKILL.md differs from its public variant of {words[3]}")
    tag = words[0] if words else ""
    known = PINNED_HASHES.get(tag)
    if known is None:
        return Check(WARN, name, f"{tag or 'an empty PINNED'} is not a version this zotwise knows")
    if skill_hash(folder) != known:
        return Check(FAIL, name, f"the folder differs from {tag} (edited after pinning?)")
    return Check(OK, name, tag + (" (experimental)" if "experimental" in words else ""))


def skills(cfg: Optional[Config], root: Path = REPO_ROOT) -> List[Check]:
    out = [_pinned(d) for d in sorted((root / "skill").iterdir()) if d.is_dir()] if (root / "skill").is_dir() \
        else [Check(FAIL, "skills", f"{root / 'skill'} not found")]
    if cfg is None or cfg.extract_input == "pdf":
        return out
    for key, folder in (("extract_md_skill_dir", cfg.extract_md_skill_dir),
                        ("extract_mixed_skill_dir", cfg.extract_mixed_skill_dir)):
        if folder is None or not (Path(folder) / "SKILL.md").is_file():
            out.append(Check(FAIL, key, f"extract_input is {cfg.extract_input} but {key} holds no SKILL.md"))
            continue
        digest = skill_hash(Path(folder))
        known = [t for t, h in PINNED_HASHES.items() if h == digest]
        out.append(Check(OK, key, known[0]) if known else
                   Check(WARN, key, f"{folder} is not a released version of its skill"))
    return out


def zotero(cfg: Config, p: Probes, offline: bool) -> Check:
    if offline:
        return Check(SKIPPED, "zotero", "not checked (--no-zotero)")
    if not cfg.zotero_api:
        return Check(FAIL, "zotero", "zotero_api is not set in config.toml")
    url = cfg.zotero_api.rstrip("/") + "/items?limit=1"
    if not url.startswith(("http://localhost", "http://127.0.0.1")):
        return Check(WARN, "zotero", "zotero_api is not on localhost; not checked")
    if p.http_ok(url):
        return Check(OK, "zotero", "the local API answers")
    return Check(FAIL, "zotero", "the local API does not answer (open Zotero; enable its local API in Settings)",
                 "open -a Zotero")


def _mtime(path: Path) -> Optional[float]:
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return None


def _older_than(path: Path, seconds: float) -> bool:
    try:
        return time.time() - path.stat().st_mtime > seconds
    except FileNotFoundError:
        return False


def stale_locks(data_dir: Path, p: Probes) -> List[Check]:
    """A lock left by a dead process warns; a lock held by a live one is fine but named with its holder, so an ok
    line is never read as "no lock held" while a run holds one. A file without a process id counts as held, as
    the next writer treats it, until it is older than a minute: then the next writer clears it."""
    out = []
    for name in (*LOCK_FILES.values(), LEGACY_LOCK):
        path = data_dir / name
        try:
            text = path.read_text(errors="replace")
        except FileNotFoundError:
            continue
        match = _PID.match(text)
        pid = int(match.group(1)) if match else 0
        # Gone, or its id now names another process: the lock predates the last boot, or that process started
        # after the lock was taken. The next writer clears it alike.
        if match and (not p.alive(pid) or reused(_mtime(path), p.started(pid), boot_time())):
            out.append(Check(WARN, "locks", f"{name} is left by a process that is gone; the next command that "
                                            f"takes it removes it (for example `zotwise db build`)"))
        elif not text.strip() and _older_than(path, EMPTY_STALE_SECONDS):
            # No run is still about to write its id into it, so the next writer treats it as stale and clears it.
            out.append(Check(WARN, "locks", f"{name} is an empty lock file older than a minute; the next command "
                                            f"that takes it clears it (for example `zotwise db build`)"))
        else:
            out.append(Check(OK, "locks", f"{name} held by {text.strip() or 'an empty lock file'}"))
    return out or [Check(OK, "locks", "none held, none left by a dead process")]


def weekly_run(cfg: Config, p: Probes) -> Check:
    """The last weekly run read as the status reads it: one killed from outside (a restart, a logout) left no end
    line, and nothing resumes it, so it warns with the command that runs it again."""
    found = weekly_block(weekly_log_tail(cfg.data_dir), time.time(), p.alive, p.started)
    if found is None:
        return Check(OK, "weekly run", "no weekly run yet")
    if found["state"] == "stopped":
        return Check(WARN, "weekly run", f"the last run stopped (no end line), last line {found['last_line_at']}: "
                                         f"it was killed from outside and nothing resumes it", WEEKLY_FIX)
    if found["state"] == "ended" and stopped_by_signal(found["end"]):
        return Check(WARN, "weekly run", f"the last run was {found['end']}, last line {found['last_line_at']}: "
                                         f"nothing resumes it", WEEKLY_FIX)
    if found["state"] == "running":
        return Check(OK, "weekly run", f"running (pid {found['pid']})")
    if found["state"] == "unknown":
        return Check(OK, "weekly run", "the last run has no end line yet: running, or stopped")
    return Check(OK, "weekly run", f"the last run ended (last line {found['last_line_at']})")


def arxiv_contact(cfg: Config) -> Check:
    """arXiv may refuse a client whose User-Agent names no contact (a bare one gets 403), so an empty arxiv_mailto
    is a warning. The address itself is never printed."""
    if cfg.arxiv_mailto:
        return Check(OK, "arxiv contact", "arxiv_mailto set")
    return Check(WARN, "arxiv contact", "arxiv_mailto is empty: arXiv may refuse requests that name no contact; "
                                        "set it in config.toml (sent to arXiv only)")


def logs(cfg: Config) -> List[Check]:
    out = []
    size = total_size(cfg.data_dir)
    if size > cfg.logs_warn_gb * (1 << 30):
        out.append(Check(WARN, "logs", f"{size_text(size)}, over logs_warn_gb ({cfg.logs_warn_gb:g} GB): "
                                       f"`zotwise logs status` shows what slimming would save"))
    if not cfg.keep_full_transcripts and any_unslimmed(cfg.data_dir):
        out.append(Check(WARN, "logs", "some transcripts are not slimmed: `zotwise logs slim --apply`"))
    # With keep_full_transcripts on, the slim test is skipped, so the line must not claim they are slimmed.
    kept = "transcripts kept in full (keep_full_transcripts)" if cfg.keep_full_transcripts else "transcripts slimmed"
    return out or [Check(OK, "logs", f"{size_text(size)}, {kept}")]


def optional(cfg: Config, p: Probes) -> List[Check]:
    """Pieces a new install may leave out; each warn names what it would enable."""
    if not p.is_macos:
        return [Check(WARN, "keychain", "not macOS: the Batch API route, Scholar alerts and launchd agents are "
                                        "unavailable")]
    out = []
    found = _keychain_service(p, ANTHROPIC_SERVICE)
    if found == ANTHROPIC_SERVICE:
        out.append(Check(OK, "anthropic key", "in the Keychain"))
    elif found:
        out.append(Check(WARN, "anthropic key", resave_line(ANTHROPIC_SERVICE, ANTHROPIC_STORE), ANTHROPIC_STORE))
    else:
        out.append(Check(WARN, "anthropic key", f"not in the Keychain (service {ANTHROPIC_SERVICE}): enables the "
                                                f"Batch API route and the discovery triage backup",
                         ANTHROPIC_STORE))
    accounts = [a for a in (cfg.scholar_imap_user, *cfg.scholar_imap_backlog_users) if a]
    if not accounts:
        out.append(Check(WARN, "scholar alerts", "no account set: enables the scholar_alert discovery feed"))
    for account in accounts:
        # The address is never printed: output names each account by its tag.
        found = _keychain_service(p, IMAP_SERVICE, account)
        tag = account_tag(account)
        if found == IMAP_SERVICE:
            out.append(Check(OK, "scholar alerts", f"account {tag}: app password in the Keychain"))
        elif found:
            out.append(Check(WARN, "scholar alerts", f"account {tag}: app password "
                                                     f"{resave_line(IMAP_SERVICE, IMAP_STORE, '<alerts address>')}", IMAP_STORE))
        else:
            out.append(Check(WARN, "scholar alerts", f"account {tag}: no app password in the Keychain "
                                                     f"(service {IMAP_SERVICE})", IMAP_STORE))
    return out + launchd(cfg, p.home) + nightly(cfg, p.home)


def _keychain_service(p: Probes, service: str, account: str = "") -> str:
    """The first service, new name before old, that holds the item; "" when none does."""
    for name in keychain_services(service):
        code, _ = p.run(["security", "find-generic-password", "-s", name, *(["-a", account] if account else [])])
        if code == 0:
            return name
    return ""


def _has_stop_grace(plist: Path) -> bool:
    """Whether the installed plist gives the run its stop grace (ExitTimeOut): one installed before the install
    scripts wrote it keeps launchd's default of 20 seconds, which may cut the run's note and notification on a stop
    or a logout, until it is installed again."""
    try:
        data = plistlib.loads(plist.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError):
        return False
    return isinstance(data, dict) and data.get("ExitTimeOut") == STOP_GRACE_SECONDS


def _no_grace(what: str, at: str, install: str) -> Check:
    return Check(WARN, "launchd", f"{what} installed, {at}, without its {STOP_GRACE_SECONDS}-second stop grace "
                                  f"(ExitTimeOut), so a stop or a logout may cut its note: `{install}` while no run "
                                  f"is going writes it", install)


def launchd(cfg: Config, home: Path) -> List[Check]:
    """Each agent installed, at the time the config gives it (launchd keeps the time it was installed with until it
    is installed again), and the two starts not too close together."""
    out = []
    for key, label, what, install in LAUNCH_AGENTS:
        plist = agent_path(home, label)
        if not plist.is_file():
            out.append(Check(WARN, "launchd", f"{what} not installed: `{install}` schedules it", install))
            continue
        want, got = configured_when(cfg, key), installed_when(plist)
        if got is None:
            # Installed, but when launchd starts it is unknown: the config's time would be a guess.
            out.append(Check(WARN, "launchd", f"{what} installed, but its start time cannot be read from {plist}: "
                                              f"`{install}` writes it again", install))
        elif got != want:
            out.append(Check(WARN, "launchd", f"{what} installed for {got}, config says {want}: `{install}`", install))
        elif not _has_stop_grace(plist):
            out.append(_no_grace(what, want, install))
        else:
            out.append(Check(OK, "launchd", f"{what} installed, {want}"))
    for new, old in OLD_AGENT_LABELS.items():
        install = next(i for _, label, _, i in LAUNCH_AGENTS if label == new)
        if agent_path(home, old).is_file():
            out.append(Check(WARN, "launchd", f"the old agent {old} is still installed: `{install}` replaces it",
                             install))
    close = too_close(cfg.weekly_run, cfg.discovery_run)
    if close:
        out.append(Check(WARN, "launchd", close))
    return out


def nightly(cfg: Config, home: Path) -> List[Check]:
    """The nightly collect agent against discovery_collect_nightly and its time, and two failed nights in a row."""
    _key, label, what, install = NIGHTLY
    plist = agent_path(home, label)
    if not cfg.discovery_collect_nightly:
        if plist.is_file():
            remove = "scripts/discovery_run.sh --uninstall-nightly"
            return [Check(WARN, "launchd", f"{what} is installed but discovery_collect_nightly is false: `{remove}`",
                          remove)]
        return [Check(OK, "launchd", f"{what} off (discovery_collect_nightly = false)")]
    if not plist.is_file():
        return [Check(WARN, "launchd", f"{what} not installed: `{install}` schedules it", install)]
    got, want = installed_daily(plist), cfg.discovery_collect_time
    if got is None:
        return [Check(WARN, "launchd", f"{what} installed, but its start time cannot be read from {plist}: "
                                       f"`{install}` writes it again", install)]
    if got != want:
        return [Check(WARN, "launchd", f"{what} installed for {got}, config says {want}: `{install}`", install)]
    out = [Check(OK, "launchd", f"{what} installed, every night at {want}") if _has_stop_grace(plist)
           else _no_grace(what, f"every night at {want}", install)]
    state = nightly_state(cfg.data_dir)
    if state and state["failures"] >= 2:
        out.append(Check(WARN, "launchd", f"{what} failed {state['failures']} nights in a row; last: "
                                          f"{state['result'] or 'exit ' + str(state['code'])}"))
    return out
