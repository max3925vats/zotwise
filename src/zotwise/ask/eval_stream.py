"""What the ask eval reads from one question's stream, without a model call.

The session's outcome (refusal, usage limit, login, timeout, models served, tokens) comes from
`ingest.transcript.read_transcript`, as for every other session. This module reads what only the eval needs:
the session id (for a follow-up's `--resume`), whether the ask-library skill was loaded, every tool call with
its arguments, and every tool result's text, from which the cite strings and outside DOIs the tools returned
are collected for the link checks.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Set

SKILL_NAME = "ask-library"
MCP_PREFIX = "mcp__zotwise__"
# A cite string as the tools build it (ask/common.py `cite`): `[label](obsidian://...)`. The URL is encoded in
# full, so it holds no space and no closing parenthesis.
CITE_LINK = re.compile(r"\[[^\[\]\n]*\]\(obsidian://[^)\s]*\)")
# A DOI may hold balanced parentheses, as `10.5555/0000-0000(93)80812-m` does; an unbalanced one ends it, so a DOI
# in prose brackets stays whole without the closing bracket.
DOI = re.compile(r"10\.\d{4,9}/(?:[^\s\"'<>\]\[)(,;]|\([^\s\"'<>\]\[)(,;]*\))+", re.IGNORECASE)


@dataclass
class ToolCall:
    id: str
    name: str                   # as the stream names it: `Skill`, `mcp__zotwise__paper`
    input: Dict[str, Any]
    result: str = ""            # the result's text, all blocks joined
    is_error: bool = False

    @property
    def tool(self) -> str:
        """The zotwise tool's short name (`paper`), or the name as given for any other tool."""
        return self.name[len(MCP_PREFIX):] if self.name.startswith(MCP_PREFIX) else self.name


@dataclass
class Stream:
    session_id: Optional[str] = None
    calls: List[ToolCall] = field(default_factory=list)
    answer: Optional[str] = None            # the result event's text: the answer as shown

    @property
    def skill_used(self) -> bool:
        """A Skill call that names ask-library."""
        return any(c.name == "Skill" and SKILL_NAME in json.dumps(c.input) for c in self.calls)

    def cites(self) -> Set[str]:
        """Every cite string any tool result returned."""
        found: Set[str] = set()
        for c in self.calls:
            if c.name.startswith(MCP_PREFIX):
                found |= cite_links(c.result)
        return found

    def outside_dois(self) -> Set[str]:
        """DOIs (bare, lowercased) that an `outside_citations` result returned."""
        found: Set[str] = set()
        for c in self.calls:
            if c.tool == "outside_citations":
                found |= {d.lower() for d in DOI.findall(c.result)}
                for s in _strings(_json(c.result)):
                    found |= {d.lower() for d in DOI.findall(s)}
        return found


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _strings(value: Any) -> Iterator[str]:
    """Every string inside a decoded JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def cite_links(text: str) -> Set[str]:
    """The `[label](obsidian://...)` links in a tool result: in its raw text, and in every string of it read as
    JSON (where an escaped character, such as a non-ASCII surname, is decoded)."""
    found = set(CITE_LINK.findall(text or ""))
    for s in _strings(_json(text or "")):
        found |= set(CITE_LINK.findall(s))
    return found


def _block_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for b in content if isinstance(content, list) else []:
        if isinstance(b, dict) and b.get("type") == "text":
            parts.append(str(b.get("text") or ""))
    return "\n".join(parts)


def read_stream(text: str) -> Stream:
    """Parse one `--output-format stream-json` transcript. Never raises on malformed lines (stderr shares it)."""
    out = Stream()
    by_id: Dict[str, ToolCall] = {}
    for line in (text or "").splitlines():
        event = _json(line)
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if out.session_id is None and isinstance(event.get("session_id"), str):
            out.session_id = event["session_id"]
        raw = event.get("message")
        message: Dict[str, Any] = raw if isinstance(raw, dict) else {}
        content = message.get("content")
        if kind == "assistant":
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    given = b.get("input")
                    call = ToolCall(id=str(b.get("id") or len(out.calls)), name=str(b.get("name") or "?"),
                                    input=given if isinstance(given, dict) else {})
                    out.calls.append(call)
                    by_id[call.id] = call
        elif kind == "user":
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    found = by_id.get(str(b.get("tool_use_id")))
                    if found is not None:
                        found.result += _block_text(b.get("content"))
                        found.is_error = found.is_error or bool(b.get("is_error"))
        elif kind == "result" and isinstance(event.get("result"), str):
            out.answer = event["result"]
    return out
