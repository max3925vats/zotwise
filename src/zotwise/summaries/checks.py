"""Checks on summaries.yaml before anything is stored.

A file that does not parse fails the batch. Otherwise each part (summary, explainer) of each entry is checked
on its own; a failed part is dropped with its reason and the concept keeps its previous stored version.
Length is a warning, never a failure: a part outside its target is stored as written and listed with its word count.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ruamel.yaml import YAML

from .due import Due
from .store import EXPLAINER, EXPLAINER_KINDS, LONG, NOT_GENERAL, SHORT, SUMMARY

SUMMARY_KEYS = ("in_library", "roles", "development", "agreements", "cited")
EXPLAINER_KEYS = ("explainer", "explainer_kind")
LONG_HEADINGS = ("What it is", "How it works", "Variants and related ideas", "Pitfalls and practical notes")
ROLES_MAX = 5
# Length targets, warnings only: a part outside its target is stored as written and listed in the report.
SUMMARY_WORDS = (40, 450)
LONG_WORDS, SHORT_WORDS, NOT_GENERAL_WORDS = (800, 1400), (60, 220), (0, 60)
EM_DASH = "\u2014"

# `[@KEY]` or `[@A; @B]`: the citation form the skill writes.
CITATION = re.compile(r"\[@([^\]]*)\]")
# A sentence is text ending in `.`, `?` or `!` before whitespace or the end of the text.
SENTENCE_END = re.compile(r"[.?!](?=\s|$)")
# ...except a period ending one of these abbreviations or an initial (a single capital letter): in sum1
# "against ca. 0.9 mmol/L" split one cited sentence in two and the first half read as uncited.
ABBREVIATION = re.compile(
    r"(?:^|(?<=[\s(\[]))(?:e\.g|i\.e|et al|vs|cf|approx|ca|Figs?|Eqs?|Refs?|No|[A-Z])$")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)

# The one uncited coverage sentence `in_library` and `development` may each carry.
# A count: a numeral, or a number word up to twenty.
NUMBER_WORDS = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
                "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty")
_COUNT = re.compile(r"\b(?:\d+|" + "|".join(NUMBER_WORDS) + r")\b", re.IGNORECASE)
# A measurement: a numeral followed by `%`, a slash unit (`mg/mL`, `L/h`), or a unit symbol from this list.
UNITS = ("%", "mg", "g", "kg", "ug", "\u00b5g", "\u03bcg", "ng", "pg", "ml", "\u00b5l", "\u03bcl", "l", "m", "mm",
         "\u00b5m", "\u03bcm", "nm", "cm", "km", "mol", "mmol", "\u00b5mol", "nmol", "mm", "\u00b5m", "nm", "pm", "da",
         "kda", "mda", "min", "h", "hr", "hrs", "s", "sec", "ms", "\u00b0c", "\u00b0", "k", "c", "bar", "mbar", "psi",
         "pa", "kpa", "mpa", "rpm", "cv", "cvs", "lmh", "ms/cm", "ph", "x", "fold", "kd", "log", "lrv", "\u00e5")
_MEASURE = re.compile(r"\d(?:[\d.,]*\d)?\s*(?:%|[^\s/]+/[^\s.,;:]+|(?:" + "|".join(re.escape(u) for u in UNITS)
                      + r")(?![a-z]))", re.IGNORECASE)


def coverage_sentence(sentence: str, papers: Set[str]) -> bool:
    """An uncited sentence about coverage: a count, no item key of the concept's papers, and no number
    with a unit or `%`. "Coverage is thin: two reviews and two modeling papers." passes; "Two papers report
    binding at 40 mg/mL." does not."""
    if not _COUNT.search(sentence) or _MEASURE.search(sentence):
        return False
    return not any(key in sentence for key in papers)


class OutputUnreadable(Exception):
    """summaries.yaml does not parse, or its top level is not a list: the batch fails, nothing stored."""


@dataclass
class Checked:
    # concept key -> part -> the values stored for it
    kept: Dict[str, Dict[str, Dict[str, Any]]] = field(default_factory=dict)
    dropped: List[Tuple[str, str, str]] = field(default_factory=list)    # (concept key or entry, part, why)
    skipped: List[Tuple[str, str]] = field(default_factory=list)          # (concept key, the session's reason)
    off_length: List[Tuple[str, str, str]] = field(default_factory=list)  # (key, part, kept but off its length target)

    def parts_kept(self) -> int:
        return sum(len(p) for p in self.kept.values())


