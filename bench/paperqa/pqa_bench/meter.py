"""Every model call of an attempt, gated by the attempt's dollar limit and priced as it returns.

All of PaperQA2's model calls (the agent's tool choice, each evidence summary, the answer) end in
`litellm.acompletion`, through LiteLLM's router. The meter replaces that one function for the process:
- before a request it prices the worst case (the prompt as counted, at the cache-write rate, plus max_tokens of
  output) and sends nothing when that, with what is already spent or in flight, would pass the limit; from then
  on every request is refused the same way and the attempt is marked `stopped: cap`;
- after it, it prices the usage the reply reports, with zotwise's rates, and keeps the record: role, model,
  tokens, cost, finish reason, and what was sent for effort and sampling.
A wrapper rather than a LiteLLM logging callback: callbacks run after the call returns, in the background, so a
cap check made from them could read a spend that is already out of date.
"""

import contextvars
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

import litellm
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

from .job import Job
from .pricing import usd
from .settings import ROLE_ID_PREFIX

REFUSED = ("content_filter",)   # LiteLLM maps Anthropic's `refusal` stop reason to this finish reason
SENT_KEYS = ("model", "temperature", "top_p", "top_k", "thinking", "output_config", "max_tokens", "tool_choice")


class CapReached(Exception):
    """The attempt's dollar limit would be passed by the next request; it is not sent."""


@dataclass
class Call:
    role: str
    model: str
    started: float
    seconds: float = 0.0
    usage: Dict[str, int] = field(default_factory=dict)
    usd: float = 0.0
    finish_reason: Optional[str] = None
    refused: bool = False
    error: Optional[str] = None
    sent: Dict[str, Any] = field(default_factory=dict)


def usage_of(response: Any) -> Dict[str, int]:
    """Anthropic's own token counts from a LiteLLM response. LiteLLM folds cache reads and writes into
    `prompt_tokens`, so uncached input is what remains after taking them out."""
    u = getattr(response, "usage", None)
    if u is None:
        return {}
    read = int(getattr(u, "cache_read_input_tokens", 0) or 0)
    written = int(getattr(u, "cache_creation_input_tokens", 0) or 0)
    out = {"input_tokens": max(0, int(u.prompt_tokens or 0) - read - written), "cache_read_input_tokens": read,
           "cache_creation_input_tokens": written, "output_tokens": int(u.completion_tokens or 0)}
    details = getattr(u, "cache_creation_token_details", None)
    for src, dst in (("ephemeral_5m_input_tokens", "cache_creation_5m_input_tokens"),
                     ("ephemeral_1h_input_tokens", "cache_creation_1h_input_tokens")):
        value = getattr(details, src, None) if details is not None else None
        if value:
            out[dst] = int(value)
    return out


_current: contextvars.ContextVar[Optional[Call]] = contextvars.ContextVar("pqa_call", default=None)


class Meter:
    """One attempt's ledger. `install()` puts it in front of LiteLLM for the process."""

    def __init__(self, job: Job, clock: Callable[[], float] = time.monotonic):
        self.job = job
        self.limit = job.usd_limit
        self.calls: List[Call] = []
        self.in_flight = 0.0
        self.stopped: Optional[str] = None
        self.clock = clock
        self._real: Callable[..., Any] = litellm.acompletion

    @property
    def spent(self) -> float:
        return sum(c.usd for c in self.calls)

    def worst_case(self, model: str, kwargs: Dict[str, Any]) -> float:
        rates = self.job.rates[model]
        try:
            prompt = litellm.token_counter(model=bare_model(kwargs.get("model", "")),
                                           messages=kwargs.get("messages") or [], tools=kwargs.get("tools"))
        # A count that fails must not let a request through unpriced: a generous character estimate instead.
        except Exception:  # noqa: BLE001
            prompt = sum(len(str(m)) for m in kwargs.get("messages") or []) // 2
        return prompt * max(rates.input, rates.write_5m) + int(kwargs.get("max_tokens") or 0) * rates.output

    async def acompletion(self, *args: Any, **kwargs: Any) -> Any:
        role = role_of(kwargs)
        model = bare_model(str(kwargs.get("model", "")))
        if self.stopped:
            raise CapReached(self.stopped)
        if model not in self.job.rates:
            self.stopped = f"no price for {model}"
            raise CapReached(self.stopped)
        ceiling = self.worst_case(model, kwargs)
        if self.spent + self.in_flight + ceiling > self.limit:
            self.stopped = (f"cap: ${self.spent:.2f} spent and ${self.in_flight:.2f} in flight, next request up "
                            f"to ${ceiling:.2f}, limit ${self.limit:.2f}")
            raise CapReached(self.stopped)
        call = Call(role=role, model=model, started=self.clock())
        self.calls.append(call)
        self.in_flight += ceiling
        token = _current.set(call)
        try:
            response = await self._real(*args, **kwargs)
        except Exception as exc:
            call.error = f"{type(exc).__name__}: {str(exc)[:300]}"
            # A refusal LiteLLM raises (rather than returns) still counts as a refusal of this call.
            call.refused = isinstance(exc, litellm.ContentPolicyViolationError)
            raise
        finally:
            self.in_flight -= ceiling
            call.seconds = round(self.clock() - call.started, 2)
            _current.reset(token)
        call.usage = usage_of(response)
        call.usd = usd(self.job.rates[model], call.usage)
        choices = getattr(response, "choices", None) or []
        call.finish_reason = getattr(choices[0], "finish_reason", None) if choices else None
        call.refused = call.finish_reason in REFUSED
        if self.spent > self.limit and not self.stopped:
            self.stopped = f"cap: ${self.spent:.2f} spent, limit ${self.limit:.2f}"
        return response

    def install(self) -> None:
        litellm.acompletion = self.acompletion
        _record_sent()

    def records(self) -> List[Dict[str, Any]]:
        return [vars(c) | {"usd": round(c.usd, 6)} for c in self.calls]


def role_of(kwargs: Dict[str, Any]) -> str:
    """The role from the deployment id the router passes on (`pqa-agent`, `pqa-answer`, `pqa-summary`)."""
    info = kwargs.get("model_info") or (kwargs.get("metadata") or {}).get("model_info") or {}
    ident = str(info.get("id") or "")
    return ident[len(ROLE_ID_PREFIX):] if ident.startswith(ROLE_ID_PREFIX) else "unknown"


def bare_model(model: str) -> str:
    """`anthropic/claude-opus-5-5` -> `claude-opus-5-5`."""
    return model.split("/", 1)[1] if model.startswith("anthropic/") else model


def _record_sent() -> None:
    """Keeps, on the call being made, the request body's effort and sampling fields exactly as LiteLLM posts
    them (never the messages)."""
    real_post = AsyncHTTPHandler.post

    async def post(self: Any, url: str, data: Any = None, json: Any = None, *args: Any, **kwargs: Any) -> Any:
        call = _current.get()
        if call is not None:
            body = json if isinstance(json, dict) else _loads(data)
            if isinstance(body, dict):
                call.sent = {k: body[k] for k in SENT_KEYS if k in body}
        return await real_post(self, url, data, json, *args, **kwargs)

    AsyncHTTPHandler.post = post  # type: ignore[method-assign]


def _loads(data: Any) -> Any:
    import json as _json
    try:
        return _json.loads(data) if isinstance(data, (str, bytes)) else None
    except ValueError:
        return None
