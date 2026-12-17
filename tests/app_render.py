"""Renders app/zotwise.html in headless Chrome with a recorded status snapshot, so a test can check what the page
shows, not only its source text.

The page reaches zotwise only by spawning `uv run ... zotwise <words>` through the desktop runtime, so a stub of
that runtime (window.claude.use("desktop")) answers each call from the fixtures in tests/fixtures/app/ and records
what the page asks of the menu bar and notifications. After the page has rendered, the harness opens History and
then puts the recorded calls in the DOM, and Chrome prints the DOM. No network, no real runtime, no zotwise run.
"""

import html
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app" / "zotwise.html"
FIXTURES = ROOT / "tests" / "fixtures" / "app"
# Taken at import, before the test guard replaces Popen: rendering the page is this module's one process.
REAL_POPEN = subprocess.Popen
CHROMES = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
           "/Applications/Chromium.app/Contents/MacOS/Chromium")

STUB = r"""
<script>
(() => {
  const F = __FIXTURES__;
  const PLAN = __PLAN__;
  // A test may fix the clock (milliseconds since the epoch), so what the page works out from now (how far into a
  // usage window it is, whether a reset has passed) reads the same on every machine and day.
  const NOW_AT = __NOW__;
  if (NOW_AT !== null) {
    const Real = Date;
    window.Date = class extends Real {
      constructor(...a) { if (a.length) super(...a); else super(NOW_AT); }
      static now() { return NOW_AT; }
    };
  }
  const calls = { tray: [], notify: [], spawned: [] };
  window.__calls = calls;
  // The answers themselves, so a test's steps can change one between two reads (a hand edit of config.toml).
  window.__fixtures = F;
  const answer = (words) => {
    const w = words.join(" ");
    if (w.startsWith("control status")) return F.status;
    if (w.startsWith("control actions")) return F.actions;
    if (w.startsWith("control jobs")) return { schema: 1, jobs: F.jobs || [] };
    if (w.startsWith("control log")) return F.log;
    if (w.startsWith("doctor")) return F.doctor;
    // The snapshot check before each refresh: production prints nothing when Zotero does not answer, the library is
    // unchanged or the lock is held (exit 0), and a summary when it retook the snapshot. Plain text, not JSON.
    if (w.startsWith("zotero inventory")) { calls.inventory = (calls.inventory || 0) + 1; return { text: F.inventory || "" }; }
    if (w.startsWith("config show")) return F.config;
    // A start without --yes is the check before it: what production's plan answers (see PLAN), or the refusal a
    // test gives. The command is the words given, as zotwise would print them.
    if (w.startsWith("control start") && !words.includes("--yes")) {
      if (F.plan) return F.plan;
      const argv = ["zotwise", ...words.slice(2).filter((x) => !x.startsWith("--"))];
      return { ...PLAN, action: words[2], argv, message: `would run: ${argv.join(" ")}` };
    }
    // A read action run to its end in the foreground (the review's dry-run twin): production's answer for a run,
    // its output included, or the one a test gives.
    if (w.startsWith("control start") && words.includes("--foreground")) {
      return F.foreground || { ...PLAN, outcome: "ran", action: words[2], code: 0, message: `${words[2]} exited 0`,
                               stdout: `(${words[2]} output)` };
    }
    return { schema: 1 };
  };
  const child = (out, ms = 5) => {
    const handlers = { stdout: [], stderr: [], close: [], error: [] };
    setTimeout(() => { handlers.stdout.forEach((h) => h(out)); handlers.close.forEach((h) => h(0)); }, ms);
    return { stdout: { on: (e, h) => handlers.stdout.push(h) }, stderr: { on: (e, h) => handlers.stderr.push(h) },
             on: (e, h) => (handlers[e] || []).push(h), kill: () => Promise.resolve() };
  };
  const ok = () => Promise.resolve();
  const desktop = {
    fs: { readFile: async (p) => { if (String(p).includes("zotwise-app/settings.json")) return JSON.stringify(F.settings); throw new Error("no file"); },
          writeFile: ok, mkdir: ok, exists: async () => true },
    os: { homedir: async () => "/home/example" },
    permissions: { state: async (name) => (name ? (name === "notifications" || name === "menu-bar" ? "granted" : "denied")
                                                : { "full-access": "granted" }),
                   request: async () => ({ "full-access": "granted", notifications: "granted" }), manage: ok },
    childProcess: { spawn: (program, args) => {
      calls.spawned.push([program, ...args]);
      if (program === "/bin/zsh") return child(String(args[1]).includes("env") ? ["PATH=/usr/bin:/bin", "HOME=/home/example", ""].join(String.fromCharCode(0)) : "/home/example/.local/bin/uv\n");
      const i = args.indexOf("zotwise");
      const got = answer(args.slice(i + 1));
      // A test may make every snapshot check after the first slow (a retake takes about 10 seconds).
      if (got && typeof got.text === "string") return child(got.text, calls.inventory > 1 && F.inventoryMs ? F.inventoryMs : 5);
      return child(JSON.stringify(got));
    } },
    pty: { spawn: () => ({ onData: () => {}, kill: ok }) },
    shell: { openPath: ok },
    notification: { show: async (n) => { calls.notify.push(n.body); } },
    tray: { set: async (t) => { calls.tray.push(t.title); }, remove: ok },
    window: { show: ok, setOptions: ok },
    app: { dock: { setIcon: ok } },
    Menu: { setApplicationMenu: ok },
    install: { state: async () => "installed" },
  };
  window.claude = { use: async () => desktop };
  // Once the dashboard has rendered: open History, then leave the recorded calls where the DOM dump shows them.
  setTimeout(() => { document.querySelector('[data-tab="history"]')?.click(); }, 1500);
  // A test's own steps (an async function body) run after that, with `wait(ms)` and `set(node, value)` to hand.
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const set = (node, value) => { node.value = value; node.dispatchEvent(new Event("input", { bubbles: true }));
                                 node.dispatchEvent(new Event("change", { bubbles: true })); };
  setTimeout(async () => { try { await (async () => { __STEPS__ })(); } catch (e) { calls.stepError = String(e); } },
             1800);
  setTimeout(() => {
    const pre = document.createElement("pre"); pre.id = "__calls"; pre.textContent = JSON.stringify(calls);
    document.body.append(pre);
    // Rendered inside a frame of a set width: Chrome prints only the outer page, so the calls go up to it.
    if (window.parent !== window) window.parent.postMessage(JSON.stringify(calls), "*");
  }, 3000);
})();
</script>
"""


