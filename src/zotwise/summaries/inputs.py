"""The summaries session's inputs, built by code into one batch's folder, and the batches themselves.

concepts.tsv lists the batch's due concepts; packets/<slug>.md holds one concept's names, lists and papers;
previous/<slug>.md the stored library summary when one exists and a summary is due; after a merge, every
merged name's, one after another under their names. concepts.tsv carries
one more column, `packet`, the packet's file name, so the session never has to derive a slug.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set

from .due import Due
from .keys import previous_summaries
from .library import Concept, Library, library_merged
from .store import LONG, Current, Stored

CONCEPTS_TSV, PACKETS, PREVIOUS = "concepts.tsv", "packets", "previous"
TSV_HEADER = "concept_key\tcanonical\taliases\tkinds\tpapers\tdue\texplainer_tier\tpacket"
# Above CUT_ABOVE papers, core_finding and comparison_to_prior are cut, so one packet stays under about 35,000 tokens.
CUT_ABOVE = 40         # papers
CUT_TO = 300           # characters
# Per session: at most 15 concepts, 6 when a long explainer is due, and about 60,000 packet tokens.
BATCH_MAX, BATCH_MAX_LONG, BATCH_TOKENS = 15, 6, 60_000


def tokens(text: str) -> int:
    """Approximate: about four characters per token for English text and names."""
    return round(len(text) / 4)


def _cell(text: object) -> str:
    return " ".join(str(text).split())


def _cut(text: str, cut: bool) -> str:
    if not cut or len(text) <= CUT_TO:
        return text
    space = text.rfind(" ", 0, CUT_TO + 1)
    return (text[:space] if space > 0 else text[:CUT_TO]).rstrip(" ,;:") + "..."


def slugs(due: Sequence[Due]) -> Dict[str, str]:
    """Concept key -> packet file stem; a slug two concepts share gets a counter, the first one free, since a
    concept's own slug may already end in one (`foo-2`)."""
    taken: Set[str] = set()
    out: Dict[str, str] = {}
    for d in due:
        base = d.concept.slug or "concept"
        stem, n = base, 1
        # Compared folded: on a case-insensitive disk two stems differing in case are one file.
        while stem.casefold() in taken:
            n += 1
            stem = f"{base}-{n}"
        taken.add(stem.casefold())
        out[d.concept.key] = stem
    return out


def packet(d: Due, lib: Library) -> str:
    """One concept's packet. With only the explainer due: names, kinds, lists and used_as lines only."""
    c = d.concept
    lines = [f"# {c.canonical}", "", f"Concept key: {c.key}", "Names: " + "; ".join([c.canonical, *c.aliases]),
             "Kinds: " + ", ".join(c.kinds), f"Papers: {c.count}"]
    for label, names in (("Broader", c.broader), ("Narrower", c.narrower), ("Related", c.related)):
        lines.append(f"{label}: " + ("; ".join(names) if names else "none"))
    lines.append("")
    full = d.summary is not None
    cut = c.count > CUT_ABOVE
    for key in c.papers:
        p = lib.papers[key]
        used = "; ".join(c.used_as.get(key, ())) or "not recorded"
        if not full:
            # The used_as lines only. No label or key, so the explainer has no paper to cite.
            lines.append(f"- used as {used}")
            continue
        lines += [f"## {key}", f"Label: {p.label}", f"Year: {p.year if p.year is not None else 'n.d.'}",
                  f"Title: {_cell(p.title)}", f"Study type: {p.study_type or 'not recorded'}",
                  f"Used as: {used}", f"Core finding: {_cut(p.core_finding, cut) or 'not recorded'}",
                  f"Comparison to prior: {_cut(p.comparison_to_prior, cut) or 'not recorded'}", ""]
    return "\n".join(lines).rstrip() + "\n"


def previous(s: Stored, name: Optional[str] = None) -> str:
    """The stored library summary, citations as written, for continuity; `name` heads it when several
    merged names' summaries follow one another."""
    roles = "\n".join(f"- {r}" for r in s.roles)
    of = f" of {name}" if name else ""
    return (f"# Previous summary{of} ({len(s.papers)} papers, {s.written_at[:10]})\n\n"
            f"In your library: {s.in_library}\n\nRoles and uses:\n{roles}\n\n"
            f"How it developed: {s.development}\n\nAgreements and conflicts: {s.agreements}\n")


def _row(d: Due, slug: str) -> str:
    c = d.concept
    return "\t".join([_cell(c.key), _cell(c.canonical), _cell("; ".join(c.aliases)), _cell(", ".join(c.kinds)),
                      str(c.count), d.parts, d.tier if d.explainer else "", f"{slug}.md"])


@dataclass(frozen=True)
class Built:
    due: Due
    slug: str
    packet: str
    previous: str = ""

    @property
    def tokens(self) -> int:
        return tokens(self.packet) + tokens(self.previous)


def build(due: Sequence[Due], lib: Library, current: Current) -> List[Built]:
    names = slugs(due)
    merged = library_merged(current.keys(), lib)
    out = []
    for d in due:
        stored = previous_summaries(current, d.concept.key, merged.get(d.concept.key, ())) if d.summary else []
        # One summary keeps the plain heading; several are each headed by the name they were written for.
        prev = "\n".join(previous(s, (s.canonical or s.concept_key) if len(stored) > 1 else None) for s in stored)
        out.append(Built(d, names[d.concept.key], packet(d, lib), prev))
    return out


def write_batch(folder: Path, batch: Sequence[Built]) -> None:
    """The batch's inputs into `folder`, the only place its session reads."""
    (folder / PACKETS).mkdir(parents=True, exist_ok=True)
    (folder / CONCEPTS_TSV).write_text("\n".join([TSV_HEADER, *(_row(b.due, b.slug) for b in batch)]) + "\n",
                                       encoding="utf-8")
    for b in batch:
        (folder / PACKETS / f"{b.slug}.md").write_text(b.packet, encoding="utf-8")
        if b.previous:
            (folder / PREVIOUS).mkdir(exist_ok=True)
            (folder / PREVIOUS / f"{b.slug}.md").write_text(b.previous, encoding="utf-8")


def _long(b: Built) -> bool:
    return b.due.explainer is not None and b.due.tier == LONG


def batches(built: Sequence[Built]) -> List[List[Built]]:
    """In run order, up to 15 concepts a batch, 6 once a long explainer is due in it, and about
    60,000 tokens of packets. A packet over the token cap alone goes in a batch of its own."""
    out: List[List[Built]] = []
    batch: List[Built] = []
    size = 0
    for b in built:
        cap = BATCH_MAX_LONG if any(_long(x) for x in [*batch, b]) else BATCH_MAX
        if batch and (len(batch) + 1 > cap or size + b.tokens > BATCH_TOKENS):
            out.append(batch)
            batch, size = [], 0
        batch.append(b)
        size += b.tokens
    if batch:
        out.append(batch)
    return out


def concept_of(built: Sequence[Built]) -> Dict[str, Concept]:
    return {b.due.concept.key: b.due.concept for b in built}
