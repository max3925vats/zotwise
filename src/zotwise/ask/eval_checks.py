"""The checks code can make on one ask eval answer. No fact is graded here: facts are graded by hand.

1. the skill was used (a Skill call for ask-library);
2. every link: an `obsidian://` link must be, character for character, a cite string a tool result in the
   question's transcript returned (a follow-up's first question counts too), else it is an invented link; every
   http(s) link is listed, allowed only when it carries a DOI an `outside_citations` result returned; a link
   whose URL is a cite's URL with the cite's own label plus a PDF page is correct, with any other label it is
   a relabelled link (not a hard failure);
3. the item keys cited, from each link's note path through the corpus `papers` table, and links to notes that
   are not extracted papers;
4. `must_cite` groups met or missed, `should_cite` keys found;
5. a trace line at the end (inside `<sub>` or `<small>`, or emphasised, counts), and em dashes in the answer;
6. tool calls by tool, notes read (`paper` calls), PDF pages read (`pdf_pages` calls and pages).

A stopped answer (outcome refused or failed) gets the tool counts only: its text is the platform's refusal,
not the model's answer. A follow-up resumes its first question's session, so the skill used there counts.
"""

import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .eval_set import Question
from .eval_stream import DOI, Stream

EM_DASH = "\u2014"
# The destination may hold balanced parentheses (a DOI URL such as `.../0021-9673(93)80812-m`); an unbalanced
# bracket still ends it, as CommonMark has it.
_MD_LINK = re.compile(r"\[([^\[\]\n]*)\]\(((?:[^()\s]|\([^()\s]*\))+)\)")
_BARE = re.compile(r"(?:obsidian|https?)://[^\s<>\]\[)(\"'`]+")
_TRAIL = ".,;:*_"
# Wrappers a trace line may sit in: HTML small-print tags and Markdown emphasis.
_TRACE_WRAP = re.compile(r"^(?:\s|<\s*(?:sub|small)\s*>|\*|_)*", re.IGNORECASE)
# A label the cite's own label may be extended by: a PDF page or range (hyphen, en dash, or `to` in words, as in
# `PDF pp. 4 to 5` or `PDF p. 4 to 5`).
_PAGE_SUFFIX = re.compile(r", PDF (?:p\. \d+(?: to \d+)?|pp\. \d+(?:[-\u2013]| to )\d+)")
# Outcomes whose answer text is not the model's: no link, trace or em-dash check runs on them.
STOPPED = ("refused", "failed")


@dataclass
class Link:
    text: str                       # as it stands in the answer: `[label](url)` or a bare URL
    url: str
    markdown: bool


@dataclass
class Checked:
    """One question's checks, ready for the report."""

    skill_used: bool
    links: int = 0                                      # obsidian links in the answer
    invented: List[Tuple[str, str]] = field(default_factory=list)      # (link, why)
    relabelled: List[str] = field(default_factory=list)                # a cite's URL under another label
    http: List[Tuple[str, bool]] = field(default_factory=list)         # (url, allowed)
    cited: List[str] = field(default_factory=list)                     # item keys, in order of first citation
    not_papers: List[str] = field(default_factory=list)                # note paths that are no extracted paper
    groups_met: List[bool] = field(default_factory=list)
    missed: List[Tuple[str, ...]] = field(default_factory=list)
    should_found: List[str] = field(default_factory=list)
    trace: bool = False
    em_dashes: int = 0
    tools: Dict[str, int] = field(default_factory=dict)
    notes_read: List[str] = field(default_factory=list)
    pdf_pages: List[str] = field(default_factory=list)                 # "KEY pages"
    stopped: bool = False                                              # refused or failed: tool counts only


def links_in(answer: str) -> List[Link]:
    """Markdown links first, then bare URLs outside them, in order of appearance."""
    found: List[Tuple[int, Link]] = []
    spans: List[Tuple[int, int]] = []
    for m in _MD_LINK.finditer(answer):
        url = m.group(2)
        if url.startswith(("obsidian://", "http://", "https://")):
            found.append((m.start(), Link(m.group(0), url, True)))
            spans.append(m.span())
    for m in _BARE.finditer(answer):
        if any(a <= m.start() < b for a, b in spans):
            continue
        url = m.group(0).rstrip(_TRAIL)
        found.append((m.start(), Link(url, url, False)))
    return [link for _, link in sorted(found, key=lambda x: x[0])]