def parse_output(text: str) -> List[Any]:
    try:
        rows = YAML(typ="safe", pure=True).load(text)
    except Exception as exc:  # ruamel raises several unrelated error types
        first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        raise OutputUnreadable(f"summaries.yaml does not parse: {first}") from None
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise OutputUnreadable("summaries.yaml: top level must be a list")
    return rows


def cited_keys(text: str) -> List[str]:
    """Every item key cited in `text`, in order of appearance."""
    keys = []
    for group in CITATION.findall(text):
        for part in group.split(";"):
            key = part.strip().lstrip("@").strip()
            if key:
                keys.append(key)
    return keys


def sentences(text: str) -> List[str]:
    text = text.strip()
    out, start = [], 0
    for m in SENTENCE_END.finditer(text):
        if m.group() == "." and ABBREVIATION.search(text, start, m.start()):
            continue
        out.append(text[start:m.end()])
        start = m.end()
    out.append(text[start:])
    return [s.strip() for s in out if s.strip()]


def words(text: str) -> int:
    return len(CITATION.sub(" ", text).split())


def _text(value: Any) -> Optional[str]:
    # Whitespace collapsed: a YAML block scalar keeps its line breaks, and a line starting `-` or `##` would
    # open a list or a section inside the hub block (the hub renders each part on one line).
    return " ".join(value.split()) if isinstance(value, str) and value.strip() else None


