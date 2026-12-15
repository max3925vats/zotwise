"""Fakes for the triage tests: a small store with scored candidates and a bar, a summaries store with hubs,
a fake `paper-triage` session and a fake Anthropic client with the `messages.batches` and
`messages.count_tokens` surface. No test runs claude or calls the API."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence

from zotwise.config import Config
from zotwise.discovery.store import Candidate, open_store, store_path, upsert
from zotwise.discovery.triage.inputs import CANDIDATES_FILE, HUBS_FILE
from zotwise.summaries.store import SUMMARY, Provenance, connect, write_part

from ingest_fakes import AUTH_EXPIRED, assistant, result
from ingest_fakes import data_dir_of

MODEL = "claude-sonnet-5-5"
VERSION = "cold-2026-11-22-0123abcd"
HUBS = [("Hydrophobic interaction chromatography", "Papers use HIC for aggregates [@K1].", ["K1", "K2", "K3"]),
        ("Protein adsorption", "Simulations of lysozyme on surfaces [@K2; @K3].", ["K2", "K3"]),
        ("Ion exchange", "Salt gradients for charge variants [@K1].", ["K1", "K2", "K3", "K4"])]
API_KEY = "fake-anthropic-test-key-not-real"
OA_KEY = "oa_SECRET_KEY_123"
NOW = datetime(2026, 11, 22, 6, 0, tzinfo=timezone.utc)


def make_config(tmp: Path, **kw: Any) -> Config:
    base = dict(vault_root=tmp / "vault", data_dir=tmp / "data", openalex_api_key=OA_KEY, triage_model=MODEL)
    base.update(kw)
    cfg = Config(**base)
    cfg.vault_root.mkdir(parents=True, exist_ok=True)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    return cfg


def write_hubs(cfg: Config, hubs: Sequence = HUBS) -> None:
    conn = connect(cfg.summaries_path)
    for i, (name, text, papers) in enumerate(hubs):
        write_part(conn, f"key{i}", SUMMARY, name, papers, {"in_library": text}, Provenance("r", "m", "e", "h"))
    conn.commit()
    conn.close()


def skill(tmp: Path) -> Path:
    folder = tmp / "skill" / "paper-triage"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: paper-triage\n---\nfake triage skill\n\nVersion 0.3.0.\n")
    return folder


def add_candidates(cfg: Config, n: int, title_only_every: int = 4, below: Sequence[int] = ()) -> List[int]:
    """n candidates, every `title_only_every`th title only, scored under VERSION (score falls with index);
    those whose index is in `below` are under the bar. Returns their cand_ids, best score first."""
    conn = open_store(store_path(cfg.data_dir))
    conn.execute("INSERT OR REPLACE INTO bars (model_version, kind, bar_title_abstract, bar_title_only, "
                 "n_title_abstract, n_title_only, computed_at) VALUES (?,?,?,?,?,?,?)",
                 (VERSION, "cold", 0.5, 0.4, 10, 10, NOW.isoformat()))
    ids = []
    for i in range(n):
        title_only = title_only_every and i % title_only_every == title_only_every - 1
        cand = Candidate(title=f"Paper {i} on chromatography", doi=f"10.9/p{i}", venue="J Chromatogr A", year=2026,
                         abstract=None if title_only else f"Abstract {i} about resins.", abstract_source="crossref",
                         authors=({"family": "Lee", "given": "Ann"}, {"family": "Kim", "given": "Bo"}))
        cid = upsert(conn, cand, "journal", "0021-9673", "run0", NOW)
        conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                     "VALUES (?,?,?,?,?,?)", (cid, VERSION, "{}", 0.99 - i * 0.001, int(i not in below),
                                              NOW.isoformat()))
        ids.append(cid)
    conn.commit()
    conn.close()
    return ids


def verdict_line(rec: Dict[str, Any], verdict: str = "read", hubs: Sequence[str] = (HUBS[0][0],),
                 reason: str = "HIC resin screening; matches the HIC hub") -> str:
    return json.dumps({"cand_id": rec["cand_id"], "verdict": verdict, "reason": reason, "hubs": list(hubs)})


Writer = Callable[[List[Dict[str, Any]]], str]


def _real_ids(data_dir: Path, titles: Sequence[str]) -> Dict[str, int]:
    """Title -> cand_id from the store. A session sees only aliases; the fakes map
    them back by title so a test's writer and its assertions speak in real ids."""
    conn = open_store(store_path(data_dir))
    try:
        return {r[0]: int(r[1]) for r in conn.execute(
            f"SELECT title, cand_id FROM candidates WHERE title IN ({', '.join('?' * len(titles))})", list(titles))}
    finally:
        conn.close()


