"""Fakes for the ingest tests: a local Zotero API built in code, and an extractor that never runs claude.

The extractor fake receives exactly what run_claude would (argv, cwd, transcript path), reads
the out path and item key from the prompt, and acts out one scripted behaviour per item key.
"""

import json
import os
import re
import signal
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

from zotwise.config import Config
from zotwise.ingest.skill import skill_version
from zotwise.zotero.api import ZoteroUnreachable

MODEL = "claude-opus-5-5"
# The pinned skill version: tests that mean "the current version" use this, so a new pin needs no test edits.
CURRENT = skill_version()
FIXTURE_060 = Path(__file__).parent / "fixtures" / "hand_made_0.6.0" / "TEST0103.json"
# TEST0002's JSON from the claude-opus-5 fallback, the paper's text redacted, every key and type
# kept: its key_citations items carry evidence_location, which the schema does not have.
FIXTURE_OPUS5 = Path(__file__).parent / "fixtures" / "opus5_fallback" / "TEST0002.json"
# TEST0028's transcript from the first real usage-limit hit, hook output trimmed: two user
# SessionStart hooks, an init event listing user plugins, a `rejected` rate_limit_event, the <synthetic>
# "You've hit your session limit" message and a result event with terminal_reason api_error.
REAL_LIMIT = Path(__file__).parent / "fixtures" / "transcripts" / "limit_rejected.log"
# The three sessions the safety check stopped (TEST0019, TEST0035, TEST0009), cut from their real
# transcripts: paper text, thinking and long outputs removed, user setup events dropped, em dashes made hyphens.
# TEST0019 and TEST0035 carry the injected message and a FAILED reply; TEST0009 also the model_refusal_fallback
# event, a turn served by claude-opus-5 and a reply whose FAILED line is not at its start.
REFUSALS = Path(__file__).parent / "fixtures" / "transcripts"
# TEST0056's session of run 20261111T021503Z, when the claude login had expired: the init event
# (its command, skill and plugin lists dropped), the <synthetic> "Failed to authenticate" message with
# "error":"authentication_failed", and the error result event with terminal_reason api_error. Exit code 1.
AUTH_EXPIRED = REFUSALS / "auth_expired_TEST0056.log"


def refusal_fixture(key: str) -> str:
    return (REFUSALS / f"refusal_{key}.log").read_text(encoding="utf-8")
CLEAN = b"%PDF-1.4\nclean\n%%EOF\n"
WRAPPED = (b"--BOUND\r\nContent-Disposition: form-data; name=\"file\"; filename=\"w.pdf\"\r\n\r\n"
           + CLEAN + b"\r\n--BOUND--\r\n")


class FakeZotero:
    """Serves items/top, attachments and collections in the local API's JSON shape."""

    def __init__(self, storage: Path):
        self.storage = storage
        self.top: List[Dict[str, Any]] = []
        self.atts: List[Dict[str, Any]] = []
        self.cols: List[Dict[str, Any]] = []
        self.down = False

    def item(self, key: str, title: str = "", item_type: str = "journalArticle", added: str = "2024-01-01T00:00:00Z",
             tags: tuple = (), collections: tuple = (), pdf: Optional[bytes] = b"", n_pdfs: int = 1,
             doi: str = "") -> None:
        """`pdf` b"" (default) is a clean PDF unique to this item, so no two items share a hash."""
        if pdf == b"":
            pdf = b"%PDF-1.4\n" + key.encode() + b"\n%%EOF\n"
        self.top.append({"key": key, "version": 1, "meta": {"parsedDate": "2001"}, "data": {
            "key": key, "itemType": item_type, "title": title or f"Title of {key}", "date": "2001",
            "creators": [{"creatorType": "author", "firstName": "A", "lastName": key.title()}],
            "dateAdded": added, "tags": [{"tag": t} for t in tags], "collections": list(collections),
            **({"DOI": doi} if doi else {})}})
        for n in range(n_pdfs if pdf is not None else 0):
            att = f"A{n}{key}"[:8]
            if any(a["key"] == att for a in self.atts):
                # Invented keys share their first characters (TEST0001, TEST0002), so fall back to the last six.
                att = f"A{n}{key[-6:]}"
            folder = self.storage / att
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "paper.pdf").write_bytes(pdf if n == 0 else pdf + bytes([n]))
            # Every local API record carries its version; a test bumps it to stand for a changed attachment.
            self.atts.append({"key": att, "version": 1,
                              "links": {"enclosure": {"href": f"file://{folder}/paper.pdf"}}, "data": {
                "key": att, "itemType": "attachment", "parentItem": key, "linkMode": "imported_file",
                "contentType": "application/pdf", "filename": "paper.pdf"}})

    def collection(self, key: str, name: str, parent: Optional[str] = None) -> None:
        self.cols.append({"key": key, "data": {"key": key, "name": name, "parentCollection": parent or False}})

    def __call__(self, url: str):
        if self.down:
            raise ZoteroUnreachable(f"no answer from {url}")
        parsed = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(parsed.query))
        if parsed.path.endswith("/collections"):
            records = self.cols
        else:
            records = self.atts if q.get("itemType") == "attachment" else self.top
        start, limit = int(q.get("start", 0)), int(q["limit"])
        return {"Total-Results": str(len(records)), "Last-Modified-Version": "7"}, records[start:start + limit]