def chrome() -> Optional[str]:
    """A Chrome or Chromium to run headless, or None when this machine has none. ZOTWISE_CHROME, when set, names
    the one to use (CI sets it to the Chrome it installs)."""
    named = os.environ.get("ZOTWISE_CHROME")
    if named and os.path.exists(named):
        return named
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return next((c for c in CHROMES if os.path.exists(c)), None)


def plan_answer() -> Dict[str, Any]:
    """The shape of production's answer to a start checked without --yes, its fields filled per start by the stub."""
    from zotwise.control.jobs import Outcome
    return Outcome("planned", "", "", []).as_dict()


def fixtures(status: Optional[Dict[str, Any]] = None, settings: Optional[Dict[str, Any]] = None,
             doctor: Optional[Dict[str, Any]] = None, config: Optional[Dict[str, Any]] = None,
             plan: Optional[Dict[str, Any]] = None, foreground: Optional[Dict[str, Any]] = None,
             inventory: str = "", inventory_ms: int = 0,
             jobs: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    load = lambda name: json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))  # noqa: E731
    return {"status": status if status is not None else load("status"), "actions": load("actions"),
            "log": load("log"), "doctor": doctor if doctor is not None else load("doctor"),
            "config": config if config is not None else load("config"), "jobs": jobs or [], "plan": plan,
            "foreground": foreground, "inventory": inventory, "inventoryMs": inventory_ms,
            "settings": {"repo": "/home/example/zotwise", "uv": "/home/example/.local/bin/uv", "setupDone": True,
                         "menuBar": True, "notify": True, **(settings or {})}}


# Web fonts the app links; the test page drops them, as Chrome could only fetch them from the web.
_WEB_FONT = re.compile(r'<link[^>]*(?:fonts\.googleapis\.com|fonts\.gstatic\.com)[^>]*>\n?')


def page_for_chrome(html_text: str, stub: str) -> str:
    """The app page as the test hands it to Chrome: no web font links, the runtime stub before its module script."""
    page = _WEB_FONT.sub("", html_text)
    at = page.index('<script type="module">')
    return page[:at] + stub + page[at:]


# The outer page for a render at a set width. Headless Chrome will not make its window narrower than 500 px, so the
# app runs in a frame of the width asked for; the frame's own viewport is then that wide, as a narrow window is.
FRAME = """<!DOCTYPE html><html><body style="margin:0">
<iframe src="index.html" style="border:0;width:__WIDTH__px;height:900px"></iframe>
<script>
window.addEventListener("message", (e) => {
  const pre = document.createElement("pre"); pre.id = "__calls"; pre.textContent = e.data; document.body.append(pre);
});
</script></body></html>
"""


