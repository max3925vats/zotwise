"""Reading one `claude -p --output-format stream-json --verbose` transcript.

The transcript is a log file of one JSON event per line, with stderr mixed in as plain
text lines. Four things are read from it, all without a model call:

- the serving models, as in the lab runner's check_model: `message.model` on every
  `assistant` event, skipping `<synthetic>` (client-side messages, no model served);
- the skill's final reply, the `result` text of the `result` event, for `FAILED:`;
- whether the session hit a usage or rate limit;
- whether anything from the user's own Claude Code setup ran (hooks, user plugins);
- the tools offered (init event) and used (tool_use blocks), and the Bash commands run, for the
  tool-list check in `tools.py`;
- whether Anthropic's safety check stopped the session (`refusal`);
- whether `claude` is not logged in (`auth`).

An authentication error is recognized like a usage limit, on error-shaped content only, never on paper text: an
event whose own `error` field is `authentication_failed` (the CLI puts it on the `<synthetic>` message), the text
"Failed to authenticate" in a `<synthetic>` message or an error `result` event, or a non-JSON stderr line.

A refusal is recognized from the log, never from the skill's reply: the message the CLI injects as a user
turn ("Your response above was stopped by a safety classifier ..."), or a `model_refusal_fallback` or
`model_refusal_no_fallback` system event. Only a user event's own text blocks are read for the message, so
paper text inside a tool result can never match it.

A usage limit is recognized first by a
`rate_limit_event` whose `rate_limit_info.status` is `rejected`; the stop line then names the
window and the local reset time. The text match stays as a fallback, on error-shaped content
only: the `result` event when it is an error (`is_error` true or an `error_*` subtype),
`<synthetic>` assistant messages, and the non-JSON stderr lines. A false positive stops the run
with the paper still queued, which is the cheap direction to be wrong in.
"""
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from ..legacy_names import OLD_TIMEOUT_EVENT

SYNTHETIC = "<synthetic>"
REFUSAL_TEXT = "stopped by a safety classifier"
FALLBACK_EVENT = "model_refusal_fallback"
REFUSAL_EVENTS = (FALLBACK_EVENT, "model_refusal_no_fallback")
# Matched case-insensitively against error text only (see module docstring). Claude Code names the window in "You've
# hit your ... limit" (weekly, Opus, 5-hour, org's monthly spend), so up to four words may stand between.
LIMIT_PATTERN = re.compile(
    r"usage limit|rate limit|rate_limit|\bhit your(?:\s+[\w'\u2019-]+){0,4}\s+limit\b|session limit|limit reached|"
    r"limit will reset|"
    r"resets at|\bresets \d{1,2}(?::\d{2})?\s*(?:am|pm)?\b|\b429\b|too many requests",
    re.IGNORECASE,
)

# The CLI's marks of an expired or missing login.
AUTH_ERROR = "authentication_failed"
AUTH_TEXT = "Failed to authenticate"
# The session outcome every runner uses for it: not a failure, the run stops with exit 2.
AUTH_FAILED = "auth_failed"
# The one line each runner prints; scripts/auto_run.sh looks for "not logged in" in the run log.
LOGIN_LINE = "claude is not logged in: log in again (`claude auth login`), then start the run again"


# The line run_claude appends to a session it stopped at session_timeout_minutes.
TIMEOUT_EVENT = "zotwise_timeout"


def login_stop(where: str, auth: str) -> str:
    """The stop line for an authentication error at `where` (a paper key, a batch, a repeat)."""
    return f"{LOGIN_LINE} (at {where}: {auth})"


USAGE_FIELDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens",
                "thinking_tokens", "num_turns", "total_cost_usd")


def _usage(event: Dict[str, Any]) -> Dict[str, Any]:
    """Token, turn and cost counts from a result event, as reported; never estimated."""
    raw = event.get("usage")
    usage: Dict[str, Any] = raw if isinstance(raw, dict) else {}
    raw = usage.get("output_tokens_details")
    details: Dict[str, Any] = raw if isinstance(raw, dict) else {}
    got = {k: usage.get(k) for k in USAGE_FIELDS[:4]}
    got["thinking_tokens"] = details.get("thinking_tokens")
    got["num_turns"] = event.get("num_turns")
    got["total_cost_usd"] = event.get("total_cost_usd")
    # Only numbers count: a string or a nested object in a field is not a count.
    return {k: v if isinstance(v, (int, float)) and not isinstance(v, bool) else None for k, v in got.items()}


