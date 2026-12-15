"""One Batch API request of a pinned multi-turn skill, with no tools: the `batch_api` route of summaries,
equations fill and consolidate.

The pattern of the extraction experiments' API arm, so no skill is rewritten: the system prompt is the kind's route
preamble (`api_preamble_<kind>.md`, beside this module) and then the skill's SKILL.md body, one block on the 1-hour
cache, the same bytes for every request of a run. The user message is every file of the inputs folder the session
would get, each headed by its path (text files as text blocks, PDFs as document blocks, page images as image blocks),
then the session's own invocation line. The reply must hold the output file in one fenced block; its content is what
the session would have written, and it goes through the kind's own checks, classified as a session's: `ok`, `refused`
(from the stop reason, with its category) or `failed`. No server-side fallback.
"""

import base64
import hashlib
import io
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pypdf import PdfReader

from .batch_api import get
from .consolidate.session import FAILED, OK, REFUSED, SessionResult
from .discovery.triage.batch import message_usage
from .discovery.triage.prices import CACHE_WRITE_MULTIPLIER_1H, cost
from .experiment.api_request import skill_body
from .experiment.docling import estimate_tokens

logger = logging.getLogger(__name__)

MAX_TOKENS = 64000
MAX_REQUEST_BYTES = 30 * 1024 * 1024       # the API's limit is 32 MB
# One page image, for every estimate of a Batch request, a run's and its dry run's alike, so both fit the same requests
# under a cap. The most one image can cost: the API scales any larger image down to 4784 visual tokens (models with
# high-resolution vision; others cap lower). A 150 dpi letter page (1275 x 1650 px) was measured at about 2714, so the
# estimate stays at or above what a rendered page really costs.
IMAGE_TOKENS = 4784
PDF_PAGE_TOKENS = 3000
# The largest context the estimate allows for one request's input and output together. An upper bound, so a request
# refused for size here is too large on any of the configured models.
CONTEXT_TOKENS = 1_000_000
_HERE = Path(__file__).parent
_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


def preamble(kind: str) -> str:
    return (_HERE / f"api_preamble_{kind}.md").read_text(encoding="utf-8")


def system_blocks(kind: str, skill_dir: Path) -> List[Dict[str, Any]]:
    text = preamble(kind).strip() + "\n\n" + skill_body(skill_dir / "SKILL.md").strip() + "\n"
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral", "ttl": "1h"}}]


def prompt_hash(kind: str, skill_dir: Path) -> str:
    """The skill and the preamble together: a changed preamble is a different prompt, as for the API arms."""
    return hashlib.sha256(system_blocks(kind, skill_dir)[0]["text"].encode("utf-8")).hexdigest()


def content_blocks(folder: Path, invocation: str, root: str = "inputs") -> List[Dict[str, Any]]:
    """Every file under `folder`, in path order, each headed by its path from `root`, then the invocation."""
    blocks: List[Dict[str, Any]] = []
    for path in sorted(p for p in folder.rglob("*") if p.is_file() and not p.name.startswith(".")):
        rel = f"{root}/{path.relative_to(folder).as_posix()}"
        kind = _IMAGE_TYPES.get(path.suffix.lower())
        if kind is not None:
            blocks.append({"type": "text", "text": f"File {rel} (the image below):"})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": kind,
                                                       "data": base64.standard_b64encode(path.read_bytes()).decode()}})
        elif path.suffix.lower() == ".pdf":
            blocks.append({"type": "text", "text": f"File {rel} (the document below):"})
            blocks.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                          "data": base64.standard_b64encode(path.read_bytes()).decode()}})
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
            blocks.append({"type": "text", "text": f"File {rel}:\n\n{text}"})
    blocks.append({"type": "text", "text": invocation})
    return blocks


def params(model: str, effort: str, system: List[Dict[str, Any]], content: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"model": model, "max_tokens": MAX_TOKENS, "system": system, "thinking": {"type": "adaptive"},
            "output_config": {"effort": effort}, "messages": [{"role": "user", "content": content}]}


@dataclass(frozen=True)
class Size:
    """No network: text at characters / 4, an image or a PDF page at a fixed figure; no cache hits. `uncounted`
    names the PDFs whose pages could not be counted, so they are not in `input_tokens`."""

    system_tokens: int
    input_tokens: int
    request_bytes: int
    uncounted: Tuple[str, ...] = ()

    def usd(self, model: str, output: int) -> float:
        usage = {"input_tokens": self.input_tokens, "cache_creation_input_tokens": self.system_tokens,
                 "output_tokens": output}
        return cost(model, usage, batch=True, write_multiplier=CACHE_WRITE_MULTIPLIER_1H)

    def too_large(self) -> Optional[str]:
        """Why the request cannot go as one, or None."""
        if self.request_bytes > MAX_REQUEST_BYTES:
            return f"request {self.request_bytes / 1e6:.1f} MB, over {MAX_REQUEST_BYTES / 1e6:.0f} MB"
        total = self.system_tokens + self.input_tokens + MAX_TOKENS
        if total > CONTEXT_TOKENS:
            return (f"about {self.system_tokens + self.input_tokens:,} input tokens plus {MAX_TOKENS:,} output, over "
                    f"a {CONTEXT_TOKENS:,}-token context")
        return None


