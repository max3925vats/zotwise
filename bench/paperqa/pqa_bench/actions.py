"""The runner's three actions: build the index, answer one question, and show a request body offline."""

import asyncio
import json
import time
from importlib import metadata
from typing import Any, Dict, List

from .job import ROLES, Job
from .meter import Meter, bare_model
from .settings import build_settings, register_models


def versions() -> Dict[str, str]:
    return {p: metadata.version(p) for p in ("paper-qa", "litellm", "fhlmi", "sentence-transformers")}


async def index(job: Job) -> Dict[str, Any]:
    """Builds (or reuses) the index over the job's paper folder. No model is called: the manifest gives every
    paper's citation, so PaperQA2 never asks a model to guess one, and metadata lookups are off."""
    from paperqa.agents.search import FAILED_DOCUMENT_ADD_ID, get_directory_index

    started = time.monotonic()
    settings = build_settings(job)
    search_index = await get_directory_index(settings=settings, build=True)
    files = await search_index.index_files
    failed = sorted(name for name, status in files.items() if status == FAILED_DOCUMENT_ADD_ID)
    return {"indexed": len(files) - len(failed), "failed": failed, "seconds": round(time.monotonic() - started, 1),
            "index_name": search_index.index_name, "versions": versions()}


def _context(c: Any, used: set) -> Dict[str, Any]:
    """One context; `used` when the answer cites it (PaperQA2 marks a cited context by its id in the raw answer)."""
    return {"name": c.text.name, "item_key": getattr(c.text.doc, "docname", None), "score": c.score,
            "summary": c.context, "used": c.id in used}


async def ask(job: Job) -> Dict[str, Any]:
    """One attempt at one question with the default agent. The meter is in front of every model call, so a
    request that would pass the dollar limit is never sent."""
    from paperqa import Docs
    from paperqa.agents.main import run_agent

    register_models(job.models[r] for r in ROLES)
    meter = Meter(job)
    meter.install()
    settings = build_settings(job)
    # The index is built by the index action only: a question must not touch the PDFs or re-scan the folder.
    settings.agent.rebuild_index = False
    tool_calls: List[Dict[str, Any]] = []

    async def on_action(action: Any, _state: Any) -> None:
        for tc in getattr(action, "tool_calls", []) or []:
            tool_calls.append({"tool": tc.function.name, "arguments": tc.function.arguments})

    started = time.monotonic()
    body: Dict[str, Any] = {"question": job.question, "versions": versions()}
    try:
        response = await run_agent(Docs(), str(job.question), settings, "ToolSelector",
                                   on_agent_action_callback=on_action)
        session = response.session
        used = set(session.used_contexts)
        body |= {"status": str(response.status), "answer": session.answer, "formatted_answer":
                 session.formatted_answer, "references": session.references,
                 "contexts": [_context(c, used) for c in session.contexts]}
    # Whatever PaperQA2 raises past its own handling ends this attempt; the calls made so far are still kept.
    except Exception as exc:  # noqa: BLE001
        body |= {"status": "error", "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
    body |= {"tool_calls": tool_calls, "calls": meter.records(), "stopped": meter.stopped,
             "usd": round(meter.spent, 6), "seconds": round(time.monotonic() - started, 1)}
    return body


async def probe(job: Job) -> Dict[str, Any]:
    """The request body LiteLLM builds for each role, captured before it would be posted: nothing leaves the
    machine. Shows that no sampling parameter is sent and how effort is."""
    import litellm
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    from .settings import model_config

    register_models(job.models[r] for r in ROLES)
    captured: Dict[str, Any] = {}

    class Captured(Exception):
        pass

    async def post(self: Any, url: str, data: Any = None, json_body: Any = None, *a: Any, **kw: Any) -> Any:
        body = kw.get("json", json_body)
        captured["body"] = body if isinstance(body, dict) else json.loads(data)
        raise Captured()

    AsyncHTTPHandler.post = post  # type: ignore[method-assign]
    out: Dict[str, Any] = {}
    tool = [{"type": "function", "function": {"name": "f", "description": "d",
                                              "parameters": {"type": "object", "properties": {}}}}]
    for role in ROLES:
        params = dict(model_config(job, role)["model_list"][0]["litellm_params"])
        params.pop("metadata", None)
        extra = {"tools": tool, "tool_choice": "required"} if role == "agent" else {}
        captured.clear()
        try:
            await litellm.acompletion(api_key="not-a-key", messages=[{"role": "system", "content": "s"},
                                                                    {"role": "user", "content": "q"}],
                                      **params, **extra)
        # LiteLLM wraps the capture's exception in its own; a failure with no body captured is the finding: the
        # request could not even be built.
        except Exception as exc:  # noqa: BLE001
            if "body" not in captured:
                out[role] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
                continue
        body = captured.get("body") or {}
        out[role] = {"model": bare_model(str(body.get("model"))),
                     **{k: body[k] for k in ("temperature", "top_p", "top_k", "thinking", "output_config",
                                             "max_tokens", "tool_choice") if k in body}}
    return {"requests": out, "versions": versions()}


def run(job: Job) -> Dict[str, Any]:
    action = {"index": index, "ask": ask, "probe": probe}[job.action]
    return asyncio.run(action(job))
