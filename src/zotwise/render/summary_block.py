"""Pass C, the stored summary and explainer of one hub.

Read from <data_dir>/summaries.sqlite as stored; no model call. Inside the `hub` machine block, after
Connections and before `## Papers`: the `## Summary` section from the library summary, then the explainer
as a collapsed Background callout. A part with no stored text renders nothing. After a merge the survivor's
text carries over; below `summary_min_papers` the explainer still renders and the summary
renders while every paper it cites is still in the concept.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Collection, Dict, List, Mapping, Optional, Sequence, Tuple

from ..summaries.keys import Concept, absorbed, carried_explainer, carried_summary, key_moves, shown_summary
from ..summaries.store import Current, Stored, read_current
from .md import callout, esc

BACKGROUND_TITLE = "Background (general knowledge, not from your papers)"
# `[@A; @B]`.
_CITE = re.compile(r"\[@([^\]]*)\]")
_HEADING_LINE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")


@dataclass(frozen=True)
class CiteTarget:
    """What a citation links to: the paper note and its `Surname Year` label."""

    note: str
    label: str


@dataclass(frozen=True)
class SummaryContext:
    current: Current
    min_papers: int
    moves: Dict[str, str] = field(default_factory=dict)   # current concept key -> the stored key it renders
    merged: Dict[str, Tuple[str, ...]] = field(default_factory=dict)   # current key -> absorbed names' keys
    # Item key -> extracted_at for the papers in the corpus; None when not known.
    corpus: Optional[Mapping[str, str]] = None

    def get(self, key: str, part: str) -> Optional[Stored]:
        return self.current.get(self.moves.get(key, key), part)

    def summary(self, key: str, papers: Collection[str]) -> Optional[Stored]:
        """The summary the hub renders for a concept with these papers, carried over a merge."""
        stored = carried_summary(self.current, self.moves.get(key, key), self.merged.get(key, ()), papers)
        return shown_summary(stored, papers, self.min_papers, self.corpus)

    def explainer(self, key: str) -> Optional[Stored]:
        """The explainer the hub renders, carried over a merge; whatever the paper count."""
        return carried_explainer(self.current, self.moves.get(key, key), self.merged.get(key, ()))

    def resolved(self, concepts: Sequence[Concept]) -> "SummaryContext":
        """With the moves and merges for these current concepts (key, names, papers), so text
        stored under a key that a rename retired renders for the concept now holding it, and text of an
        absorbed name carries over to its survivor."""
        moves = key_moves(self.current.written_from(), concepts)
        merged = absorbed(self.current.keys(), concepts, moves)
        return SummaryContext(self.current, self.min_papers, {new: old for old, new in moves.items()}, merged,
                              self.corpus)


def load_context(path: Path, min_papers: int, corpus: Optional[Mapping[str, str]] = None) -> Optional[SummaryContext]:
    """The store as pass C reads it; None while there is no store. `corpus` (item key -> extracted_at of the
    papers in the corpus) hides summaries citing a paper that left or changed."""
    if not path.exists():
        return None
    return SummaryContext(read_current(path), min_papers, corpus=corpus)


def extracted_at_map(paths: Sequence[Path]) -> Dict[str, str]:
    """Item key -> source.extracted_at of each corpus JSON ('' when it records none)."""
    import json
    out = {}
    for path in paths:
        try:
            record = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        source = record.get("source") if isinstance(record, dict) else None
        at = source.get("extracted_at") if isinstance(source, dict) else None
        out[path.stem] = at if isinstance(at, str) else ""
    return out


def _keys(group: str) -> List[str]:
    return [k for k in (p.strip().lstrip("@").strip() for p in group.split(";")) if k]


def cite_text(text: str, link: Callable[[str], str]) -> str:
    """Escape the prose and turn each `[@KEY]` group into its links, in parentheses unless the
    session already put the citation inside parentheses of its own (`([@A]; [@B])`, `(e.g. [@A])`)."""
    out: List[str] = []
    last = 0
    for m in _CITE.finditer(text):
        out.append(esc(text[last:m.start()]) or "")
        links = ", ".join(link(k) for k in _keys(m.group(1)))
        before = _CITE.sub("", text[:m.start()])
        inside = before.count("(") > before.count(")")
        out.append(links if inside else f"({links})")
        last = m.end()
    out.append(esc(text[last:]) or "")
    return "".join(out)


def link_for(targets: Mapping[str, CiteTarget], paper_dir: str) -> Callable[[str], str]:
    def link(key: str) -> str:
        t = targets.get(key)
        if t is None:
            # Gone from the corpus since the summary was written.
            return f"{esc(key)} (not in library)"
        return f"[[{paper_dir}/{t.note}|{t.label}]]"
    return link


def summary_section(s: Stored, link: Callable[[str], str]) -> str:
    roles = "\n".join(f"- {cite_text(r, link)}" for r in s.roles)
    return "\n\n".join([
        "## Summary",
        f"**In your library:** {cite_text(s.in_library, link)}",
        f"**Roles and uses**\n{roles}",
        f"**How it developed:** {cite_text(s.development, link)}",
        f"**Agreements and conflicts:** {cite_text(s.agreements, link)}",
        f"*From {len(s.papers)} papers, {s.written_at[:10]}.*",
    ])


def background(s: Stored) -> str:
    """The explainer as a collapsed callout; its headings become `###`, so it never opens a hub section."""
    lines = []
    for line in s.explainer.strip().split("\n"):
        m = _HEADING_LINE.match(line)
        lines.append(f"### {m.group(1)}" if m else line.rstrip())
    return callout("info", BACKGROUND_TITLE, lines, collapsed=True)


def hub_summary(ctx: Optional[SummaryContext], key: str, papers: Collection[str], link: Callable[[str], str]) -> str:
    """Everything this section renders for one hub with these papers; '' for nothing."""
    if ctx is None:
        return ""
    parts = []
    summary, explainer = ctx.summary(key, papers), ctx.explainer(key)
    if summary is not None:
        parts.append(summary_section(summary, link))
    if explainer is not None and explainer.explainer:
        parts.append(background(explainer))
    return "\n\n".join(parts)