def _realiased(text: str, to_alias: Dict[int, int]) -> str:
    """The writer's lines with each real id put back as its alias, as a model answers with the id it was given.
    An id that is no candidate of the batch is left as written."""
    lines = []
    for raw in text.splitlines():
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            lines.append(raw)
            continue
        if isinstance(obj, dict) and isinstance(obj.get("cand_id"), int) and obj["cand_id"] in to_alias:
            obj["cand_id"] = to_alias[obj["cand_id"]]
            raw = json.dumps(obj)
        lines.append(raw)
    return "".join(line + "\n" for line in lines)


def all_read(records: List[Dict[str, Any]]) -> str:
    return "".join(verdict_line(r) + "\n" for r in records)


class FakeTriage:
    """One session per call. `modes` (one per call, else `mode`): ok, limit, auth, refused (a refusal fallback
    event, then a FAILED reply), hard_refused (`model_refusal_no_fallback`), fallback_ok (Claude Code would move
    the session to claude-opus-5, which writes every verdict; triage counts it as refused), failed (a FAILED
    reply), mismatch (served by another model). `write` makes the output text from the batch's records.
    The records a session is sent carry aliases: `sent` keeps them as sent, `batches` (and `write`) see them with
    their real ids, and the output goes back under the aliases."""

    def __init__(self, mode: str = "ok", modes: Optional[List[str]] = None, write: Writer = all_read,
                 model: str = MODEL, usage: Optional[Dict[str, int]] = None) -> None:
        self.mode, self.modes, self.write, self.model = mode, modes, write, model
        self.usage = usage or {"input_tokens": 100, "cache_creation_input_tokens": 50,
                               "cache_read_input_tokens": 850, "output_tokens": 300}
        self.calls: List[List[str]] = []
        self.batches: List[List[Dict[str, Any]]] = []
        self.sent: List[List[Dict[str, Any]]] = []
        self.hubs_seen: List[Optional[str]] = []
        self.interests_seen: List[Optional[str]] = []

    def __call__(self, argv: List[str], cwd: Path, log_path: Path) -> int:
        mode = self.modes[len(self.calls)] if self.modes else self.mode
        self.calls.append(argv)
        prompt = argv[2]
        folder = cwd / re.search(r'^/paper-triage "([^"]+)"', prompt).group(1)
        out = cwd / re.search(r'out="([^"]+)"', prompt).group(1)
        sent = [json.loads(x) for x in (folder / CANDIDATES_FILE).read_text().splitlines()]
        self.sent.append(sent)
        real = _real_ids(data_dir_of(cwd), [r["title"] for r in sent])
        records = [{**r, "cand_id": real.get(r["title"], r["cand_id"])} for r in sent]
        to_alias = {rec["cand_id"]: x["cand_id"] for rec, x in zip(records, sent)}
        self.batches.append(records)
        # A run judged against an interests file sends no hubs.tsv; the interests it sends are kept.
        hubs = folder / HUBS_FILE
        self.hubs_seen.append(hubs.read_text() if hubs.exists() else None)
        interests = folder / "interests.md"
        self.interests_seen.append(interests.read_text() if interests.exists() else None)
        served = "claude-opus-5-5" if mode == "mismatch" else self.model
        lines = [json.dumps({"type": "system", "subtype": "init", "model": served, "tools": ["Read", "Write"]}),
                 assistant(served)]
        code = 0
        if mode in ("ok", "mismatch"):
            out.write_text(_realiased(self.write(records), to_alias))
            lines.append(result(str(out), extra={"usage": self.usage, "num_turns": 3}))
        elif mode == "limit":
            lines.append(result("Claude AI usage limit reached|1760400000", is_error=True))
            code = 1
        elif mode == "auth":
            lines = AUTH_EXPIRED.read_text().splitlines()
            code = 1
        elif mode == "refused":
            out.write_text("")
            lines += [json.dumps({"type": "system", "subtype": "model_refusal_fallback", "trigger": "refusal",
                                  "original_model": served, "fallback_model": "claude-opus-5"}),
                      result("FAILED: stopped")]
        elif mode == "hard_refused":
            lines += [json.dumps({"type": "system", "subtype": "model_refusal_no_fallback", "trigger": "refusal",
                                  "original_model": served}), result("FAILED: stopped")]
        elif mode == "fallback_ok":
            lines += [json.dumps({"type": "system", "subtype": "model_refusal_fallback", "trigger": "refusal",
                                  "original_model": served, "fallback_model": "claude-opus-5"}),
                      assistant("claude-opus-5")]
            out.write_text(_realiased(self.write(records), to_alias))
            lines.append(result(str(out), extra={"usage": self.usage, "num_turns": 3}))
        elif mode == "failed":
            lines.append(result("FAILED: candidates.jsonl unreadable"))
        log_path.write_text("\n".join(lines) + "\n")
        return code