# Each test's system temp folder, set by conftest: <tmp_path>-systemp, beside tmp_path, so a test listing its
# tmp_path never sees it.
SYSTEM_TEMP = "-systemp"


def system_temp_for(tmp_path: Path) -> Path:
    return tmp_path.parent / (tmp_path.name + SYSTEM_TEMP)


def data_dir_of(cwd: Path) -> Path:
    """The test's data folder (tmp_path/data), from a session's working folder under its system temp folder."""
    return next(p.parent / p.name[:-len(SYSTEM_TEMP)] / "data" for p in cwd.parents if p.name.endswith(SYSTEM_TEMP))


def only_run_logs(data_dir: Path) -> bool:
    """Every run writes its full log to logs/runs/, a dry run and a refused run too.
    True when that is all there is under data_dir (or it does not exist)."""
    runs, history = data_dir / "logs" / "runs", data_dir / "logs" / "lock_history"
    # A run that took a lock also leaves its take and release in the lock history (monthly files).
    return all(p in (runs, history) or runs in p.parents or history in p.parents or p in runs.parents
               for p in data_dir.rglob("*"))


def config(tmp: Path) -> Config:
    return Config(vault_root=tmp / "vault", data_dir=tmp / "data", zotero_api="http://zotero.test/api/users/0",
                  zotero_data_dir=tmp / "Zotero", model=MODEL)


def _event(kind: str, **kw: Any) -> str:
    return json.dumps({"type": kind, **kw})


def assistant(model: str, text: str = "working") -> str:
    return _event("assistant", message={"model": model, "content": [{"type": "text", "text": text}]})


def read_call(model: str, path: str, pages: Optional[str]) -> str:
    """An assistant event with one Read tool_use, as a real session reads its PDF."""
    given: Dict[str, Any] = {"file_path": path, **({"pages": pages} if pages is not None else {})}
    return _event("assistant", message={"model": model, "content": [
        {"type": "tool_use", "id": f"toolu_{abs(hash((path, pages))) % 10**8}", "name": "Read", "input": given}]})


def result(text: str, is_error: bool = False, subtype: str = "success", extra: Optional[Dict[str, Any]] = None) -> str:
    return _event("result", subtype=subtype, is_error=is_error, result=text, **(extra or {}))


