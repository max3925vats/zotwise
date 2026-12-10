"""PaperQA2 settings from a job: every model set explicitly, no sampling parameter, no metadata lookups.

Three things here are not PaperQA2's defaults, each for a reason the request would otherwise fail or cost more:
- No `temperature` anywhere. PaperQA2's default model config sends `temperature = 0.0`, which Opus 5.5 rejects;
  LiteLLM's `drop_params` does not remove it (temperature counts as supported), so the configs are built here
  without it.
- The two models are registered with LiteLLM. This LiteLLM release does not know them, so it would refuse
  `reasoning_effort`; registered as adaptive-thinking models, `reasoning_effort` becomes `thinking: adaptive`
  plus `output_config.effort`, the only thinking setting they accept.
- The agent gets `output_config.effort` and no thinking. Its calls force a tool (`tool_choice: any`), which the
  API refuses together with thinking; effort alone is still sent.
"""

import csv
from pathlib import Path
from typing import Any, Dict, FrozenSet

import litellm
from paperqa.settings import (AgentSettings, AnswerSettings, IndexSettings, MultimodalOptions, ParsingSettings,
                              Settings)

from .job import ROLES, Job

PROVIDER = "anthropic/"
ROLE_ID_PREFIX = "pqa-"
# What LiteLLM needs to treat a model as an adaptive-thinking Claude model with effort levels. The cost fields
# are zero on purpose: cost is priced by zotwise's own table, never by LiteLLM's.
MODEL_ENTRY: Dict[str, Any] = {
    "litellm_provider": "anthropic", "mode": "chat", "max_input_tokens": 1_000_000, "max_output_tokens": 128_000,
    "max_tokens": 128_000, "input_cost_per_token": 0.0, "output_cost_per_token": 0.0,
    "supports_function_calling": True, "supports_tool_choice": True, "supports_prompt_caching": True,
    "supports_reasoning": True, "supports_adaptive_thinking": True, "supports_low_reasoning_effort": True,
    "supports_medium_reasoning_effort": True, "supports_high_reasoning_effort": True,
}
# Seconds per request: an answer at high effort can take minutes, and LiteLLM's default would cut it off.
TIMEOUT = 600
# Retries of a transient failure (overload, rate limit, connection). Each retry passes through the meter, so it
# is priced and capped like any other request.
RETRIES = 2


def register_models(models: Any) -> None:
    """Teaches LiteLLM the job's models (see the module docstring)."""
    litellm.register_model({m: dict(MODEL_ENTRY) for m in sorted(set(models))})


def effort_params(role: str, effort: str) -> Dict[str, Any]:
    """The request parameters that carry effort for one role."""
    if role == "agent":
        return {"output_config": {"effort": effort}}
    return {"reasoning_effort": effort}


def model_config(job: Job, role: str) -> Dict[str, Any]:
    """One role's LiteLLM router config: one deployment, no temperature, the role named in the deployment's id
    (the router passes it on with every call, as `model_info`) so the meter can tell an evidence summary from an
    answer when both use the same model."""
    name = PROVIDER + job.models[role]
    params: Dict[str, Any] = {"model": name, "max_tokens": job.max_tokens[role], "timeout": TIMEOUT,
                              **effort_params(role, job.effort[role])}
    if role != "agent":
        # PaperQA2's own default: cache the system prompt, which repeats across a question's summary calls.
        params["cache_control_injection_points"] = [{"location": "message", "role": "system"}]
    return {"name": name, "model_list": [{"model_name": name, "litellm_params": params,
                                           "model_info": {"id": ROLE_ID_PREFIX + role}}],
            "router_kwargs": {"num_retries": RETRIES}}


def manifest_names(path: Path) -> FrozenSet[str]:
    """The file names the manifest lists; empty when there is no manifest (a request probe needs none)."""
    try:
        with path.open(encoding="utf-8", newline="") as fh:
            return frozenset(r["file_location"] for r in csv.DictReader(fh) if r.get("file_location"))
    except FileNotFoundError:
        return frozenset()


def build_settings(job: Job) -> Settings:
    """The full settings for an index build or a question. An index build sets the models too, so a missed
    model default can only ever point at these."""
    s = job.settings
    parsing = ParsingSettings(
        use_doc_details=False,                 # no Crossref, Semantic Scholar or other metadata lookups
        multimodal=MultimodalOptions.OFF,      # text only: no picture is ever described by a model
        reader_config={"chunk_chars": int(s["chunk_chars"]), "overlap": int(s["overlap"])},
        enrichment_llm=PROVIDER + job.models.get("answer", "unused"),
    )
    listed = manifest_names(job.manifest)
    index = IndexSettings(name=job.index_name, paper_directory=str(job.paper_dir),
                          index_directory=str(job.index_dir), manifest_file=str(job.manifest),
                          use_absolute_paper_directory=False, recurse_subdirectories=False,
                          concurrency=int(s.get("index_concurrency", 5)),
                          # Only the papers the manifest lists: a PDF left in the folder by an earlier corpus
                          # build is never indexed.
                          files_filter=lambda f: f.name in listed)
    configs = {r: model_config(job, r) for r in ROLES} if job.models else {}
    agent = AgentSettings(index=index, max_timesteps=int(s["max_timesteps"]),
                          **({"agent_llm": configs["agent"]["name"], "agent_llm_config": configs["agent"]}
                             if configs else {}))
    answer = AnswerSettings(evidence_k=int(s["evidence_k"]), answer_max_sources=int(s["answer_max_sources"]))
    kwargs: Dict[str, Any] = {}
    if configs:
        kwargs = {"llm": configs["answer"]["name"], "llm_config": configs["answer"],
                  "summary_llm": configs["summary"]["name"], "summary_llm_config": configs["summary"]}
    return Settings(embedding=f"hybrid-st-{job.embedding_path}", parsing=parsing, agent=agent, answer=answer,
                    **kwargs)
