"""What the PaperQA2 benchmark's commands share: its settings, folders, and how the runner is started.

The settings live here as constants, not config keys: the benchmark is a one-off comparison, and every run of it
must use the same ones. The runner is PaperQA2 in its own environment (`bench/paperqa/`), started as a
subprocess with a job file, so zotwise's own packages never meet PaperQA2's pins.
"""

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from ...config import REPO_ROOT, Config
from ...discovery.triage import prices
from ...related.embeddings import CANDIDATES

BENCH_DIR = REPO_ROOT / "bench" / "paperqa"
RUNNER_MODULE = "pqa_bench"

# The models and effort ask-library ran on, so the comparison is between the tools, not the models.
MODEL = "claude-opus-5-5"
EFFORT = "high"
# A question a model refuses is asked again, whole, on this model and effort for every role.
FALLBACK = "claude-opus-5:high"
EFFORTS = ("low", "medium", "high")
# PaperQA2's answer settings, set to the values the comparison was planned with; the rest are PaperQA2's own.
ANSWER_SETTINGS: Dict[str, Any] = {"evidence_k": 10, "answer_max_sources": 5, "max_timesteps": 18}
# How the PDFs are cut into chunks: PaperQA2's defaults, written out because the index depends on them.
INDEX_SETTINGS: Dict[str, Any] = {"chunk_chars": 5000, "overlap": 250, "multimodal": "off",
                                  "use_doc_details": False, "index_concurrency": 5}
# max_tokens per request by role. The answer and the summaries think (adaptive thinking at high effort), so they
# get room for it; the agent only picks a tool. Cost is charged on tokens used, so these only bound the worst
# case the cap check assumes before each request.
MAX_TOKENS: Dict[str, int] = {"agent": 4096, "answer": 32000, "summary": 16000}
ROLES = ("agent", "answer", "summary")

# The local embedding model, at the revision the related-papers code pins: nothing goes to an embedding API.
EMBEDDING_MODEL = "BAAI/bge-base-en-v1.5"
EMBEDDING_REVISION = CANDIDATES[EMBEDDING_MODEL].revision

# Hosts the runner's environment must never be able to reach with a key: no OpenAI key is passed on, so a model
# default missed in the settings fails instead of sending text elsewhere.
DROPPED_ENV = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AZURE_API_KEY", "GEMINI_API_KEY", "COHERE_API_KEY")


class BenchError(Exception):
    """A benchmark command refuses: a missing index, a changed settings hash, a missing embedding model."""


def home(cfg: Config) -> Path:
    """`data/ask_eval/paperqa/`: the index, the PDFs it reads, the manifest and the spend ledger."""
    return cfg.data_dir / "ask_eval" / "paperqa"


def paper_dir(cfg: Config) -> Path:
    return home(cfg) / "papers"


def index_dir(cfg: Config) -> Path:
    return home(cfg) / "index"


def manifest_path(cfg: Config) -> Path:
    return home(cfg) / "manifest.csv"


def index_record_path(cfg: Config) -> Path:
    return home(cfg) / "index.json"


def pinned_paperqa() -> str:
    """The PaperQA2 requirement line of the bench environment, as pinned in its pyproject."""
    text = (BENCH_DIR / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'"(paper-qa[^"]*)"', text)
    return m.group(1) if m else "paper-qa (unpinned)"


def settings_hash() -> str:
    """What the index depends on: chunking, parsing, the embedding model and revision, and the PaperQA2 pin.
    A run refuses an index built under another hash; the models are not in it, since the index uses none."""
    body = {"index": INDEX_SETTINGS, "embedding": [EMBEDDING_MODEL, EMBEDDING_REVISION], "paperqa": pinned_paperqa()}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def embedding_snapshot() -> Optional[Path]:
    """The cached model folder at the pinned revision, or None when it has not been downloaded."""
    hub = Path(os.environ.get("HF_HUB_CACHE") or Path(os.environ.get("HF_HOME") or
                                                       Path.home() / ".cache" / "huggingface") / "hub")
    folder = hub / ("models--" + EMBEDDING_MODEL.replace("/", "--")) / "snapshots" / EMBEDDING_REVISION
    return folder if (folder / "config.json").exists() else None


