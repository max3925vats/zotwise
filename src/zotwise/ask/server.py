"""`zotwise mcp`: the ask tool server over stdio, on the official MCP Python SDK.

The tools live in plain functions (query, library, outside, pdf, answers) that tests call directly;
this module only registers them, turns a Refusal into a tool error, and logs each call to
<data_dir>/logs/ask/<date>.log: the tool, its arguments, how many rows or items came back, and the
time taken. Results are never logged, nor the text of a saved answer (only its length). Any other
exception is a fault in the server: it is logged with its traceback and the model is told its type and
message in one line, so a failed call is never silent.

stdout belongs to the MCP protocol, so nothing here prints.
"""

import json
import time
import traceback
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from ..config import Config
from . import answers, library, outside, parts, pdf
from .unextracted import unextracted as find_unextracted
from .query import run_sql, schema_text
from .common import Refusal

INSTRUCTIONS = (
    "Tools over the user's research library (zotwise): the corpus database, paper notes, concept hubs, the "
    "citation graph and Zotero PDFs. Start with schema(), then sql() and search() to narrow to the papers that "
    "bear on the question; read only those with paper() and concept(). pdf_pages() only for an extracted paper "
    "whose note lacks what the question needs. Cite library claims by copying the cite field the tools return, "
    "never composing a link. unextracted() finds library papers not yet extracted, by Zotero metadata only. "
    "save_answer() only when the user asks to save.")
_READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


def _count(result: Any) -> int:
    """Rows or items in a result, for the log line."""
    if isinstance(result, str):
        return result.count("\n") + 1
    for field in ("row_count", "hit_count"):
        if field in result:
            return result[field]
    # Only list fields count: a concept's `papers` is already a number, and len() of it failed every concept()
    # call after its work was done.
    for field in ("related", "papers", "works", "pages", "paper_cites"):
        if isinstance(result.get(field), list):
            return len(result[field])
    return 1


def _log_args(tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
    if tool == "save_answer":
        return {**args, "markdown": f"<{len(args.get('markdown') or '')} characters>"}
    return args


def _log(cfg: Config, tool: str, args: Dict[str, Any], outcome: str, ms: float, detail: str = "") -> None:
    """One line per call; `detail` (a traceback) follows it indented, so the log stays one entry per line start."""
    now = datetime.now(timezone.utc)
    folder = cfg.data_dir / "logs" / "ask"
    extra = "".join(f"    {line}\n" for line in detail.splitlines())
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / f"{now.date().isoformat()}.log").open("a", encoding="utf-8") as fh:
            fh.write(f"{now.isoformat(timespec='seconds')} {tool} "
                     f"{json.dumps(_log_args(tool, args), ensure_ascii=False)} {outcome} {ms:.0f}ms\n{extra}")
    except OSError:
        pass   # a log that cannot be written never fails the answer


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def call(cfg: Config, tool: str, fn: Callable[..., Any], **args: Any) -> Any:
    """Run one tool, log it, and hand a Refusal back to the model as a tool error with its reason.

    Any other exception, raised by the tool or by the counting for the log line, is logged as `error:` with
    its traceback (the log only) and reaches the model as one line naming its type and message. Without this
    the framework says only "Error executing tool", and nothing reaches the log.
    """
    start = time.monotonic()
    try:
        result = fn(cfg, **args)
        outcome = f"rows={_count(result)}"
    except Refusal as exc:
        _log(cfg, tool, args, f"refused: {exc}", (time.monotonic() - start) * 1000)
        raise ToolError(str(exc)) from None
    except Exception as exc:   # every fault, named, so a failed call is never silent
        what = f"{type(exc).__name__}: {_one_line(str(exc))}"
        _log(cfg, tool, args, f"error: {what}", (time.monotonic() - start) * 1000, traceback.format_exc())
        raise ToolError(f"{tool} failed: {what}. This is a fault in the tool server, not in your question; "
                        "tell the user.") from None
    _log(cfg, tool, args, outcome, (time.monotonic() - start) * 1000)
    return result


def _more_papers(concept_key: Any, left: int) -> str:
    # The sql tool adds the cite column to any result with item_key, so this one call gives the rest, cites too.
    key = str(concept_key).replace("'", "''")
    return (f"- {left} more papers: sql(\"SELECT DISTINCT item_key FROM paper_concepts "
            f"WHERE concept_key = '{key}'\") lists all of them with their cites")


def _header(result: Dict[str, Any]) -> str:
    """A note's or hub's location lines; for a concept, its papers, one line each, so every cite string stands
    alone to be copied. Part 1 carries all of it, so a cite string is never split between parts. A concept with
    so many papers that its list would crowd part 1 past the client's size limit lists as many as fit and names
    the sql call that gives the rest."""
    lines = []
    for k, v in result.items():
        if k == "markdown" or isinstance(v, list):
            continue
        lines.append(f"{k}: {v}")
    used = sum(len(line) + 1 for line in lines) + 2
    for k, v in result.items():
        if not isinstance(v, list):
            continue
        lines.append(f"{k}:")
        used += len(k) + 2
        # Room kept for the pointer line however many papers are left.
        budget = parts.header_budget() - len(_more_papers(result.get("concept_key"), len(v))) - 1
        for i, p in enumerate(v):
            line = f"- {p['item_key']}: {p['cite']}"
            if used + len(line) + 1 > budget:
                lines.append(_more_papers(result.get("concept_key"), len(v) - i))
                break
            lines.append(line)
            used += len(line) + 1
    return "\n".join(lines) + "\n\n"


