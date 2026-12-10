"""Small Markdown helpers shared by head and tail sections."""

import re
from typing import Any, List, Optional, Sequence, overload


# The closed set of escaped characters. Backslash first, so escapes added for the others are not re-escaped.
ESCAPE_SET = ("\\", "|", "*", "_", "`", "[", "]", "~")


@overload
def esc(value: str) -> str: ...
@overload
def esc(value: None) -> None: ...
@overload
def esc(value: Optional[str]) -> Optional[str]: ...
def esc(value: Optional[str]) -> Optional[str]:
    """Escape one interpolated string over the closed ESCAPE_SET.

    Decided by destination, never by content: callers skip it only for fields whose
    destination is math (expression, symbols[].symbol), for wikilink construction,
    and for markup the renderer emits itself. Escaping preserves what displays.
    """
    if value is None:
        return None
    for ch in ESCAPE_SET:
        value = value.replace(ch, "\\" + ch)
    return value


def etext(value: Any) -> Optional[str]:
    """text() then esc(): the form every prose destination uses."""
    return esc(text(value))


def code_span(value: str) -> str:
    """Inline code span. Content is not escaped: backslashes display literally inside
    code, so escaping would alter what shows. A fence longer than any backtick run in
    the content keeps the span closed."""
    longest = max((len(m) for m in re.findall(r"`+", value)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if value.startswith("`") or value.endswith("`") else ""
    return f"{fence}{pad}{value}{pad}{fence}"


def text(value: Any) -> Optional[str]:
    """Stringify a scalar; None and blank strings become None (nulls render as nothing)."""
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def heading(title: str, *confs: Optional[str]) -> str:
    """H2 with the ` *(inferred)*` suffix when any contributing _conf is `inferred`."""
    suffix = " *(inferred)*" if "inferred" in confs else ""
    return f"## {title}{suffix}"


def section(title_line: str, blocks: Sequence[Optional[str]]) -> Optional[str]:
    """Join non-empty blocks under a heading; return None when nothing renders."""
    body = [b for b in blocks if b]
    if not body:
        return None
    return "\n\n".join([title_line, *body])


def bullets(items: Any) -> Optional[str]:
    lines = [f"- {s}" for s in (etext(x) for x in items or []) if s]
    return "\n".join(lines) or None


def callout(kind: str, title: str, body_lines: List[str], collapsed: bool = False) -> str:
    """Obsidian callout. Every body line gets the `>` prefix, blank lines included."""
    fold = "-" if collapsed else ""
    out = [f"> [!{kind}]{fold} {title}"]
    for line in body_lines:
        for sub in line.split("\n"):
            out.append(f"> {sub}" if sub else ">")
    return "\n".join(out)


def cell(value: Any) -> str:
    """Table cell text: collapse newlines, then escape over ESCAPE_SET."""
    s = text(value) or ""
    return esc(" ".join(s.split()))