def note_path(url: str) -> Tuple[Optional[str], Optional[str]]:
    """(vault name, vault-relative note path with `.md`) of an obsidian:// link; (None, None) when it has no file."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    files, vaults = query.get("file"), query.get("vault")
    if not files:
        return (vaults[0] if vaults else None), None
    path = files[0]
    return (vaults[0] if vaults else None), path if path.endswith(".md") else path + ".md"


def trace_line(answer: str) -> bool:
    """A line whose first word is `Trace:`, after `<sub>`, `<small>` and bold or italic marks are stripped."""
    return any(_TRACE_WRAP.sub("", line).startswith("Trace:") for line in answer.splitlines())


def _cite_labels(cites: Set[str]) -> Dict[str, Set[str]]:
    """URL -> the labels tool results gave it."""
    out: Dict[str, Set[str]] = {}
    for c in cites:
        m = _MD_LINK.fullmatch(c)
        if m:
            out.setdefault(m.group(2), set()).add(m.group(1))
    return out


def _label(link: Link) -> str:
    m = _MD_LINK.fullmatch(link.text)
    return m.group(1) if m else link.text


def _page_label(label: str, own: Set[str]) -> bool:
    """The cite's own label, or it followed by `, PDF p. 7`, `, PDF pp. 4-5` or `, PDF pp. 4 to 5`."""
    return any(label == o or (label.startswith(o) and _PAGE_SUFFIX.fullmatch(label[len(o):])) for o in own)


def check(q: Question, answer: str, stream: Stream, earlier: Sequence[Stream], key_of: Dict[str, str],
          vault: str, stopped: bool = False) -> Checked:
    """`key_of` maps a note path to its item key (the corpus `papers` table); `earlier` are the streams whose
    cites also count (a follow-up's first question). `stopped`: the outcome was refused or failed, so only the
    tool calls are counted."""
    cites = set(stream.cites())
    dois = set(stream.outside_dois())
    for s in earlier:
        cites |= s.cites()
        dois |= s.outside_dois()
    labels = _cite_labels(cites)
    # A follow-up resumes its first question's session, where the skill was loaded.
    c = Checked(skill_used=stream.skill_used or any(e.skill_used for e in earlier), trace=trace_line(answer),
                em_dashes=answer.count(EM_DASH), stopped=stopped)
    _count_tools(c, stream)
    if stopped:
        c.trace, c.em_dashes = False, 0
        return c
    for link in links_in(answer):
        if link.url.startswith("obsidian://"):
            c.links += 1
            if not link.markdown:
                c.invented.append((link.text, "a bare link, not a cite string"))
            elif link.text not in cites:
                if link.url not in labels:
                    c.invented.append((link.text, "no tool result returned it"))
                elif not _page_label(_label(link), labels[link.url]):
                    c.relabelled.append(link.text)
            name, path = note_path(link.url)
            if name is not None and name != vault:
                c.not_papers.append(f"{path} (vault {name})")
            elif path is not None and path in key_of:
                if key_of[path] not in c.cited:
                    c.cited.append(key_of[path])
            elif path is not None and path not in c.not_papers:
                c.not_papers.append(path)
        else:
            found = {d.lower().rstrip(_TRAIL) for d in DOI.findall(urllib.parse.unquote(link.url))}
            c.http.append((link.url, bool(found) and found <= dois))
    cited = set(c.cited)
    for group in q.must_cite:
        met = bool(cited & set(group))
        c.groups_met.append(met)
        if not met:
            c.missed.append(group)
    c.should_found = [k for k in q.should_cite if k in cited]
    return c


def _count_tools(c: Checked, stream: Stream) -> None:
    for call in stream.calls:
        c.tools[call.tool] = c.tools.get(call.tool, 0) + 1
        if call.tool == "paper":
            c.notes_read.append(str(call.input.get("item_key") or "?"))
        elif call.tool == "pdf_pages":
            c.pdf_pages.append(f"{call.input.get('item_key') or '?'} {call.input.get('pages') or '?'}")


def flags(q: Question, c: Checked) -> List[str]:
    """The question's flags in words, for the report."""
    out: List[str] = []
    if not c.skill_used:
        out.append("skill not used")
    if c.stopped:
        return out
    out += [f"invented link {text} ({why})" for text, why in c.invented]
    out += [f"relabelled link {text} (a cite's URL under another label)" for text in c.relabelled]
    out += [f"http link {url}" + ("" if ok else " (no outside_citations result returned its DOI)")
            for url, ok in c.http]
    out += [f"cites a note that is not an extracted paper: {p}" for p in c.not_papers]
    out += [f"must_cite group missed: {', '.join(g)}" for g in c.missed]
    if not c.trace:
        out.append("no trace line")
    if c.em_dashes:
        out.append(f"{c.em_dashes} em dash{'es' if c.em_dashes != 1 else ''}")
    return out
