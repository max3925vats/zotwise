"""Schema coverage check: every JSON field has a place in the renderer or a declared exclusion.

Every node in the input JSON must map to a destination listed below. A
field the table does not cover is a hard error, so the renderer can never
silently fall behind a schema change.
"""

import copy
import logging
from typing import Any, Dict, List, Set, Tuple

from .errors import RenderError

logger = logging.getLogger(__name__)

# Leaf fields the renderer accounts for. Arrays of scalars are listed by their field name; the "[]"
# item suffix is stripped before lookup, so `assumptions` covers each string.
ASSIGNED_LEAVES: Set[str] = {
    "source.path", "source.skill_version", "source.pages", "source.model",
    "source.extracted_at", "source.supporting_information",
    # Skill 0.6.0: runner-supplied, copied verbatim by the skill.
    "source.pdf_sha256", "source.item_key",
    # Written by ingest when `extract_input` is not `pdf`; kept in the JSON, not rendered.
    "source.input", "source.pages_attached",
    # Written by ingest on Markdown records; read by record_version, not rendered.
    "source.schema_version",
    # Written by ingest's Batch API route only; kept in the JSON, not rendered.
    "source.route", "source.page_coverage",
    "bib.title", "bib.authors", "bib.year", "bib.venue", "bib.doi", "bib.item_type",
    "core_finding", "core_finding_conf",
    "background_motivation", "background_motivation_conf",
    "novelty", "novelty_conf",
    "study_type", "study_type_secondary", "scale", "scale_evidence",
    "methods_summary", "methods_summary_conf",
    "experimental_conditions", "experimental_conditions_conf",
    "materials_systems", "materials_systems_conf", "materials_systems_evidence",
    "key_parameters.name", "key_parameters.value", "key_parameters.units", "key_parameters.note",
    "key_parameters_conf", "key_parameters_evidence",
    "key_equations.label", "key_equations.expression", "key_equations.defines",
    "key_equations.derived_from", "key_equations.derivation_note",
    "key_equations.evidence_location",
    # Item key names read from the records (0.4.4 and 0.5.2), not from the note's rendered form.
    "key_equations.symbols.symbol", "key_equations.symbols.meaning",
    "statistical_methods", "statistical_methods_conf",
    "quantitative_results.claim", "quantitative_results.value",
    "quantitative_results.units", "quantitative_results.conditions",
    "quantitative_results.evidence_location", "quantitative_results.evidence_quote",
    "assumptions", "assumptions_conf",
    "limitations", "limitations_conf",
    "open_questions", "open_questions_conf",
    "what_would_falsify", "actionable_insights",
    "comparison_to_prior", "comparison_to_prior_conf",
    "key_citations.ref_marker", "key_citations.reference_string",
    "key_citations.reference_string_normalized", "key_citations.relation",
    "key_citations.citing_sentence", "key_citations.quote_repaired",
    "key_citations.context",
    "concepts.methods", "concepts.materials", "concepts.targets", "concepts.topics",
    # Skill 0.6.0 concept objects; pre-0.6.0 items are the plain strings above.
    "concepts.methods.name", "concepts.methods.used_as", "concepts.materials.name",
    "concepts.materials.used_as", "concepts.targets.name", "concepts.targets.used_as",
    "concepts.topics.name", "concepts.topics.used_as",
    "hygiene.software_code", "hygiene.funding", "hygiene.conflicts_of_interest",
    "hygiene.data_availability",
    "quality.overall_confidence", "quality.null_count", "quality.pages_unverified",
    "quality.flag_for_review", "quality.flag_reasons", "quality.notes",
    "quality.unextractable.what", "quality.unextractable.where", "quality.unextractable.reason",
    "quality.source_issues.what", "quality.source_issues.where",
    "quality.source_issues.reason", "quality.source_issues.ruled_out",
    "exhibits.kind", "exhibits.label", "exhibits.shows", "exhibits.finding", "exhibits.evidence_location",
}

