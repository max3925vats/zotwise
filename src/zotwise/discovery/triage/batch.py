"""The Batch API route: one Message Batches request per candidate.

System prompt: the pinned skill's text alone, one block with `cache_control` on the 1-hour cache (a
batch can take longer than 5 minutes to work through), byte-identical for every request
of a run (nothing per candidate, no dates or ids) so requests after the first read it from cache. User message:
the runner's fixed preamble, the candidate's `candidates.jsonl` line, then the `hubs.tsv` lines of its hub
options (inputs.api_message). The reply is
fixed by `output_config.format` to one output object; `output_config.effort` is the configured effort;
`max_tokens` 2,000; no `thinking` parameter (adaptive is the default on these models).

Before submitting, tokens are counted with `messages.count_tokens` (one call for the system prompt, one per 50
user messages) and priced with prices.py at batch rates, assuming no cache hits: the worst case, every request
writing the system prompt to the 1-hour cache (2 times input). Two figures: the expected cost
(800 output tokens each) and the ceiling (every reply at max_tokens). The run never commits more than `api_usd_cap_per_run` by the ceiling: when all of it does not fit,
the highest-scoring candidates that fit go and the rest stay due; when none fits, nothing is submitted.

After submitting, the batch id is stored (store.triage_batches) and polled every api_batch_poll_minutes for up to api_batch_max_wait_hours;
a run stopped before the end resumes it by id. Results are keyed by `custom_id` (`c<cand_id>`), never by order.
A request that errored, expired, was canceled or ended in `stop_reason == "refusal"` counts as a failed attempt
for that candidate. Each result's usage is kept per candidate and summed into the round's CacheStats.

The API key is read from the macOS Keychain (apikey.py) into memory only; it is passed to the client and never
printed, logged, stored or put in a URL. Every API call goes through apikey.guarded: a 401 or 403 stops the
route with one line and is not retried. `anthropic` is imported only here, only when the route runs, so the
test suite runs without it.
"""

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ...run_keys import DEFAULT_API_BATCH_MAX_WAIT_HOURS
from .apikey import KEYCHAIN_SERVICE, KeyFailure, guarded, keychain_key
from .inputs import OUTPUT_SCHEMA
from .prices import CACHE_WRITE_MULTIPLIER_1H, cost
from .store import CacheStats, Usage
from .validate import Checked, Options, check_reply

__all__ = ["KEYCHAIN_SERVICE", "ApiUnavailable", "ApiResult", "BatchRoute", "Estimate", "KeyFailure",
           "default_client", "keychain_key", "message_usage", "wait_ended"]
MAX_TOKENS = 2000
EXPECTED_OUTPUT_TOKENS = 800
DEFAULT_POLL_MINUTES = 5      # api_batch_poll_minutes when no config is at hand
# api_batch_max_wait_hours when no config is at hand, the same default as every other Batch API wait.
DEFAULT_MAX_WAIT_HOURS = DEFAULT_API_BATCH_MAX_WAIT_HOURS
COUNT_CHUNK = 50


class ApiUnavailable(Exception):
    """The `anthropic` package is not installed. (Key problems are apikey.KeyFailure.)"""


def default_client(key_reader: Callable[[], str] = keychain_key) -> Any:
    try:
        import anthropic  # noqa: PLC0415  (imported lazily: needed only on this route)
    except ImportError:
        raise ApiUnavailable("the `anthropic` package is not installed: run `uv add anthropic`") from None
    return anthropic.Anthropic(api_key=key_reader())


def custom_id(cand_id: int) -> str:
    return f"c{cand_id}"


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def message_usage(message: Any) -> Dict[str, Any]:
    """A message's usage as prices.py reads it, with cache writes split by cache when the API splits them.
    Shared with the experiment API route."""
    raw = _get(message, "usage")
    usage = {k: _get(raw, k) for k in ("input_tokens", "cache_creation_input_tokens",
                                       "cache_read_input_tokens", "output_tokens")}
    split = _get(raw, "cache_creation")
    if split is not None:
        # Writes by cache, priced each at its own rate (prices.py).
        usage["cache_creation_5m_input_tokens"] = _get(split, "ephemeral_5m_input_tokens")
        usage["cache_creation_1h_input_tokens"] = _get(split, "ephemeral_1h_input_tokens")
    return usage


