"""The size of consolidate as one Batch API request: measured, never sent.

Consolidate runs on the subscription only: it is the one model step with no Batch
API route. One request over the inputs a session gets (the skill as the cached system prompt, the route preamble,
every input file attached, the session's invocation line; the Bash searches replaced by the files they search) was
measured at about 974,000 input tokens, past one request on any configured model, and splitting is not safe: every
part is judged against the whole vocabulary and looks its partners up anywhere in the dossier, and a later part must
see what earlier parts absorbed. `consolidate --dry-run` and `experiment consolidate --dry-run` still print what one
request would hold and cost (counted locally, no network), so the question can be reopened with numbers.
"""

from pathlib import Path
from typing import Any, List

from ..skill_api import MAX_TOKENS, content_blocks, size, system_blocks
from .session import PARTS_DIR, PROPOSALS, SKILL_NAME

KIND = "consolidate"
EXPECTED_OUTPUT = 30000


def invocation() -> str:
    return f'/{SKILL_NAME} "inputs" out="{PROPOSALS}" parts="{PARTS_DIR}/"'


def measure(cfg: Any, folder: Path, skill_dir: Path) -> List[str]:
    """What one request over the built inputs would hold and cost, and whether it fits."""
    system = system_blocks(KIND, skill_dir)
    content = content_blocks(folder, invocation())
    sz = size(system, content)
    why = sz.too_large()
    lines = [f"One Batch API request would hold: system about {sz.system_tokens:,} tokens, input about "
             f"{sz.input_tokens:,} tokens, {sz.request_bytes / 1e6:.1f} MB; expected "
             f"${sz.usd(cfg.consolidate_model, EXPECTED_OUTPUT):.2f}, at most "
             f"${sz.usd(cfg.consolidate_model, MAX_TOKENS):.2f} (Batch prices)",
             f"  {'does not fit: ' + why if why else 'fits one request'}; consolidate runs on the subscription only"]
    return lines


__all__ = ["KIND", "invocation", "measure"]