class FakeExtractor:
    """`behaviour[item_key]`: ok, skip_pages (reads page 1 only), whole_file (one Read with no pages), mismatch, no_json, bad_json, list_json, wrong_key, failed_reply, limit,
    limit_synthetic, limit_stderr, limit_real (the real transcript, REAL_LIMIT), ok_user_setup (ok, but the
    transcript opens with REAL_LIMIT's hook and init events); and the session faults: max_turns, api_error, killed (no result
    event, a cut last line, exit -9), exit_nonzero, escape (also writes into out/, outside its folder),
    sigterm (the run is sent SIGTERM mid-session); auth (the expired-login transcript, AUTH_EXPIRED); refusal:<KEY> (the real refusal transcript of KEY, exit 0) and
    refused_json (a JSON written, then the injected safety-check message: refused all the same); extra_field (FIXTURE_OPUS5 from the pinned model) and
    opus5_fallback (FIXTURE_OPUS5 served by claude-opus-5), which the renderer refuses; wrong_sha (a JSON whose
    source.pdf_sha256 is not the hash given). Unlisted keys behave
    as ok. Records every argv, the working directory, and the files in out/ at the moment each session ran."""

    def __init__(self, behaviour: Optional[Dict[str, str]] = None):
        self.behaviour = behaviour or {}
        self.calls: List[List[str]] = []
        self.cwds: List[Path] = []
        self.out_seen: List[List[str]] = []
        self.efforts: List[str] = []
        # Written into every result event when set: the usage fields of a real one.
        self.usage: Optional[Dict[str, Any]] = None

    def __call__(self, argv: List[str], cwd: Path, log_path: Path) -> int:
        self.calls.append(argv)
        self.cwds.append(cwd)
        # cwd is <system temp>/zotwise-<digest>/<run id>[/<key>]; each test's data folder sits beside its
        # system temp folder (conftest).
        data_dir = data_dir_of(cwd)
        self.out_seen.append(sorted(p.relative_to(data_dir / "out").as_posix()
                                    for p in (data_dir / "out").rglob("*.json")))
        prompt = argv[2]
        out = Path(re.search(r'out="([^"]+)"', prompt).group(1))
        out = out if out.is_absolute() else cwd / out
        key = re.search(r"item_key=(\S+)", prompt).group(1)
        # The skill records what the invocation gives it, as a real session does: the hash and the stamp.
        sha = re.search(r"pdf_sha256=(\S+)", prompt).group(1)
        stamp = re.search(r"extracted_at=(\S+)", prompt).group(1)
        mode = self.behaviour.get(key, "ok")
        # The model the session was asked for is the one it serves, unless the mode says otherwise.
        asked = argv[argv.index("--model") + 1]
        self.efforts.append(argv[argv.index("--effort") + 1])
        lines = [_event("system", subtype="init", model=MODEL)]
        if mode in ("max_turns", "api_error", "killed", "exit_nonzero", "escape", "sigterm"):
            record = json.loads(FIXTURE_060.read_text())
            record["source"]["item_key"], record["source"]["pdf_sha256"] = key, sha
            record["source"]["extracted_at"] = stamp
            out.write_text(json.dumps(record))
            lines.append(assistant(MODEL))
            code = 0
            if mode == "max_turns":
                lines.append(result("", is_error=True, subtype="error_max_turns"))
            elif mode == "api_error":
                lines.append(result("API Error: 500 overloaded", is_error=True))
            elif mode == "killed":
                lines.append('{"type":"assistant","message":{"model":"' + MODEL + '","content":[{"type":"text",'
                             '"text":"the rate limit of the column was')
                code = -9
            elif mode == "exit_nonzero":
                lines.append(result(str(out)))
                code = 1
            elif mode == "escape":
                stray = data_dir / "out" / CURRENT / "STRAY001.json"
                stray.parent.mkdir(parents=True, exist_ok=True)
                stray.write_text(json.dumps(record))
                lines.append(result(str(out)))
            else:
                log_path.write_text("\n".join(lines) + "\n")
                if signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, None):
                    raise AssertionError("no SIGTERM handler installed; a real SIGTERM would kill the run here")
                os.kill(os.getpid(), signal.SIGTERM)
            log_path.write_text("\n".join(lines) + ("\n" if mode != "killed" else ""))
            return code
        if mode.startswith("refusal:"):
            # The real session wrote into its own temp folder; the replay names this one, so the check on writes
            # outside it holds.
            log_path.write_text(re.sub(r"/Users/example/GitHub/zotwise/data/tmp/\d{8}T\d{6}Z", str(cwd),
                                       refusal_fixture(mode.split(":", 1)[1])), encoding="utf-8")
            return 0
        if mode == "refused_json":
            record = json.loads(FIXTURE_060.read_text())
            record["source"]["item_key"], record["source"]["pdf_sha256"] = key, sha
            record["source"]["extracted_at"] = stamp
            out.write_text(json.dumps(record))
            lines += [assistant(asked), _event("user", message={"role": "user", "content": [
                {"type": "text", "text": "Your response above was stopped by a safety classifier. Do not produce "
                                         "that content again."}]}), result(str(out))]
            log_path.write_text("\n".join(lines) + "\n")
            return 0
        if mode == "auth":
            log_path.write_text(AUTH_EXPIRED.read_text())
            return 1
        if mode == "limit_real":
            log_path.write_text(REAL_LIMIT.read_text())
            return 1
        if mode == "ok_user_setup":
            lines = REAL_LIMIT.read_text().splitlines()[:5]
            mode = "ok"
        if mode == "finder":
            # What macOS Finder leaves when out/ is browsed mid-session: hidden, so not a stray write.
            for hidden in (data_dir / "out" / ".DS_Store", data_dir / "out" / CURRENT / ".DS_Store",
                           data_dir / "out" / CURRENT / ".hidden" / "x.json"):
                hidden.parent.mkdir(parents=True, exist_ok=True)
                hidden.write_text("finder")
            mode = "ok"
        if mode in ("skip_pages", "whole_file"):
            # For the pages-read guard: page 1 only, or one Read with no pages argument.
            reads = [("1", MODEL)] if mode == "skip_pages" else [(None, MODEL)]
            mode = "ok"
        else:
            reads = None
        if mode in ("ok", "wrong_key", "bad_json", "mismatch", "extra_field", "opus5_fallback", "wrong_sha"):
            fixture = FIXTURE_OPUS5 if mode in ("extra_field", "opus5_fallback") else FIXTURE_060
            record = json.loads(fixture.read_text())
            record["source"]["item_key"] = "ZZZZZZZZ" if mode == "wrong_key" else key
            # wrong_sha: the JSON records a hash other than the one given (failed).
            record["source"]["pdf_sha256"] = "0" * 64 if mode == "wrong_sha" else sha
            record["source"]["extracted_at"] = stamp
            other = "claude-haiku-5-5" if asked == "claude-sonnet-5-5" else "claude-sonnet-5-5"
            served = other if mode == "mismatch" else "claude-opus-5" if mode == "opus5_fallback" else asked
            if mode == "ok":
                # The skill records the model it ran as (papers.model, read by rerun --extracted-with).
                record["source"]["model"] = served
            out.write_text("{not json" if mode == "bad_json" else json.dumps(record))
            # The session reads its PDF as a real one does: every page passed as pages=<N>, in one Read call.
            pdf = re.search(r'/paper-extract "([^"]+)"', prompt).group(1)
            counted = re.search(r"\bpages=(\d+)", prompt)
            for spec, model in reads or [(f"1-{counted.group(1)}" if counted else None, served)]:
                lines.append(read_call(model, pdf, spec))
            lines += [assistant(served), assistant("<synthetic>", "x"),
                      result(str(out), **({"extra": self.usage} if self.usage else {}))]
        elif mode == "list_json":
            out.write_text("[]")
            lines += [assistant(MODEL), result(str(out))]
        elif mode == "no_json":
            lines += [assistant(MODEL), result("I could not finish.")]
        elif mode == "failed_reply":
            lines += [assistant(MODEL), result("FAILED: Read tool could not open the file")]
        elif mode == "limit":
            lines += [result("Claude AI usage limit reached|1760400000", is_error=True)]
        elif mode == "limit_synthetic":
            lines += [assistant("<synthetic>", "You've hit your limit · resets 3pm (Europe/London)"),
                      result("You've hit your limit · resets 3pm", is_error=True)]
        elif mode == "limit_weekly":
            lines += [assistant("<synthetic>", "You've hit your weekly limit · resets Mon 12:00am"),
                      result("You've hit your weekly limit · resets Mon 12:00am", is_error=True)]
        elif mode == "limit_stderr":
            lines += ["API Error: 429 {\"type\":\"error\",\"error\":{\"type\":\"rate_limit_error\"}}"]
        log_path.write_text("\n".join(lines) + "\n")
        return 1 if mode.startswith("limit") or mode == "no_json" else 0