def wait_ended(client: Any, batch_id: str, sleep: Callable[[float], None], clock: Callable[[], float],
               max_wait: float = DEFAULT_MAX_WAIT_HOURS * 3600, poll_minutes: int = DEFAULT_POLL_MINUTES) -> bool:
    """Polls every `poll_minutes` (api_batch_poll_minutes) until the batch has ended (True) or `max_wait` seconds
    pass (False)."""
    start = clock()
    while True:
        if _get(guarded(client.messages.batches.retrieve, batch_id), "processing_status") == "ended":
            return True
        if clock() - start >= max_wait:
            return False
        sleep(poll_minutes * 60)


@dataclass(frozen=True)
class Estimate:
    requests: int
    system_tokens: int
    user_tokens: int
    expected_usd: float
    ceiling_usd: float

    def line(self, model: str) -> str:
        return (f"Batch API estimate ({model}, batch prices): {self.requests} requests, input "
                f"{self.requests * self.system_tokens + self.user_tokens} tokens (system prompt {self.system_tokens}"
                f" each); expected ${self.expected_usd:.2f}, at most ${self.ceiling_usd:.2f}; assumes no cache "
                "hits (worst case: every request writes the system prompt to cache)")


@dataclass
class ApiResult:
    checked: Checked = field(default_factory=Checked)
    usage: Usage = field(default_factory=Usage)
    per_cand: Dict[int, Usage] = field(default_factory=dict)             # cand_id -> its request's usage
    cache: CacheStats = field(default_factory=CacheStats)
    failed: Dict[int, str] = field(default_factory=dict)                 # cand_id -> why
    ended: bool = True