def _as_text(result: Dict[str, Any], part: int, next_call: str) -> str:
    """A note or hub: its location lines, then the Markdown as rendered, unescaped, in parts."""
    return parts.paged(result["markdown"], part, _header(result), next_call)


def _schema_paged(cfg: Config, part: int) -> str:
    return parts.paged(schema_text(cfg), part, "", "schema(part={n})")


def build_server(cfg: Config) -> MCPServer:
    server = MCPServer("zotwise", instructions=INSTRUCTIONS)

    @server.tool(annotations=_READ)
    def schema(part: int = 1) -> str:
        """The corpus database schema: a guide to what each table holds, how to join, and the caveats (counts of
        rows are not comparable across papers), then the live tables, enum values and row counts. Call first. A
        long result comes in parts; its last line names the call for the next part."""
        return call(cfg, "schema", _schema_paged, part=part)

    @server.tool(annotations=_READ)
    def sql(query: str) -> Dict[str, Any]:
        """Run one read-only SELECT or WITH statement on corpus.sqlite. At most 200 rows and 5 seconds; the
        result says when it was cut."""
        return call(cfg, "sql", lambda c, query: run_sql(c, query), query=query)

    @server.tool(annotations=_READ)
    def search(text: str, scope: str = "all") -> Dict[str, Any]:
        """Full-text search over paper text (scope 'papers'), concept summaries and explainers ('concepts'), or
        both ('all'). FTS5 syntax works ("exact phrase", OR, NEAR). Up to 30 hits with item or concept keys,
        field and snippet; with 'all', up to 20 papers then up to 10 concepts, each in its own score order (the
        two kinds' scores are not comparable)."""
        return call(cfg, "search", library.search, text=text, scope=scope)

    @server.tool(annotations=_READ)
    def paper(item_key: str, part: int = 1) -> str:
        """A paper's note as rendered in the vault (Markdown), with its note path, Obsidian link and cite. A long
        note comes in parts; its last line names the call for the next part."""
        return call(cfg, "paper", lambda c, item_key, part: _as_text(
            library.paper(c, item_key), part, f"paper({json.dumps(item_key)}, part={{n}})"),
            item_key=item_key, part=part)

    @server.tool(annotations=_READ)
    def concept(name_or_key: str, part: int = 1) -> str:
        """A concept's hub as rendered (summary, explainer, connections, papers table); any alias resolves. Part
        1 lists the concept's papers with their cite strings. A long hub comes in parts; its last line names the
        call for the next part."""
        return call(cfg, "concept", lambda c, name_or_key, part: _as_text(
            library.concept(c, name_or_key), part, f"concept({json.dumps(name_or_key)}, part={{n}})"),
            name_or_key=name_or_key, part=part)

    @server.tool(annotations=_READ)
    def related(item_key: str) -> Dict[str, Any]:
        """A paper's related papers (up to the configured cap, default 5) and why each qualified: content
        similarity, shared references."""
        return call(cfg, "related", lambda c, item_key: library.related(c, item_key), item_key=item_key)

    @server.tool(annotations=_READ)
    def citing_lineage(item_key: str, direction: str = "cites") -> Dict[str, Any]:
        """Library papers this paper cites ('cites') or that cite it ('cited_by'), both citation layers, with
        years and the key-citation relation where the extraction gives one. Up to 50, oldest first."""
        return call(cfg, "citing_lineage", lambda c, item_key, direction: library.citing_lineage(c, item_key, direction),
                    item_key=item_key, direction=direction)

    # Not read-only: the works OpenAlex returns are kept in a cache under data_dir, so a call can write there.
    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True,
                                             open_world_hint=True))
    def outside_citations(item_keys: List[str]) -> Dict[str, Any]:
        """Works the given library papers cite that the library does not hold, most-cited first (up to 25):
        title, year, DOI and which of the given papers cite each. Name them as not in the library."""
        return call(cfg, "outside_citations", lambda c, item_keys: outside.outside_citations(c, item_keys),
                    item_keys=item_keys)

    @server.tool(annotations=_READ)
    def unextracted(text: str) -> Dict[str, Any]:
        """Library papers not yet extracted, found by Zotero title, abstract and tags (FTS5 syntax works). Up
        to 20 hits and the ingest command that extracts them. Name them as not yet read; never cite them."""
        return call(cfg, "unextracted", lambda c, text: find_unextracted(c, text), text=text)

    @server.tool(annotations=_READ)
    def pdf_pages(item_key: str, pages: str, part: int = 1) -> str:
        """Text of up to 5 pages of an extracted paper's Zotero PDF ('7', '3-5', '1, 4'), PDF page numbers.
        Only when the note lacks what the question needs; cite the page. Refuses unextracted papers. Long page
        text comes in parts: the last line names the call for the next part."""
        return call(cfg, "pdf_pages", lambda c, item_key, pages, part: pdf.pdf_text(c, item_key, pages, part),
                    item_key=item_key, pages=pages, part=part)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False,
                                             open_world_hint=False))
    def save_answer(title: str, markdown: str, question: str) -> Dict[str, Any]:
        """Save the answer as one new note in the vault's answers folder. Only when the user asks to save. Never
        overwrites: a title in use gets ' (2)'."""
        return call(cfg, "save_answer", lambda c, title, markdown, question: answers.save_answer(
            c, title, markdown, question), title=title, markdown=markdown, question=question)

    return server

