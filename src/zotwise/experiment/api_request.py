"""One Messages request per paper for `zotwise experiment api`.

System prompt: the input's preamble (`api_preamble_<input>.md`), then the skill's SKILL.md body (its frontmatter
left out), one block cached on the 1-hour cache, the same bytes for every request of an arm, so the requests
after the first can read it from cache. User content: the input (`pdf` the repaired PDF as a base64 document
block; `md` the Markdown as one text block; `mixed` the Markdown, then a PDF of the chosen pages only), then the
invocation line with the session's fields, `out` left out. `max_tokens` 64,000, adaptive thinking, the effort in
`output_config`. No tools and no server-side fallbacks (the Batch API also rejects `fallbacks`).

The arm hash covers the skill folder's content and the preamble, so a changed preamble is a new arm.
"""

import base64
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..discovery.triage.prices import CACHE_WRITE_MULTIPLIER_1H, cost
from ..ingest.input_modes import MD, MIXED, PDF
from .docling import CHARS_PER_TOKEN, TOKENS_PER_PDF_PAGE, estimate_tokens
from .plan import Arm, make_arm

MAX_TOKENS = 64000
MAX_REQUEST_BYTES = 30 * 1024 * 1024     # a request over 30 MB is skipped (the API's limit is 32 MB)
MAX_PAGES = 600
# The API arms' name prefixes.
PREFIX = {PDF: "api", MD: "api-md", MIXED: "api-mixed"}
# The output assumed per request when production's transcript gives none, for the expected cost only.
DEFAULT_OUTPUT_TOKENS = 30000
_HERE = Path(__file__).parent


def preamble(mode: str) -> str:
    return (_HERE / f"api_preamble_{mode}.md").read_text(encoding="utf-8")


def skill_body(skill_md: Path) -> str:
    """SKILL.md without its YAML frontmatter: the instructions, not the loader's metadata."""
    text = skill_md.read_text(encoding="utf-8")
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            return parts[2].lstrip("\n")
    return text


def api_arm(model: str, effort: str, skill_dir: Optional[Path], mode: str) -> Arm:
    """The session arm of the same skill, re-hashed with the preamble and named with the API prefix. Never the
    pinned copy by name: the preamble is part of what the model reads. Raises PlanError as make_arm."""
    base = make_arm(model, effort, skill_dir, PREFIX[mode])
    h = hashlib.sha256(base.skill_hash.encode() + b"\0" + preamble(mode).encode("utf-8")).hexdigest()
    return Arm(base.model, base.effort, base.skill_dir, base.skill_version, h, False, PREFIX[mode], base.skill)


def system_blocks(arm: Arm, mode: str) -> List[Dict[str, Any]]:
    text = preamble(mode).strip() + "\n\n" + skill_body(arm.skill_dir / "SKILL.md").strip() + "\n"
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral", "ttl": "1h"}}]


@dataclass(frozen=True)
class Paper:
    """What one request carries for one paper, all computed before anything is sent."""

    key: str
    title: str
    pdf: bytes                       # the repaired PDF (preflight.read_bytes)
    sha256_read: str
    pages: Optional[int]
    markdown: Optional[str] = None   # the Markdown text (md, mixed)
    md_sha256: Optional[str] = None
    attached: Tuple[int, ...] = ()   # mixed: the paper pages in the attached PDF, in order
    attached_pdf: Optional[bytes] = None
    extracted_at: str = ""

    def pdf_pages_sent(self, mode: str) -> int:
        return len(self.attached) if mode == MIXED else (self.pages or 0) if mode == PDF else 0


def invocation(arm: Arm, mode: str, p: Paper) -> str:
    """The session's invocation line without `out`; `mixed` names the attached pages."""
    given = f'"{p.key}.md"' if mode in (MD, MIXED) else f'"{p.key}.pdf"'
    extra = f' pdf="{p.key}.pdf" pages_attached={",".join(map(str, p.attached))}' if mode == MIXED else ""
    return (f"/{arm.skill} {given}{extra} model_id={arm.model} pdf_sha256={p.sha256_read} "
            f"extracted_at={p.extracted_at} item_key={p.key}" + (f" pages={p.pages}" if p.pages else ""))


def _document(data: bytes) -> Dict[str, Any]:
    return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                           "data": base64.standard_b64encode(data).decode("ascii")}}


def user_content(arm: Arm, mode: str, p: Paper) -> List[Dict[str, Any]]:
    blocks: List[Dict[str, Any]] = []
    if mode == PDF:
        blocks.append(_document(p.pdf))
    else:
        blocks.append({"type": "text", "text": p.markdown or ""})
        if mode == MIXED and p.attached_pdf is not None:
            blocks.append(_document(p.attached_pdf))
    blocks.append({"type": "text", "text": invocation(arm, mode, p)})
    return blocks


def params(arm: Arm, mode: str, system: List[Dict[str, Any]], p: Paper) -> Dict[str, Any]:
    return {"model": arm.model, "max_tokens": MAX_TOKENS, "system": system,
            "thinking": {"type": "adaptive"}, "output_config": {"effort": arm.effort},
            "messages": [{"role": "user", "content": user_content(arm, mode, p)}]}


def request_bytes(arm: Arm, mode: str, system: List[Dict[str, Any]], p: Paper) -> int:
    """Approximate size of the request body: the base64 documents dominate."""
    size = sum(len(b.get("text", "")) for b in system)
    for b in user_content(arm, mode, p):
        size += len(b.get("text", "")) + len(b.get("source", {}).get("data", ""))
    return size


@dataclass(frozen=True)
class Estimate:
    """No network; Markdown and the system prompt at characters / 4, a PDF page at a fixed
    figure; no cache hits (every request writes the system prompt to the 1-hour cache)."""

    system_tokens: int
    input_tokens: int
    expected_output: int

    def usd(self, model: str, batch: bool, output: Optional[int] = None) -> float:
        usage = {"input_tokens": self.input_tokens, "cache_creation_input_tokens": self.system_tokens,
                 "output_tokens": self.expected_output if output is None else output}
        return cost(model, usage, batch=batch, write_multiplier=CACHE_WRITE_MULTIPLIER_1H)

    def ceiling(self, model: str, batch: bool) -> float:
        return self.usd(model, batch, MAX_TOKENS)


def estimate(mode: str, system: List[Dict[str, Any]], p: Paper, expected_output: Optional[int]) -> Estimate:
    md = estimate_tokens(len(p.markdown or "")) if mode != PDF else 0
    pages = p.pdf_pages_sent(mode) * TOKENS_PER_PDF_PAGE
    return Estimate(estimate_tokens(sum(len(b["text"]) for b in system)), md + pages + 100,
                    expected_output or DEFAULT_OUTPUT_TOKENS)


ESTIMATE_NOTE = (f"Estimate, no network: Markdown and system prompt at {CHARS_PER_TOKEN} characters a token, a PDF "
                 f"page at {TOKENS_PER_PDF_PAGE} tokens (text and image); output as production's session for the "
                 f"paper ({DEFAULT_OUTPUT_TOKENS:,} when it has none), the ceiling at max_tokens {MAX_TOKENS:,}; "
                 "no cache hits assumed (each request writes the system prompt to the 1-hour cache, 2x input)")