class BatchRoute:
    """The route over one client (the real `anthropic.Anthropic` or a fake with the same surface)."""

    def __init__(self, client: Any, sleep: Optional[Callable[[float], None]] = None,
                 clock: Optional[Callable[[], float]] = None, poll_minutes: int = DEFAULT_POLL_MINUTES,
                 max_wait_hours: float = DEFAULT_MAX_WAIT_HOURS) -> None:
        self.client = client
        self.poll_minutes = poll_minutes
        self.max_wait_hours = max_wait_hours    # api_batch_max_wait_hours: a stopped wait resumes by batch id
        self.sleep, self.clock = sleep or time.sleep, clock or time.monotonic
        self._user: List[float] = []      # per counted record, its share of the user tokens
        self._model, self._system_tokens = "", 0

    @staticmethod
    def system(skill_text: str) -> List[Dict[str, Any]]:
        """The cached prefix: the skill text alone, the same bytes for every request of a run."""
        return [{"type": "text", "text": f"{skill_text.strip()}\n",
                 "cache_control": {"type": "ephemeral", "ttl": "1h"}}]

    @staticmethod
    def params(model: str, effort: str, system: List[Dict[str, Any]], content: str,
               schema: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        schema = OUTPUT_SCHEMA if schema is None else schema
        return {"model": model, "max_tokens": MAX_TOKENS, "system": system,
                "messages": [{"role": "user", "content": content}],
                "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": schema}}}

    def estimate(self, model: str, system: List[Dict[str, Any]], messages: Sequence[Tuple[int, str]]) -> Estimate:
        """Counts tokens of (cand_id, user message) requests and prices them; then any prefix can be priced."""
        system_tokens = int(_get(guarded(self.client.messages.count_tokens,
                                         model=model, system=system, messages=[{"role": "user", "content": "."}]),
                                 "input_tokens"))
        self._user = []
        for start in range(0, len(messages), COUNT_CHUNK):
            chunk = [m for _, m in messages[start:start + COUNT_CHUNK]]
            n = int(_get(guarded(self.client.messages.count_tokens,
                                 model=model, messages=[{"role": "user", "content": "\n".join(chunk)}]),
                         "input_tokens"))
            # Spread the chunk's count over its messages by length, so a prefix can be priced.
            total = sum(len(m) for m in chunk) or 1
            self._user += [n * len(m) / total for m in chunk]
        self._model, self._system_tokens = model, system_tokens
        return self.prefix(len(messages))

    def prefix(self, n: int) -> Estimate:
        user = int(round(sum(self._user[:n])))
        s = self._system_tokens
        # No cache hits assumed: each request writes the system prompt to the 1-hour cache (2 times input).
        worst = {"input_tokens": user, "cache_creation_input_tokens": s * n}
        expected = cost(self._model, {**worst, "output_tokens": EXPECTED_OUTPUT_TOKENS * n},
                        write_multiplier=CACHE_WRITE_MULTIPLIER_1H)
        ceiling = cost(self._model, {**worst, "output_tokens": MAX_TOKENS * n}, write_multiplier=CACHE_WRITE_MULTIPLIER_1H)
        return Estimate(n, s, user, expected, ceiling)

    def fit(self, allowance: float, n: int) -> int:
        """How many of the first `n` counted records fit under `allowance` dollars by the ceiling."""
        k = n
        while k > 0 and self.prefix(k).ceiling_usd > allowance:
            k -= 1
        return k

    def submit(self, model: str, effort: str, system: List[Dict[str, Any]], messages: Sequence[Tuple[int, str]],
               schema: Optional[Dict[str, Any]] = None) -> str:
        requests = [{"custom_id": custom_id(cid), "params": self.params(model, effort, system, content, schema)}
                    for cid, content in messages]
        return str(_get(guarded(self.client.messages.batches.create, requests=requests), "id"))

    def wait(self, batch_id: str, max_wait: Optional[float] = None) -> bool:
        """Polls until the batch has ended (True) or `max_wait` seconds (default api_batch_max_wait_hours) pass
        (False)."""
        return wait_ended(self.client, batch_id, self.sleep, self.clock,
                          self.max_wait_hours * 3600 if max_wait is None else max_wait, self.poll_minutes)

    def collect(self, batch_id: str, cand_ids: Sequence[int], options: Options,
                aliases: Optional[Mapping[int, int]] = None, *, verdicts: Sequence[str]) -> ApiResult:
        """Every result of an ended batch, by custom_id. A candidate without a result counts as failed. With
        `aliases` (alias -> cand_id, the batch's stored map), each reply must carry its own request's alias.
        `verdicts` are those of the skill version the batch was sent under, the ones its output schema allowed."""
        out = ApiResult()
        alias_of = {c: a for a, c in (aliases or {}).items()}
        wanted = {custom_id(c): c for c in cand_ids}
        seen = set()
        for item in guarded(self.client.messages.batches.results, batch_id):
            cid = wanted.get(str(_get(item, "custom_id")))
            if cid is None or cid in seen:
                continue
            seen.add(cid)
            result = _get(item, "result")
            kind = _get(result, "type")
            if kind != "succeeded":
                error = _get(_get(result, "error"), "error") or _get(result, "error")
                detail = _get(error, "type")
                out.failed[cid] = kind if not detail or kind != "errored" else f"errored ({detail})"
                continue
            message = _get(result, "message")
            usage = message_usage(message)
            one = Usage()
            one.add(usage)
            out.usage.add(usage)
            out.cache.add(one)
            out.per_cand[cid] = one
            if _get(message, "stop_reason") == "refusal":
                out.failed[cid] = "refusal"
                continue
            text = "".join(_get(b, "text") or "" for b in (_get(message, "content") or [])
                           if _get(b, "type") == "text")
            if not check_reply(text, cid, options, out.checked, alias_of.get(cid) if aliases else None, verdicts):
                out.failed[cid] = "no valid reply"
        for cid in cand_ids:
            if cid not in seen:
                out.failed[cid] = "no result"
        out.checked.missing = sorted(out.failed)
        return out
