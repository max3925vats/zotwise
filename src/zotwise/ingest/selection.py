"""Which papers a `--refused` run or an `ingest rerun` takes. Pure functions of the
decided candidates, the holds and the files under out/; nothing is moved or written here."""

from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ..config import Config
from ..refusal_fallback import Model, next_model
from ..render.corpus import newest_per_key, parse_version
from .queue import EXTRACTED, Candidate, order, read_record

FAILURE_HOLD = "held after failures"
NEVER_EXTRACTED = "never extracted; use `ingest --items`"
RERUN_MISMATCH = "last rerun ended in a model mismatch"


def refusal_hold(model: str) -> str:
    """The reason a paper held for refusals on the run's model is skipped and listed."""
    return f"held for refusals on {model}"


def refused_run(refused: Set[str], items: Optional[List[str]], extracted: Set[str]) -> List[str]:
    """The refused papers a `--refused` run takes. With --items, those of them that
    are refused, in the given order; an extracted one among them is listed by the queue as extracted. Without,
    every refused paper not extracted (by any model), put in queue order once the queue is built."""
    if items:
        return [k for k in dict.fromkeys(items) if k in refused]
    return sorted(refused - extracted)


def refused_start(keys: Sequence[str], refused_by: Dict[str, Set[str]], models: Sequence[Model]) -> Dict[str, Model]:
    """Under `--refused` with a fallback list and no named model: the model each paper starts on, the first listed
    one that has not refused it (one refusal is enough), else the last, where a hold applies as on any model."""
    return {k: next_model(models, skip=lambda m: m[0] in refused_by.get(k, set())) or models[-1] for k in keys}


def refused_holds(holds: Dict[str, List[str]], run_model: str, named: Optional[List[str]],
                  start: Dict[str, Model]) -> Set[str]:
    """Under `--refused` a refusal hold applies only when it is on the model the paper starts on (`start`, else the
    run's), and not to a paper named with --items. Holds on other models do not apply."""
    return {k for k, models in holds.items()
            if (start[k][0] if k in start else run_model) in models and k not in set(named or [])}


def rerun_blocks(decided: Dict[str, Candidate], failure_held: Set[str], holds: Dict[str, List[str]],
                 run_model: Optional[str]) -> Dict[str, str]:
    """Extracted papers a rerun does not take, with the reason listed for each. A failure hold blocks every
    rerun; a refusal hold blocks only `--extracted-with`, and only one on the run's model (`run_model`, None for
    the other reruns), so a paper that model keeps refusing is not retried again and again."""
    out: Dict[str, str] = {}
    for key, c in decided.items():
        if c.reason != EXTRACTED:
            continue
        if key in failure_held:
            out[key] = FAILURE_HOLD
        elif run_model is not None and run_model in holds.get(key, []):
            out[key] = refusal_hold(run_model)
    return out


def mismatch_blocks(decided: Dict[str, Candidate], mismatched: Set[str]) -> Dict[str, str]:
    """Extracted papers `--older-only` and `--extracted-with` leave out because their last rerun ended in a model
    mismatch: the earlier JSON stayed the newest, so the same selection would pick them on every run. `ingest rerun
    KEY` still runs one by name."""
    return {k: RERUN_MISMATCH for k in mismatched if k in decided and decided[k].reason == EXTRACTED}


def never_extracted(rerun: List[str], decided: Dict[str, Candidate]) -> Dict[str, str]:
    """Listed keys a rerun refuses because they were never extracted, with the reason: a rerun moves a paper's
    extraction to the current skill, while a paper's first extraction is `ingest --items`, which applies the scope and
    holds a new paper goes through. A paper ineligible for another reason (no PDF, say) gives that reason instead."""
    return {k: decided[k].reason or NEVER_EXTRACTED for k in dict.fromkeys(rerun)
            if k in decided and decided[k].reason != EXTRACTED}


def older_only(cfg: Config, rerun: List[str], decided: Dict[str, Candidate], inventory: Dict[str, Any],
               version: str, blocked: Dict[str, str]) -> Tuple[List[str], List[str]]:
    """(keys to rerun, listed keys skipped as already at the current version).

    A paper qualifies when it is extracted, not blocked, and its newest JSON is at a skill version older than the
    pinned one. With keys, the given order; a listed paper already at the current version is skipped and named, so
    the same command picks up where a stopped run left off. Without keys, every such paper in queue order,
    whatever scope_collections says: the scope limits only what is newly extracted."""
    current = parse_version(version)
    newest = {p.stem: p.parent.name for p in newest_per_key(cfg.out_dir)}

    def older(key: str) -> bool:
        v = parse_version(newest.get(key, ""))
        return v is not None and current is not None and v < current

    def takeable(key: str) -> bool:
        return key in decided and decided[key].reason == EXTRACTED and key not in blocked

    if rerun:
        keys = list(dict.fromkeys(rerun))
        return [k for k in keys if takeable(k) and older(k)], [k for k in keys if takeable(k) and not older(k)]
    picked = [decided[k] for k in decided if takeable(k) and older(k)]
    by_key = {i["item_key"]: i for i in inventory["items"]}
    return [c.item_key for c in order(picked, by_key, cfg.priority_collections, inventory["collections"])], []


def written_by(cfg: Config) -> Dict[str, Optional[str]]:
    """The model each paper's newest JSON records (`source.model`), which is what `papers.model` in the corpus
    database holds. Read from the JSONs, not the database, so a paper rerun by a run that stopped before its
    render already counts as written by the new model."""
    out: Dict[str, Optional[str]] = {}
    for path in newest_per_key(cfg.out_dir):
        source = (read_record(path) or {}).get("source")
        model = source.get("model") if isinstance(source, dict) else None
        out[path.stem] = model if isinstance(model, str) else None
    return out


def extracted_with(cfg: Config, model: str, decided: Dict[str, Candidate],
                   inventory: Dict[str, Any]) -> List[str]:
    """Every extracted paper whose note records `model`, in queue order.
    A paper drops out once it is extracted with another model, so the same command picks up where it left off."""
    writer = written_by(cfg)
    picked = [c for k, c in decided.items() if c.reason == EXTRACTED and writer.get(k) == model]
    by_key = {i["item_key"]: i for i in inventory["items"]}
    return [c.item_key for c in order(picked, by_key, cfg.priority_collections, inventory["collections"])]