def chrome_command(exe: str, tmp: Path, page: Path) -> List[str]:
    """Headless Chrome printing the page's DOM. Its own background traffic (updates, sync) is off, and every host
    name resolves to nothing, so neither Chrome nor the page reaches the network."""
    return [exe, "--headless=new", "--disable-gpu", "--no-sandbox", "--no-first-run", "--no-default-browser-check",
            "--disable-background-networking", "--disable-component-update", "--disable-sync", "--disable-extensions",
            "--host-resolver-rules=MAP * ~NOTFOUND", f"--user-data-dir={tmp}/profile", "--virtual-time-budget=6000",
            "--dump-dom", page.as_uri()]


def render(status: Optional[Dict[str, Any]] = None, settings: Optional[Dict[str, Any]] = None,
           doctor: Optional[Dict[str, Any]] = None, steps: str = "", config: Optional[Dict[str, Any]] = None,
           page: Optional[Path] = None, plan: Optional[Dict[str, Any]] = None,
           foreground: Optional[Dict[str, Any]] = None, inventory: str = "", inventory_ms: int = 0,
           jobs: Optional[List[Dict[str, Any]]] = None, now: Optional[datetime] = None,
           width: Optional[int] = None) -> str:
    """The page's DOM after it rendered the snapshot (the fixture by default) and opened History, then ran `steps`
    (JavaScript statements, `await` allowed) as a person would click through the page. `page` is another copy of
    the app to render (a stamped publish copy); app/zotwise.html by default. `plan` replaces the answer to the
    check before a start (a refusal, say). `inventory` is what the snapshot check before each refresh prints, and
    `inventory_ms` how long every check after the first takes. `jobs` is what the control jobs list answers (none by
    default), and `now` fixes the page's clock (the real one by default). With `width` the page runs in a frame that
    many pixels wide, and the DOM returned holds only the recorded calls (what `steps` measured). Skips the calling test where
    this machine has no Chrome, unless ZOTWISE_REQUIRE_CHROME is set (CI sets it), where that is a failure."""
    exe = chrome()
    if exe is None:
        if os.environ.get("ZOTWISE_REQUIRE_CHROME"):
            raise FileNotFoundError("no Chrome or Chromium to render the app with, and ZOTWISE_REQUIRE_CHROME is set")
        pytest.skip("no Chrome or Chromium to render the app with")
    stub = STUB.replace("__FIXTURES__", json.dumps(fixtures(status, settings, doctor, config, plan, foreground, inventory,
                                                            inventory_ms, jobs)))
    stub = stub.replace("__NOW__", json.dumps(int(now.timestamp() * 1000) if now else None))
    stub = stub.replace("__PLAN__", json.dumps(plan_answer()))
    stub = stub.replace("__STEPS__", steps)
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "index.html"
        target.write_text(page_for_chrome((page or APP).read_text(encoding="utf-8"), stub), encoding="utf-8")
        if width is not None:
            target = Path(tmp) / "frame.html"
            target.write_text(FRAME.replace("__WIDTH__", str(width)), encoding="utf-8")
        # Its own group, so a Chrome that hangs is ended with every helper process it started.
        proc = REAL_POPEN(chrome_command(exe, Path(tmp), target), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, start_new_session=True)
        try:
            out, err = proc.communicate(timeout=120)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
    if proc.returncode != 0:
        raise RuntimeError(f"chrome exited {proc.returncode}: {err[-500:]}")
    return out


class _ById(HTMLParser):
    """The text inside the element with one id, nested elements included."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

    def __init__(self, wanted: str) -> None:
        super().__init__()
        self.wanted, self.depth, self.parts = wanted, 0, []   # type: ignore[var-annotated]

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self.VOID:
            return
        if self.depth:
            self.depth += 1
        elif dict(attrs).get("id") == self.wanted:
            self.depth = 1

    def handle_endtag(self, tag: str) -> None:
        if self.depth and tag not in self.VOID:
            self.depth -= 1

    def handle_data(self, data: str) -> None:
        if self.depth:
            self.parts.append(data)


def text_of(dom: str, element_id: str) -> str:
    """The visible words inside the element with this id, spaces squeezed."""
    p = _ById(element_id)
    p.feed(dom)
    return " ".join(" ".join(p.parts).split())


def calls(dom: str) -> Dict[str, Any]:
    """What the page asked of the menu bar, notifications and processes."""
    return json.loads(html.unescape(text_of(dom, "__calls")) or "{}")


def tips(dom: str) -> str:
    """Every hover text on the page (data-tip and title attributes), for what is shown on hover."""
    return html.unescape(" ".join(re.findall(r'(?:data-tip|title)="([^"]*)"', dom)))