@dataclass
class Transcript:
    """What the driver needs from one transcript."""

    served: List[str] = field(default_factory=list)     # sorted distinct serving models
    reply: Optional[str] = None                          # the result event's `result` text
    is_error: bool = False                               # the result event reported an error
    limit: Optional[str] = None                          # the stop line for a usage limit, if any
    rejected: Optional[Dict[str, Any]] = None            # rate_limit_info of the first `rejected` event
    hooks: List[str] = field(default_factory=list)       # hook_started names (user setup ran)
    user_plugins: List[str] = field(default_factory=list)  # init event plugins that are not built in
    # init event MCP servers: the session passes --strict-mcp-config with none, so any listed came from a setting
    mcp_servers: List[str] = field(default_factory=list)
    init_tools: Optional[List[str]] = None               # the init event's tool list; None when no init event
    tools_used: List[str] = field(default_factory=list)  # every tool_use name, in order
    # Each Read call's (file_path, pages or None), by tool_use id, and the ids
    # whose result was an error (such a read covered nothing).
    reads: Dict[str, Tuple[str, Optional[str]]] = field(default_factory=dict)
    # Each Read call's (offset, limit), by tool_use id, None where not given,
    # for the Markdown input modes' line-coverage check.
    read_lines: Dict[str, Tuple[Optional[int], Optional[int]]] = field(default_factory=dict)
    failed_tool_ids: Set[str] = field(default_factory=set)
    bash_commands: List[str] = field(default_factory=list)
    # The target of every Write, Edit, MultiEdit or NotebookEdit call, as given, in order.
    writes: List[str] = field(default_factory=list)
    has_result: bool = False
    subtype: Optional[str] = None                        # the result event's subtype, e.g. error_max_turns
    # What showed the safety check stopped the session, None when nothing did.
    refusal: Optional[str] = None
    # The authentication error's text when `claude` is not logged in, else None.
    auth: Optional[str] = None
    # The result event's usage, the experiment manifest's token fields. A field the event lacks stays None.
    usage: Dict[str, Any] = field(default_factory=lambda: dict.fromkeys(USAGE_FIELDS))
    # `timed out after N minutes` when run_claude stopped the session at its timeout.
    timeout: Optional[str] = None

    def clean(self, exit_code: Optional[int]) -> bool:
        """The session ended well: a result event that is not an error, and exit code 0."""
        return self.has_result and not self.is_error and exit_code == 0 and self.timeout is None

    def ending(self, exit_code: Optional[int]) -> str:
        """How an unclean session ended, for the failure reason."""
        if self.timeout is not None:
            return self.timeout
        if not self.has_result:
            return f"session ended without a result event (exit {exit_code})"
        if self.is_error:
            return f"session ended in error ({self.subtype or 'is_error'}, exit {exit_code})"
        return f"session exited with code {exit_code}"


def _text_of(message: Dict[str, Any]) -> str:
    """All text blocks of an assistant message, joined."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    parts = [c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text"]
    return "\n".join(parts)


def _limit_match(text: str) -> Optional[str]:
    match = LIMIT_PATTERN.search(text or "")
    if match is None:
        return None
    # Keep the surrounding line so the report shows what was matched, not just the keyword.
    start = text.rfind("\n", 0, match.start()) + 1
    end = text.find("\n", match.end())
    return text[start:end if end >= 0 else len(text)].strip()[:300]


def _auth_match(text: str) -> Optional[str]:
    """The line holding "Failed to authenticate", or None."""
    at = (text or "").find(AUTH_TEXT)
    if at < 0:
        return None
    end = text.find("\n", at)
    return text[at:end if end >= 0 else len(text)].strip()[:300]


def _result_error_text(event: Dict[str, Any]) -> str:
    """Error-bearing fields of a result event, as one string."""
    parts = [str(event.get("result") or ""), str(event.get("subtype") or "")]
    for key in ("error", "errors"):
        value = event.get(key)
        if value:
            parts.append(json.dumps(value) if not isinstance(value, str) else value)
    return "\n".join(parts)


def reset_local(resets_at: Any) -> Optional[str]:
    """`resetsAt` (Unix seconds) as local time with its zone, e.g. 2026-10-21 02:40 EDT; None if unusable."""
    if not isinstance(resets_at, (int, float)) or isinstance(resets_at, bool):
        return None
    try:
        return datetime.fromtimestamp(resets_at).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    except (OverflowError, OSError, ValueError):
        return None


def rejected_line(info: Dict[str, Any], text: Optional[str] = None) -> str:
    """The report's stop line for a `rejected` event: the window, the local reset time, and the
    session's own message when there is one."""
    window = info.get("rateLimitType") or "unknown"
    when = reset_local(info.get("resetsAt"))
    line = f"{window} window rejected" + (f", resets {when}" if when else "")
    return f"{line}: {text}" if text else line