# The Batch API: outcomes per candidate, by cand_id; default succeeded with a read verdict, as paper-triage 0.3.0
# answers.

@dataclass
class Outcome:
    kind: str = "succeeded"          # succeeded, errored, expired, canceled
    stop_reason: str = "end_turn"    # refusal for a refused request
    text: Optional[str] = None       # the reply; None: a read verdict for the candidate


class FakeBatches:
    def __init__(self, client: "FakeClient") -> None:
        self.client = client

    def create(self, requests: List[Dict[str, Any]]) -> Any:
        self.client.maybe_fail("create")
        bid = f"msgbatch_{len(self.client.created) + 1:03d}"
        self.client.created.append((bid, requests))
        self.client.polls[bid] = 0
        return SimpleNamespace(id=bid, processing_status="in_progress")

    def retrieve(self, batch_id: str) -> Any:
        self.client.polls[batch_id] = self.client.polls.get(batch_id, 0) + 1
        ended = self.client.polls[batch_id] > self.client.polls_before_end
        return SimpleNamespace(id=batch_id, processing_status="ended" if ended else "in_progress")

    def results(self, batch_id: str) -> List[Any]:
        requests = dict(self.client.created)[batch_id] if batch_id in dict(self.client.created) else \
            self.client.known[batch_id]
        out = []
        for req in reversed(requests):        # out of order on purpose
            cid = int(req["custom_id"][1:])
            # The model answers with the id its message gave it (an alias), never the custom_id.
            content = req["params"]["messages"][0]["content"]
            marker = "candidates.jsonl line:\n"
            alias = json.loads(content.split(marker, 1)[1].split("\n", 1)[0])["cand_id"] if marker in content else cid
            o = self.client.outcomes.get(cid, Outcome())
            if o.kind != "succeeded":
                err = SimpleNamespace(type="error", error=SimpleNamespace(type="overloaded_error"))
                out.append(SimpleNamespace(custom_id=req["custom_id"],
                                           result=SimpleNamespace(type=o.kind, error=err)))
                continue
            # The model can only answer a verdict the request's own output schema allows: the first of its enum.
            verdict = req["params"]["output_config"]["format"]["schema"]["properties"]["verdict"]["enum"][0]
            text = _realiased(o.text, {cid: alias}).rstrip("\n") if o.text is not None else json.dumps(
                {"cand_id": alias, "verdict": verdict, "reason": "near method", "hubs": [HUBS[1][0]]})
            write, read = self.client.cache_for(len(out))
            # Requests ask for the 1-hour cache, so the API reports every write under ephemeral_1h; with
            # split=False the usage carries no cache_creation breakdown, as an answer that does not split it.
            split = SimpleNamespace(ephemeral_5m_input_tokens=0, ephemeral_1h_input_tokens=write) \
                if self.client.split else None
            msg = SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=o.stop_reason,
                                  usage=SimpleNamespace(input_tokens=200, cache_creation_input_tokens=write,
                                                        cache_creation=split,
                                                        cache_read_input_tokens=read, output_tokens=150))
            out.append(SimpleNamespace(custom_id=req["custom_id"], result=SimpleNamespace(type="succeeded",
                                                                                          message=msg)))
        return out


