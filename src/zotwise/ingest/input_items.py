"""What one session is given, per item, for ingest and for experiments.

`extract_one` calls `prepare` once the PDF is copied, repaired, hashed and counted. In `pdf` mode nothing here
runs. In `md` and `mixed`:

- An experiment (`Context.ingest` is None): an item without its Markdown is skipped,
  and a `mixed` session gets the whole PDF.
- Ingest (`Context.ingest` set) never skips for that: an item without a docling Markdown is extracted as `pdf`
  with the pinned skill, and the log says so. A `mixed` item is given a PDF of only the pages the caption rule
  chooses (`page_choice`, as `api-mixed`), written over the temp copy after hashing, so `pdf_sha256` and `pages`
  stay the whole PDF's. Chosen pages over 60%, or an unreadable text layer, extract the item as `pdf` instead.

After a kept session (`finish`), ingest writes `source.input`, for `md` and `mixed` `source.schema_version`
(so the renderer reads the schema the record has),
and for `mixed` `source.pages_attached` into the record, and maps `PDF p. N` citations that read as excerpt positions to paper pages (`checks.quotes`), the
change listed in a line appended to the transcript.
"""

import dataclasses
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..checks.quotes import cites_excerpt_positions, map_record_pages
from ..config import Config
from .input_modes import MD, MD_SKILLS_SCHEMA, MIXED, PDF, copy_markdown
from .page_choice import choose_pages, subset_pdf
from .skill import SkillError, display_path, skill_name

if TYPE_CHECKING:
    from .extract import Context, Outcome

logger = logging.getLogger(__name__)
PINNED_SKILL_NAME = "paper-extract"
# The skill drafts stay frozen, so ingest's `mixed` prompt says what `pages_attached` means. Without it
# a session may cite positions in the excerpt instead of paper pages (`finish` maps those back, but only when every
# cited page fits the excerpt).
PAGES_ATTACHED_NOTE = ("The PDF holds only the paper pages listed in pages_attached, in that order (its page 1 is the "
                       "first listed page); no other pages exist. Cite every page as the paper page number, never as "
                       "a position in this PDF.")


@dataclass(frozen=True)
class IngestInput:
    """Ingest's input rule: the unreadable cut-offs the `mixed` page choice uses (the checks' own)."""

    min_chars: Optional[int]
    max_bad_share: Optional[float]


@dataclass(frozen=True)
class Given:
    """The item's own context (its mode and skill), the file the session reads, the invocation's extra text, and
    the paper pages of a `mixed` excerpt (empty otherwise)."""

    ctx: "Context"
    path: Path
    extra: str
    attached: Tuple[int, ...] = ()


def skill_dir(cfg: Config) -> Optional[Path]:
    """The configured folder of the Markdown skill the mode needs; None in `pdf`."""
    return {MD: cfg.extract_md_skill_dir, MIXED: cfg.extract_mixed_skill_dir}.get(cfg.extract_input)


def config_error(cfg: Config) -> Optional[str]:
    """Checked when ingest starts: the mode's skill folder is set and holds a SKILL.md with a name."""
    if cfg.extract_input == PDF:
        return None
    key = f"extract_{cfg.extract_input}_skill_dir"
    folder = skill_dir(cfg)
    if folder is None:
        return f"config.toml: extract_input = \"{cfg.extract_input}\" needs {key} (the Markdown skill's folder)"
    try:
        skill_name(folder / "SKILL.md")
    except (OSError, SkillError) as exc:
        return f"config.toml: {key} {folder} has no readable SKILL.md: {exc}"
    return None


def context_fields(cfg: Config, keys: Sequence[str], items: Mapping[str, Dict[str, Any]]) -> Dict[str, Any]:
    """The Context fields of ingest's input mode for these queued items; empty in `pdf` (the default path)."""
    if cfg.extract_input == PDF:
        return {}
    # Imported here: the experiment package imports ingest's driver, which imports this module.
    from ..experiment.docling import find_markdown
    folder = skill_dir(cfg)
    assert folder is not None       # config_error ran at start
    md: Dict[str, str] = {}
    for k in keys:
        found = find_markdown(items.get(k) or {}, cfg.docling_page_marker)
        if found is not None:
            md[k] = found.path
    return {"input_mode": cfg.extract_input, "md_paths": md, "skill_dir": folder,
            "skill_name": skill_name(folder / "SKILL.md"),
            "ingest": IngestInput(cfg.check_unreadable_min_chars, cfg.check_unreadable_max_bad_share)}