def check_summary(entry: Dict[str, Any], papers: Set[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """(the values to store, None) or (None, why it fails)."""
    in_library, development, agreements = (_text(entry.get(k)) for k in ("in_library", "development", "agreements"))
    roles = entry.get("roles")
    if in_library is None or development is None or agreements is None:
        return None, "in_library, development and agreements must each be non-empty text"
    if not isinstance(roles, list) or not roles or not all(_text(r) for r in roles):
        return None, "roles must be a non-empty list of text bullets"
    roles = [" ".join(r.split()) for r in roles]
    if len(roles) > ROLES_MAX:
        return None, f"{len(roles)} roles bullets, at most {ROLES_MAX}"
    listed = entry.get("cited") or []
    if not isinstance(listed, list) or not all(isinstance(k, str) for k in listed):
        return None, "cited must be a list of item keys"
    parts = [in_library, *roles, development, agreements]
    found = [k for p in parts for k in cited_keys(p)]
    foreign = sorted({*found, *listed} - papers)
    if foreign:
        return None, f"cites item keys not among the concept's papers: {', '.join(foreign[:5])}"
    for label, text in (("in_library", in_library), ("development", development)):
        bare = [s for s in sentences(text) if not cited_keys(s)]
        # One coverage sentence may go uncited in each of the two fields.
        if len(bare) == 1 and coverage_sentence(bare[0], papers):
            continue
        if bare:
            return None, f"{label} has a sentence without a citation: {bare[0][:80]!r}"
    for r in roles:
        if not cited_keys(r):
            return None, f"a roles bullet has no citation: {r[:80]!r}"
    # One sentence may go uncited whatever it says: the check cannot judge it, and in sum1 a pattern for
    # "the papers do not disagree" dropped a correct sentence it did not match.
    if not cited_keys(agreements) and len(sentences(agreements)) != 1:
        return None, "agreements has no citation and is more than one sentence"
    if any(EM_DASH in p for p in parts):
        return None, "contains an em dash"
    # The keys actually cited, in order, whatever the session listed.
    cited = list(dict.fromkeys(found))
    return {"in_library": in_library, "roles": roles, "development": development, "agreements": agreements,
            "cited": cited}, None


def headings(text: str) -> List[str]:
    return [h.strip() for h in _HEADING.findall(text)]


_WORD = re.compile(r"\w+")


def _named_keys(text: str, corpus_keys: Set[str]) -> List[str]:
    """The library keys that appear in `text` as whole words, sorted. The text's words are found once and looked up
    in the key set, rather than one search of the text per library paper; a key with a non-word character (none
    in Zotero's alphabet) is still searched for on its own."""
    words = set(_WORD.findall(text))
    plain = {k for k in corpus_keys if _WORD.fullmatch(k)}
    odd = [k for k in corpus_keys - plain if re.search(rf"\b{re.escape(k)}\b", text)]
    return sorted((plain & words) | set(odd))


def check_explainer(entry: Dict[str, Any], tier: str, corpus_keys: Set[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    # Markdown with headings: its line breaks are kept (the callout prefixes each line).
    raw = entry.get("explainer")
    text, kind = (raw.strip() if isinstance(raw, str) and raw.strip() else None), entry.get("explainer_kind")
    if text is None:
        return None, "explainer must be non-empty text"
    if kind not in EXPLAINER_KINDS:
        return None, f"explainer_kind {kind!r} is not one of {', '.join(EXPLAINER_KINDS)}"
    if kind in (LONG, SHORT) and kind != tier:
        return None, f"a {tier} explainer was due, got {kind}"
    if "[@" in text:
        return None, "the explainer carries a citation marker"
    named = _named_keys(text, corpus_keys)
    if named:
        return None, f"the explainer names item key(s) {', '.join(named[:5])}"
    if kind == LONG:
        found = [h.casefold() for h in headings(text)]
        missing = [h for h in LONG_HEADINGS if h.casefold() not in found]
        if missing:
            return None, f"long explainer lacks the heading(s) {', '.join(missing)}"
    if EM_DASH in text:
        return None, "contains an em dash"
    return {"explainer": text, "explainer_kind": kind}, None


def summary_words(values: Dict[str, Any]) -> int:
    return words(" ".join([values["in_library"], *values["roles"], values["development"], values["agreements"]]))


def length_warning(part: str, values: Dict[str, Any]) -> Optional[str]:
    """The word count and target of a stored part outside its target, or None when inside it."""
    if part == SUMMARY:
        label, n, (lo, hi) = "summary", summary_words(values), SUMMARY_WORDS
    else:
        kind = values["explainer_kind"]
        label, n = f"{kind} explainer", len(values["explainer"].split())
        lo, hi = {LONG: LONG_WORDS, SHORT: SHORT_WORDS, NOT_GENERAL: NOT_GENERAL_WORDS}[kind]
    if lo <= n <= hi:
        return None
    return f"{label} of {n} words, " + (f"over {hi}" if lo == 0 else f"outside {lo} to {hi}")


def _has(entry: Dict[str, Any], keys: Sequence[str]) -> bool:
    return any(k in entry for k in keys)


def check(entries: List[Any], due: Sequence[Due], corpus_keys: Set[str]) -> Checked:
    """Every part of every entry, against what was due in this batch."""
    by_key = {d.concept.key: d for d in due}
    out = Checked()
    seen: Set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("concept_key"), str):
            out.dropped.append((str(entry)[:60], "entry", "not a mapping with a concept_key"))
            continue
        key = entry["concept_key"]
        d = by_key.get(key)
        if d is None:
            out.dropped.append((key, "entry", "concept not due in this batch"))
            continue
        if key in seen:
            out.dropped.append((key, "entry", "a second entry for the same concept"))
            continue
        seen.add(key)
        if "skipped" in entry:
            out.skipped.append((key, str(entry.get("skipped"))))
            continue
        for part, keys, wanted in ((SUMMARY, SUMMARY_KEYS, d.summary), (EXPLAINER, EXPLAINER_KEYS, d.explainer)):
            present = _has(entry, keys)
            if not wanted:
                if present:
                    out.dropped.append((key, part, "not due in this batch"))
                continue
            if not present:
                out.dropped.append((key, part, "due but missing"))
                continue
            if part == SUMMARY:
                values, why = check_summary(entry, set(d.concept.papers))
            else:
                values, why = check_explainer(entry, d.tier, corpus_keys)
            if values is None:
                out.dropped.append((key, part, why or "failed"))
            else:
                out.kept.setdefault(key, {})[part] = values
                warning = length_warning(part, values)
                if warning:
                    out.off_length.append((key, part, warning))
    answered = seen
    for d in due:
        if d.concept.key not in answered:
            out.dropped.append((d.concept.key, "entry", "no entry in summaries.yaml"))
    return out