class FakeMessages:
    def __init__(self, client: "FakeClient") -> None:
        self.client = client
        self.batches = FakeBatches(client)

    def count_tokens(self, **params: Any) -> Any:
        self.client.counted.append(params)
        self.client.maybe_fail("count_tokens")
        system = params.get("system")
        if system:
            return SimpleNamespace(input_tokens=self.client.system_tokens)
        return SimpleNamespace(input_tokens=len(params["messages"][0]["content"]) // 4)


class FakeStatusError(Exception):
    """Shaped like anthropic.APIStatusError: a status_code; its message carries the key, as a careless SDK
    message might, so the tests can check it never reaches output, logs or rows."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"Error code: {status_code} - invalid x-api-key {API_KEY}")
        self.status_code = status_code


class FakeClient:
    """`cache` sets each result's usage: "hit" (the default: 4000 read from cache), "none" (no cache at all) or
    "first_writes" (the first result writes 4000, the rest read it). `fail` = (call, status): that call raises a
    status error, counted in `failures`. `split` False leaves out the usage's cache_creation breakdown."""

    def __init__(self, outcomes: Optional[Dict[int, Outcome]] = None, polls_before_end: int = 1,
                 system_tokens: int = 4000, cache: str = "hit", fail: Optional[tuple] = None,
                 write_tokens: int = 4000, split: bool = True) -> None:
        self.cache, self.fail, self.failures = cache, fail, 0
        self.split = split
        self.write_tokens = write_tokens
        self.outcomes = outcomes or {}
        self.polls_before_end = polls_before_end
        self.system_tokens = system_tokens
        self.created: List[Any] = []
        self.counted: List[Dict[str, Any]] = []
        self.polls: Dict[str, int] = {}
        self.known: Dict[str, List[Dict[str, Any]]] = {}    # batches made by an earlier client (resume)
        self.messages = FakeMessages(self)

    def cache_for(self, index: int) -> tuple:
        """(cache writes, cache reads) of the index-th result."""
        if self.cache == "none":
            return 0, 0
        if self.cache == "first_writes":
            return (self.write_tokens, 0) if index == 0 else (0, 4000)
        return 0, 4000

    def maybe_fail(self, call: str) -> None:
        if self.fail and self.fail[0] == call:
            self.failures += 1
            raise FakeStatusError(self.fail[1])


def give_options(monkeypatch: Any, options: Callable[[int], Sequence[str]] = lambda cid: [h[0] for h in HUBS]) -> None:
    """Every candidate gets the hub options `options(cand_id)` and no examples, without embedding anything.
    The real ranking is tested on its own (test_triage_inputs)."""
    from zotwise.discovery.triage import examples as ex

    def for_rows(self: Any, rows: Sequence[Any]) -> Dict[int, Any]:
        return {int(r["cand_id"]): ([], list(options(int(r["cand_id"])))) for r in rows}
    monkeypatch.setattr(ex.Examples, "for_rows", for_rows)