def _user_plugins(event: Dict[str, Any]) -> List[str]:
    """Plugins in a `system` init event, minus Claude Code's own (path `builtin`, source `...@builtin`)."""
    names = []
    for p in event.get("plugins") or []:
        if not isinstance(p, dict):
            continue
        if p.get("path") == "builtin" or str(p.get("source") or "").endswith("@builtin"):
            continue
        names.append(str(p.get("source") or p.get("name") or "?"))
    return names


def setup_warning(t: Transcript) -> Optional[str]:
    """The user's own setup showed up in the session (its hooks or plugins would add to every session)."""
    parts = []
    if t.hooks:
        parts.append(f"hooks ran ({', '.join(sorted(set(t.hooks)))})")
    if t.user_plugins:
        parts.append(f"user plugins loaded ({', '.join(t.user_plugins)})")
    if t.mcp_servers:
        parts.append(f"MCP servers configured ({', '.join(t.mcp_servers)})")
    return "; ".join(parts) or None


def _tool_uses(message: Dict[str, Any], out: Transcript) -> None:
    content = message.get("content")
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            out.tools_used.append(str(block.get("name") or "?"))
            given = block.get("input")
            if block.get("name") == "Read" and isinstance(given, dict) and isinstance(given.get("file_path"), str):
                pages = given.get("pages")
                tool_id = str(block.get("id") or len(out.reads))
                out.reads[tool_id] = (given["file_path"], str(pages) if pages not in (None, "") else None)
                out.read_lines[tool_id] = (_count(given.get("offset")), _count(given.get("limit")))
            target = _write_target(block.get("name"), given)
            if target is not None:
                out.writes.append(target)
            command = given.get("command") if isinstance(given, dict) and block.get("name") == "Bash" else None
            if isinstance(command, str):
                out.bash_commands.append(command)


# The tools that write a file, and the input field naming it.
WRITE_TARGETS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}


def _write_target(name: Any, given: Any) -> Optional[str]:
    """The file a writing tool call targets, None for any other call."""
    field_name = WRITE_TARGETS.get(str(name))
    if field_name is None or not isinstance(given, dict):
        return None
    target = given.get(field_name)
    return target if isinstance(target, str) else ""


def _count(value: Any) -> Optional[int]:
    """A Read call's offset or limit as an integer, None when absent or not a number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def _tool_errors(event: Dict[str, Any], out: Transcript) -> None:
    """The tool_use ids whose tool_result came back as an error."""
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
            out.failed_tool_ids.add(str(block.get("tool_use_id")))


def _injected_refusal(event: Dict[str, Any]) -> bool:
    """A user event whose own text (not a tool result) is the CLI's safety-classifier message."""
    content = (event.get("message") or {}).get("content")
    if isinstance(content, str):
        return REFUSAL_TEXT in content
    return any(isinstance(c, dict) and c.get("type") == "text" and REFUSAL_TEXT in str(c.get("text") or "")
               for c in content or [])


def refusal_event_text(event: Dict[str, Any]) -> str:
    """One line for a refusal system event: which event, the models and the category when given."""
    parts = [str(event.get("subtype"))]
    if event.get("original_model"):
        parts.append(f"from {event['original_model']}")
    if event.get("fallback_model"):
        parts.append(f"to {event['fallback_model']}")
    if event.get("api_refusal_category"):
        parts.append(f"category {event['api_refusal_category']}")
    return " ".join(parts)