# List-typed fields. A null here is wrong-typed absence: coerced to [] and logged
# as null_for_list, not failed, because the note it produces is identical.
LIST_FIELDS: Tuple[str, ...] = (
    "bib.authors", "materials_systems", "key_parameters", "key_equations", "quantitative_results",
    "assumptions", "limitations", "open_questions", "key_citations", "exhibits",
    "concepts.methods", "concepts.materials", "concepts.targets", "concepts.topics",
    "quality.flag_reasons", "quality.unextractable", "quality.source_issues",
)
LIST_ITEM_FIELDS: Tuple[str, ...] = ("symbols", "derived_from")   # inside key_equations[] items

# Item shapes were unspecified before 0.5.1. Records older than this carry
# free-formed items (key_parameters as strings or ad hoc objects), which are
# rendered and logged; from 0.5.1 on a shape mismatch is a hard error.
FIXED_SHAPES_SINCE: Tuple[int, ...] = (0, 5, 1)

# From 0.6.0 each concept item is {name, used_as}; before, a plain string.
USED_AS_SINCE: Tuple[int, ...] = (0, 6, 0)
CONCEPT_ARRAYS: Tuple[str, ...] = ("concepts.methods", "concepts.materials", "concepts.targets", "concepts.topics")
CONCEPT_KEYS: Tuple[str, ...] = ("name", "used_as")

# Arrays whose items are plain strings by specification from 0.5.1 (concepts until 0.6.0).
STRING_ARRAYS: Tuple[str, ...] = (
    "bib.authors", "materials_systems", "assumptions", "limitations", "open_questions",
)

# Declared exclusions carry a reason string, never a silent omission.
EXCLUDED_FIELDS: Dict[str, str] = {
    "quality.legibility": "unmeasured_before_0.5.2",
}

_COVERED = ASSIGNED_LEAVES | set(EXCLUDED_FIELDS)
# Intermediate containers such as `bib` or `key_equations` are legal nodes too.
_ANCESTORS: Set[str] = {
    ".".join(p.split(".")[:i]) for p in _COVERED for i in range(1, p.count(".") + 1)
}


def record_version(record: Dict[str, Any]) -> Tuple[int, ...]:
    """The record's schema version as a tuple of ints: source.schema_version when present (a
    Markdown draft's record), otherwise source.skill_version.

    Raises:
        RenderError: When the version is missing or not dotted integers, naming the key that was read.
    """
    source = record.get("source")
    if not isinstance(source, dict):
        source = {}   # a string or list there reads as no version, so the error below names it
    key = "schema_version" if source.get("schema_version") is not None else "skill_version"
    raw = str(source.get(key) or "")
    try:
        return tuple(int(p) for p in raw.split("."))
    except ValueError as exc:
        raise RenderError(f"unparseable source.{key} {raw!r}") from exc


def is_legacy(record: Dict[str, Any]) -> bool:
    """True for records extracted before item shapes were specified (0.5.1)."""
    return record_version(record) < FIXED_SHAPES_SINCE


def has_used_as(record: Dict[str, Any]) -> bool:
    """True from skill 0.6.0, whose concept items are {name, used_as} objects."""
    return record_version(record) >= USED_AS_SINCE


def check_coverage(record: Dict[str, Any]) -> None:
    """Raise RenderError listing every JSON path the field lists do not assign.

    Legacy (pre-0.5.1) key_parameters items are exempt from the leaf check,
    since their shape was unspecified; they are logged by log_item_shapes.

    Args:
        record: Parsed extraction JSON.

    Raises:
        RenderError: When one or more paths have no destination.
    """
    unassigned: Set[str] = set()
    skip = {"key_parameters"} if is_legacy(record) else set()
    _walk(record, "", unassigned, skip)
    if unassigned:
        raise RenderError(f"unassigned field(s): {', '.join(sorted(unassigned))}")


def _walk(node: Any, path: str, unassigned: Set[str], skip: Set[str]) -> None:
    if path in EXCLUDED_FIELDS or path in skip:
        return
    if isinstance(node, list):
        # List items share their parent's path: `assumptions[]` checks as `assumptions`.
        for item in node:
            _walk(item, path, unassigned, skip)
        return
    if isinstance(node, dict):
        if path and path in ASSIGNED_LEAVES and path not in CONCEPT_ARRAYS:
            unassigned.add(path + " (object where a scalar was expected)")
            return
        for key, value in node.items():
            child = f"{path}.{key}" if path else key
            if child not in _COVERED and child not in _ANCESTORS:
                unassigned.add(child)
                continue
            _walk(value, child, unassigned, skip)
        return
    if path and path not in ASSIGNED_LEAVES and node is not None:
        unassigned.add(path + " (scalar where a container was expected)")