_HEADER = re.compile(r"^File (.+) \(the document below\):$")


def pdf_pages(data: bytes) -> Optional[int]:
    """Pages of a PDF's bytes, or None when they cannot be read or counted."""
    try:
        return len(PdfReader(io.BytesIO(data)).pages) or None
    # A parser on arbitrary bytes can raise almost anything; any failure here only means "not counted".
    except Exception:  # noqa: BLE001
        return None


def _pdf_pages(data: str) -> Optional[int]:
    """Pages of a base64 document block's PDF, or None when it cannot be read or counted."""
    try:
        raw = base64.standard_b64decode(data)
    except ValueError:
        return None
    return pdf_pages(raw)


def size(system: List[Dict[str, Any]], content: List[Dict[str, Any]], pdf_pages: Optional[int] = None) -> Size:
    """`pdf_pages`: the pages of every PDF in `content`, when the caller knows them. Without it each document block
    is counted from its own bytes, so a PDF is never priced or measured as nothing; one that cannot be counted is
    left out of the tokens and named, in `uncounted` and in a warning."""
    tokens, nbytes = 0, sum(len(b["text"]) for b in system)
    counted, uncounted, name = 0, [], "a PDF"
    for b in content:
        if b["type"] == "text":
            tokens += estimate_tokens(len(b["text"]))
            nbytes += len(b["text"])
            header = _HEADER.match(b["text"])
            name = header.group(1) if header else "a PDF"
            continue
        nbytes += len(b["source"]["data"])
        if b["type"] == "image":
            tokens += IMAGE_TOKENS
        elif b["type"] == "document" and pdf_pages is None:
            pages = _pdf_pages(b["source"]["data"])
            if pages is None:
                uncounted.append(name)
            else:
                counted += pages
    tokens += (counted if pdf_pages is None else pdf_pages) * PDF_PAGE_TOKENS
    for left in uncounted:
        logger.warning("%s: pages could not be counted, so it is left out of the size and cost estimate", left)
    return Size(estimate_tokens(sum(len(b["text"]) for b in system)), tokens, nbytes, tuple(uncounted))


_FENCE = re.compile(r"^```[^\n]*\n(.*?)^```[ \t]*$", re.S | re.M)


def fenced_blocks(text: str) -> List[str]:
    """Every fenced block's content, in order."""
    return [m.group(1) for m in _FENCE.finditer(text)]


def reply_text(message: Any) -> str:
    return "".join(get(b, "text") or "" for b in (get(message, "content") or []) if get(b, "type") == "text")


def classify(message: Optional[Any], error: Optional[str], model: str) -> SessionResult:
    """A reply as a session's result: refused (stop reason `refusal`, with its category), failed (an error, max_tokens,
    no fenced block, another model) or ok with the fenced block's content in `proposals`. `usage` carries the reply's
    tokens and its cost at Batch prices; `served` the model that answered."""
    res = SessionResult(FAILED)
    if message is None or error is not None:
        res.reason = error or "no message"
        return res
    usage = message_usage(message)
    res.usage = {**usage, "total_cost_usd": round(cost(model, usage, batch=True,
                                                       write_multiplier=CACHE_WRITE_MULTIPLIER_1H), 6)}
    served = get(message, "model")
    res.served = [str(served)] if served else []
    stop = get(message, "stop_reason")
    if stop == "refusal":
        category = get(get(message, "stop_details"), "category")
        res.outcome, res.reason = REFUSED, f"refusal ({category or 'no category'})"
        return res
    if stop == "max_tokens":
        res.reason = "max_tokens reached"
        return res
    text = reply_text(message)
    if text.strip().startswith("FAILED:"):
        res.reason = text.strip().splitlines()[0]
        return res
    blocks = fenced_blocks(text)
    if not blocks:
        res.reason = "no fenced block in the reply"
        return res
    res.proposals = blocks[-1]
    if res.served != [model]:
        res.reason = f"asked for {model}, served by {served or 'nothing reported'}"
        return res
    res.outcome = OK
    return res


__all__ = ["CONTEXT_TOKENS", "MAX_TOKENS", "Size", "classify", "content_blocks", "fenced_blocks", "params",
           "pdf_pages", "preamble", "prompt_hash", "size", "system_blocks"]