@dataclass(frozen=True)
class ModelChoice:
    """A model and effort for every role of one attempt."""

    model: str
    summary_model: str
    effort: str

    def models(self) -> Dict[str, str]:
        return {"agent": self.model, "answer": self.model, "summary": self.summary_model}

    def label(self) -> str:
        same = self.model == self.summary_model
        return f"{self.model}{'' if same else ' (summaries ' + self.summary_model + ')'}, effort {self.effort}"


def parse_choice(text: str) -> ModelChoice:
    """`claude-opus-5:high` or `claude-opus-5` (effort high) as one model for every role.

    Raises:
        BenchError: For an unpriced model or an unknown effort.
    """
    model, _, effort = text.partition(":")
    effort = effort or EFFORT
    check_model(model)
    if effort not in EFFORTS:
        raise BenchError(f"effort {effort!r}: use one of {', '.join(EFFORTS)}")
    return ModelChoice(model, model, effort)


def check_model(model: str) -> None:
    if model not in prices.PRICES:
        raise BenchError(f"no price for {model!r}; known: {', '.join(prices.PRICES)}")


def rates(model: str) -> Dict[str, float]:
    """Dollars per token at full list price, the Batch API discount not applied: these are Messages API calls."""
    p = prices.price_for(model)
    per = 1 / 1_000_000
    return {"input": p.input * per, "output": p.output * per, "cache_read": p.cache_read * per,
            "write_5m": p.input * prices.CACHE_WRITE_MULTIPLIER * per,
            "write_1h": p.input * prices.CACHE_WRITE_MULTIPLIER_1H * per}


def base_job(cfg: Config, action: str, out: Path, index_name: str, embedding: Path) -> Dict[str, Any]:
    return {"action": action, "out": str(out), "paper_dir": str(paper_dir(cfg)), "index_dir": str(index_dir(cfg)),
            "index_name": index_name, "manifest": str(manifest_path(cfg)), "embedding_path": str(embedding),
            "settings": {**ANSWER_SETTINGS, **{k: v for k, v in INDEX_SETTINGS.items()
                                                if k in ("chunk_chars", "overlap", "index_concurrency")}}}


def model_job(choice: ModelChoice, effort_by_role: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    models = choice.models()
    return {"models": models, "effort": dict(effort_by_role or {r: choice.effort for r in ROLES}),
            "max_tokens": dict(MAX_TOKENS), "rates": {m: rates(m) for m in sorted(set(models.values()))}}


def runner_env(api_key: Optional[str] = None, base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """The subprocess environment: the parent's, without any provider key, with the Anthropic key when given and
    PaperQA2's home inside the bench folder of data/ (its default is the home folder)."""
    # VIRTUAL_ENV names zotwise's own environment; uv would warn that the bench project has another.
    env = {k: v for k, v in (base if base is not None else os.environ).items()
           if k not in DROPPED_ENV and k != "VIRTUAL_ENV"}
    if api_key is not None:
        env["ANTHROPIC_API_KEY"] = api_key
    return env


Runner = Any   # subprocess.run or a test fake with the same signature


def start_runner(cfg: Config, job: Dict[str, Any], job_file: Path, env: Dict[str, str],
                 run: Runner = subprocess.run) -> int:
    """Writes the job (never the key: it is in `env` only) and runs the runner to its end. The runner's own
    output goes to the terminal's stderr; its result is the job's `out` file."""
    job_file.write_text(json.dumps(job, indent=2) + "\n", encoding="utf-8")
    env = {**env, "PQA_HOME": str(home(cfg))}
    done = run(["uv", "run", "--project", str(BENCH_DIR), "python", "-m", RUNNER_MODULE, str(job_file)],
               cwd=str(BENCH_DIR), env=env, check=False)
    return int(done.returncode)


def read_result(path: Path) -> Dict[str, Any]:
    """The runner's result file; empty when it wrote none (it crashed before the end)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