PARAM_KEYS: Tuple[str, ...] = ("name", "value", "units", "note")


def _get(record: Dict[str, Any], dotted: str) -> Any:
    node: Any = record
    for part in dotted.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node


def check_item_shapes(record: Dict[str, Any], citekey: str) -> None:
    """Enforce fixed item shapes from 0.5.1; on older records log mismatches instead.

    Raises:
        RenderError: A 0.5.1+ record with a non-string item in a string array,
            a key_parameters item that is not an object, or an equation label that is not a string.
    """
    legacy = is_legacy(record)
    problems: List[str] = []
    for field in STRING_ARRAYS:
        bad = [x for x in _get(record, field) or [] if not isinstance(x, str)]
        if bad:
            problems.append(f"{field}: {len(bad)} non-string item(s)")
    objects_required = has_used_as(record)
    for field in CONCEPT_ARRAYS:
        items = _get(record, field) or []
        if objects_required:
            bad = [x for x in items if not isinstance(x, dict) or set(x) != set(CONCEPT_KEYS)]
            if bad:
                problems.append(f"{field}: {len(bad)} item(s) not {{name, used_as}}, required from 0.6.0")
        elif [x for x in items if not isinstance(x, str)]:
            problems.append(f"{field}: {len([x for x in items if not isinstance(x, str)])} non-string item(s)")
    # A label is the printed text or null; a bare number (3 for "(3)") is refused, so ingest sends it back.
    equations = record.get("key_equations") or []
    labels = [x.get("label") for x in equations if isinstance(x, dict)] if isinstance(equations, list) else []
    numbered = [x for x in labels if x is not None and not isinstance(x, str)]
    if numbered:
        problems.append(f"key_equations: {len(numbered)} label(s) not a string")
    derived = [d for x in equations if isinstance(x, dict) for d in x.get("derived_from") or []
               if not isinstance(d, str)] if isinstance(equations, list) else []
    if derived:
        problems.append(f"key_equations: {len(derived)} derived_from entr(ies) not a string")
    params = record.get("key_parameters") or []
    strings = sum(isinstance(x, str) for x in params)
    objects = [x for x in params if isinstance(x, dict)]
    if not legacy and strings:
        problems.append(f"key_parameters: {strings} string item(s), objects required from 0.5.1")
    if legacy and objects:
        keys = sorted({k for x in objects for k in x})
        extra = [k for k in keys if k not in PARAM_KEYS]
        logger.info("item-shape %s key_parameters: %d object / %d string item(s), keys=%s",
                    citekey, len(objects), strings, keys)
        if extra:
            logger.warning("item-shape %s key_parameters: keys outside 0.5.1 shape %s, rendered", citekey, extra)
    if not problems:
        return
    if legacy:
        for problem in problems:
            logger.warning("item-shape %s (pre-0.5.1, rendered): %s", citekey, problem)
        return
    raise RenderError(f"item shape violation(s): {'; '.join(problems)}")


def coerce_null_lists(record: Dict[str, Any], citekey: str) -> Dict[str, Any]:
    """Return a copy with present-but-null list fields replaced by [].

    Key presence is preserved, so an n_* count reads 0 rather than null:
    the field was emitted, just wrong-typed. A missing key stays missing.
    """
    out = copy.deepcopy(record)
    for dotted in LIST_FIELDS:
        *parents, leaf = dotted.split(".")
        node: Any = out
        for part in parents:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, dict) and leaf in node and node[leaf] is None:
            node[leaf] = []
            logger.warning("null_for_list %s: %s", citekey, dotted)
    for i, eq in enumerate(out.get("key_equations") or []):
        for leaf in LIST_ITEM_FIELDS:
            if isinstance(eq, dict) and leaf in eq and eq[leaf] is None:
                eq[leaf] = []
                logger.warning("null_for_list %s: key_equations[%d].%s", citekey, i, leaf)
    return out