def is_fallback_line(line: bytes) -> bool:
    """A raw stream line that is a `model_refusal_fallback` system event (read while the session runs)."""
    if FALLBACK_EVENT.encode() not in line:
        return False
    try:
        event = json.loads(line)
    except ValueError:
        return False
    return isinstance(event, dict) and event.get("type") == "system" and event.get("subtype") == FALLBACK_EVENT


def read_transcript(text: str) -> Transcript:
    """Parse a transcript's text. Never raises on malformed lines; they count as stderr."""
    out = Transcript()
    models = set()
    synthetic: Optional[str] = None     # the first <synthetic> message, quoted in a rejected stop line
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if not isinstance(event, dict):
            # stderr shares the file: a CLI-level limit or HTTP error can only show up here. A line that
            # opens like an event but does not parse is an event cut short by a kill: paper text, not
            # stderr, so it is never limit-matched.
            if not line.lstrip().startswith("{"):
                out.limit = out.limit or _limit_match(line)
                out.auth = out.auth or _auth_match(line)
            continue
        kind = event.get("type")
        if kind in (TIMEOUT_EVENT, OLD_TIMEOUT_EVENT):
            out.timeout = f"timed out after {event.get('minutes')} minutes"
            continue
        if event.get("error") == AUTH_ERROR and out.auth is None:
            # The text, when the event carries one, says more than the code (e.g. "OAuth session expired").
            message = event.get("message")
            out.auth = _auth_match(_text_of(message)) if isinstance(message, dict) else None
            out.auth = out.auth or AUTH_ERROR
        if kind == "rate_limit_event":
            info = event.get("rate_limit_info")
            if isinstance(info, dict) and info.get("status") == "rejected" and out.rejected is None:
                out.rejected = info
        elif kind == "user":
            _tool_errors(event, out)
            if out.refusal is None and _injected_refusal(event):
                out.refusal = f"safety check stopped the session ({REFUSAL_TEXT})"
        elif kind == "system":
            if event.get("subtype") in REFUSAL_EVENTS:
                # The event names the models and category, so it replaces the plainer injected-message line.
                if out.refusal is None or REFUSAL_TEXT in out.refusal:
                    out.refusal = f"safety check stopped the session ({refusal_event_text(event)})"
            elif event.get("subtype") == "hook_started":
                out.hooks.append(str(event.get("hook_name") or event.get("hook_event") or "?"))
            elif event.get("subtype") == "init":
                out.user_plugins = _user_plugins(event)
                out.mcp_servers = [str(m.get("name") or "?") for m in event.get("mcp_servers") or []
                                   if isinstance(m, dict)]
                out.init_tools = [str(t) for t in event.get("tools") or []]
        elif kind == "assistant":
            message = event.get("message") or {}
            model = message.get("model")
            if model == SYNTHETIC:
                text = _text_of(message)
                synthetic = synthetic or text.strip() or None
                out.limit = out.limit or _limit_match(text)
                out.auth = out.auth or _auth_match(text)
            elif model:
                models.add(model)
            _tool_uses(message, out)
        elif kind == "result":
            out.has_result = True
            out.usage = _usage(event)
            out.reply = event.get("result") if isinstance(event.get("result"), str) else None
            subtype = str(event.get("subtype") or "")
            out.subtype = subtype or None
            out.is_error = bool(event.get("is_error")) or subtype.startswith("error")
            if out.is_error:
                out.limit = out.limit or _limit_match(_result_error_text(event))
                out.auth = out.auth or _auth_match(_result_error_text(event))
    out.served = sorted(models)
    if out.timeout is not None:
        # A session stopped at its timeout failed: not a usage limit, whatever it printed on the way.
        out.limit, out.rejected = None, None
    if out.rejected is not None:
        # The status is the signal; the text match only stands in when no event says so.
        out.limit = rejected_line(out.rejected, synthetic)
    return out


def replied_failed(t: Transcript) -> Optional[str]:
    """The skill's `FAILED: <reason>` line, if that is what it replied."""
    reply = (t.reply or "").strip()
    return reply if reply.startswith("FAILED:") else None
