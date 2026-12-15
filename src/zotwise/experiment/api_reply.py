"""One API reply into one experiment run.

The reply's record (its first JSON object with a `source` key) goes through the same checks as a session's JSON (ingest.extract): it parses,
`source.item_key` is the paper's key, pass B's schema check, and `source.pdf_sha256` is the hash given. A
`refusal` stop reason is `refused` with its `stop_details` category; `max_tokens` is `failed`. A model other than
the arm's is a model mismatch, kept as a session's is. The JSON lands as `<key>.1.json` through ingest's
`settle` (never overwrites; a failed one goes to `_invalid/`), and the raw reply (content and usage; it holds no
key) is the transcript, `<key>.1.log`.

`api-mixed`: the model may cite `PDF p. N` as the N-th page of the attached excerpt rather than the
paper page. When the record reads that way (`checks.quotes.cites_excerpt_positions`), every citation is mapped
through `pages_attached` to the paper page before the JSON is written (`map_record_pages`), so the stored record
cites paper pages. The reply in the transcript keeps the original; a second line records the reading and each
change. A position outside the list becomes `excerpt p. N`, searched over the whole PDF by the checks.
"""

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from ..checks.quotes import cites_excerpt_positions, map_record_pages
from ..discovery.triage.batch import message_usage
from ..discovery.triage.prices import CACHE_WRITE_MULTIPLIER_1H, cost
from ..ingest.extract import FAILED, MODEL_MISMATCH, OK, REFUSED, Outcome, _claimed_hash, _schema_error, settle
from ..ingest.queue import read_record


# How a `mixed` reply's `PDF p. N` was read (checks.quotes.cites_excerpt_positions).
EXCERPT, PAPER = "excerpt positions", "paper pages"


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def as_dict(message: Any) -> Dict[str, Any]:
    """The reply as plain JSON data, for the transcript."""
    if isinstance(message, dict):
        return message
    for name in ("to_dict", "model_dump"):
        fn = getattr(message, name, None)
        if callable(fn):
            return dict(fn())
    return {"repr": repr(message)}


def reply_text(message: Any) -> str:
    return "".join(_get(b, "text") or "" for b in (_get(message, "content") or []) if _get(b, "type") == "text")


def first_object(text: str) -> Optional[Dict[str, Any]]:
    """The first JSON object with a `source` key in the text (the record), else the first JSON object, else None.

    A reply with prose around it still yields its object, and a small JSON aside before the record (a page list,
    a note) is passed over rather than taken for the record.
    """
    decoder = json.JSONDecoder()
    first: Optional[Dict[str, Any]] = None
    start = text.find("{")
    while start >= 0:
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            start = text.find("{", start + 1)
            continue
        if isinstance(value, dict):
            if "source" in value:
                return value
            if first is None:
                first = value
        # Past the whole object: a key inside it is never taken for a record of its own.
        start = text.find("{", end)
    return first


def usage_fields(model: str, message: Any, batch: bool) -> Dict[str, Any]:
    """The manifest's usage fields from the reply, cost at Batch prices (or list prices for --direct)."""
    usage = message_usage(message)
    details = _get(_get(message, "usage"), "output_tokens_details")
    return {"input_tokens": usage.get("input_tokens"),
            "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
            "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
            "output_tokens": usage.get("output_tokens"), "thinking_tokens": _get(details, "thinking_tokens"),
            "num_turns": 1,
            "total_cost_usd": round(cost(model, usage, batch=batch, write_multiplier=CACHE_WRITE_MULTIPLIER_1H), 6)}


def classify_reply(key: str, model: str, sha256_read: str, message: Any, tmp: Path, final: Path, log: Path,
                   out: Outcome, batch: bool, attached: Sequence[int] = (), schema: Optional[str] = None,
                   amend: Optional[Callable[[Path], None]] = None) -> None:
    """Fills `out` from one reply, writes the transcript and settles the JSON. `attached` is the `mixed`
    excerpt's paper pages (empty otherwise). Ingest's Batch API route also passes `schema`, the
    `source.schema_version` its Markdown records carry (checked as a session's are), and `amend`, run on a kept JSON
    before it is settled (its `source.input`, `pages_attached` and `route`); experiments pass neither."""
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps(as_dict(message), ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    out.usage = usage_fields(model, message, batch)
    served = _get(message, "model")
    out.served = [str(served)] if served else []
    stop = _get(message, "stop_reason")
    if stop == "refusal":
        category = _get(_get(message, "stop_details"), "category")
        out.outcome, out.reason = REFUSED, f"refusal ({category or 'no category'})"
        return
    if stop == "max_tokens":
        out.outcome, out.reason = FAILED, "max_tokens reached"
        return
    record = first_object(reply_text(message))
    if record is None:
        out.outcome, out.reason = FAILED, "no JSON object in the reply"
        return
    if attached:
        reading = EXCERPT if cites_excerpt_positions(record, attached) else PAPER
        changes: List[Dict[str, str]] = []
        if reading == EXCERPT:
            record, changes = map_record_pages(record, attached)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"pages_mapped": {"pages_attached": list(attached), "reading": reading,
                                                  "changes": changes}}, ensure_ascii=False) + "\n")
    tmp.mkdir(parents=True, exist_ok=True)
    tmp_json = tmp / f"{key}.json"
    tmp_json.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    source = (read_record(tmp_json) or {}).get("source")
    claimed = source.get("item_key") if isinstance(source, dict) else None
    if claimed != key:
        out.outcome, out.reason = FAILED, f"item key mismatch: source.item_key {claimed!r}"
    elif (problem := _schema_error(key, tmp_json, schema)) is not None:
        out.outcome, out.reason = FAILED, f"schema check: {problem}"
    elif _claimed_hash(tmp_json) != sha256_read:
        out.outcome, out.reason = FAILED, "pdf_sha256 is not the hash given"
    elif out.served != [model]:
        out.outcome, out.reason = MODEL_MISMATCH, f"asked for {model}, served by {served or 'nothing reported'}"
    else:
        out.outcome = OK
    if amend is not None and out.outcome in (OK, MODEL_MISMATCH):
        amend(tmp_json)
    settle(out, tmp_json, final)
