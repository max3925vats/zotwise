"""The job file zotwise writes and the runner reads, with the one place its fields are checked."""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

ACTIONS = ("index", "ask", "probe")
ROLES = ("agent", "answer", "summary")


class JobError(Exception):
    """The job file is missing a field or names an unknown action."""


@dataclass(frozen=True)
class Rates:
    """US dollars per token for one model, at full list price (no Batch API discount)."""

    input: float
    output: float
    cache_read: float
    write_5m: float
    write_1h: float


@dataclass(frozen=True)
class Job:
    action: str
    out: Path
    paper_dir: Path
    index_dir: Path
    index_name: str
    manifest: Path
    embedding_path: str
    settings: Dict[str, Any]
    models: Dict[str, str] = field(default_factory=dict)        # role -> model id, such as claude-opus-5-5
    effort: Dict[str, str] = field(default_factory=dict)        # role -> effort level
    max_tokens: Dict[str, int] = field(default_factory=dict)    # role -> max_tokens per request
    rates: Dict[str, Rates] = field(default_factory=dict)       # model id -> rates
    usd_limit: float = 0.0
    question: Optional[str] = None


def _need(raw: Dict[str, Any], key: str) -> Any:
    if key not in raw:
        raise JobError(f"job file has no {key!r}")
    return raw[key]


def load_job(path: Path) -> Job:
    """The job at `path`.

    Raises:
        JobError: When the file cannot be read or lacks a field its action needs.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise JobError(f"job file {path} unreadable: {exc}") from None
    action = _need(raw, "action")
    if action not in ACTIONS:
        raise JobError(f"unknown action {action!r}; known: {', '.join(ACTIONS)}")
    job = Job(action=action, out=Path(_need(raw, "out")), paper_dir=Path(_need(raw, "paper_dir")),
              index_dir=Path(_need(raw, "index_dir")), index_name=str(_need(raw, "index_name")),
              manifest=Path(_need(raw, "manifest")), embedding_path=str(_need(raw, "embedding_path")),
              settings=dict(_need(raw, "settings")), models=dict(raw.get("models") or {}),
              effort=dict(raw.get("effort") or {}), max_tokens={k: int(v) for k, v in
                                                                (raw.get("max_tokens") or {}).items()},
              rates={m: Rates(**r) for m, r in (raw.get("rates") or {}).items()},
              usd_limit=float(raw.get("usd_limit") or 0.0), question=raw.get("question"))
    if action in ("ask", "probe"):
        missing = [r for r in ROLES if r not in job.models or r not in job.effort or r not in job.max_tokens]
        if missing:
            raise JobError(f"job file lacks model, effort or max_tokens for {', '.join(missing)}")
    if action == "ask":
        if not job.question:
            raise JobError("job file has no question")
        unpriced = sorted({job.models[r] for r in ROLES} - set(job.rates))
        if unpriced:
            raise JobError(f"job file has no prices for {', '.join(unpriced)}")
    return job


def write_result(path: Path, body: Dict[str, Any]) -> None:
    """The result file, written whole through a temp file so zotwise never reads half of one."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(body, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)