def plan_line(cfg: Config, fields: Dict[str, Any], keys: List[str]) -> Optional[str]:
    """The run header's line for a non-default input mode, or None in `pdf`."""
    if not fields:
        return None
    with_md = sum(1 for k in keys if k in fields["md_paths"])
    return (f"Input: {cfg.extract_input} (skill {fields['skill_name']} from {fields['skill_dir']}); "
            f"{with_md} of {len(keys)} queued papers have a docling Markdown, the rest are extracted as pdf")


def _as_pdf(ctx: "Context", pdf: Path, key: str, why: str) -> Given:
    logger.warning("%s: extracted as pdf, not %s: %s", key, ctx.input_mode, why)
    return Given(dataclasses.replace(ctx, input_mode=PDF, skill_dir=None, skill_name=PINNED_SKILL_NAME), pdf, "")


def prepare(key: str, pdf: Path, tmp: Path, ctx: "Context", out: "Outcome") -> Optional[Given]:
    """What the session gets, or None when the item is skipped (experiments only; `out` then says why)."""
    from .extract import SKIPPED      # extract imports this module
    if ctx.input_mode == PDF:
        return Given(ctx, pdf, "")
    copied = copy_markdown((ctx.md_paths or {}).get(key), tmp, key)
    if isinstance(copied, str):
        if ctx.ingest is not None:
            return _as_pdf(ctx, pdf, key, copied)
        out.outcome, out.reason = SKIPPED, copied      # an input problem, not a failure: uncounted
        return None
    md, md_sha, md_lines = copied
    attached: Tuple[int, ...] = ()
    if ctx.input_mode == MIXED and ctx.ingest is not None:
        data = pdf.read_bytes()
        try:
            choice = choose_pages(data, ctx.ingest.min_chars, ctx.ingest.max_bad_share)
        except ValueError as exc:
            md.unlink()
            return _as_pdf(ctx, pdf, key, str(exc))
        if choice.left_out is not None:
            md.unlink()
            return _as_pdf(ctx, pdf, key, choice.line())
        attached = choice.pages
        pdf.write_bytes(subset_pdf(data, attached))
    out.md_sha256, out.md_lines = md_sha, md_lines
    if ctx.input_mode == MD:
        pdf.unlink()        # hashed and counted already; the session gets no PDF to open
        return Given(ctx, md, "")
    extra = f'pdf="{display_path(pdf, tmp)}"'
    if attached:
        extra += f" pages_attached={','.join(map(str, attached))} {PAGES_ATTACHED_NOTE}"
    return Given(ctx, md, extra, attached)


def schema_for(given: Given) -> Optional[str]:
    """The schema an ingest Markdown record has; None for `pdf` (a fallback included) and experiments,
    whose records keep only their skill's own version."""
    if given.ctx.ingest is not None and given.ctx.input_mode in (MD, MIXED):
        return MD_SKILLS_SCHEMA
    return None


def finish(json_path: Path, log: Path, given: Given) -> None:
    """Ingest only, on a kept JSON still in temp: the record's `source.input` and `pages_attached`, and
    excerpt positions mapped to paper pages."""
    record: Dict[str, Any] = json.loads(json_path.read_text(encoding="utf-8"))
    if given.attached and cites_excerpt_positions(record, given.attached):
        record, changes = map_record_pages(record, given.attached)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"pages_mapped": {"pages_attached": list(given.attached),
                                                  "reading": "excerpt positions", "changes": changes}},
                                ensure_ascii=False) + "\n")
    source = record.get("source")
    if isinstance(source, dict):
        source["input"] = given.ctx.input_mode
        if (schema := schema_for(given)) is not None:
            source["schema_version"] = schema
        if given.ctx.input_mode == MIXED:
            source["pages_attached"] = list(given.attached)
    json_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
