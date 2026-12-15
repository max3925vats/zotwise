"""Long tool results in parts.

Claude Code and the Claude app refuse a tool result above a size limit, and a long note, a big hub or the schema can
pass it. `paper`, `concept` and `schema` therefore return at most ASK_RESULT_CHARS of Markdown per call, cut at a
paragraph boundary where one falls in the second half of the part, otherwise at a line boundary (a table row is a
line), so no table row and no cite string is ever split. The joined parts are the whole text, byte for byte.
"""

from typing import List

from .common import Refusal

# One place to change: the most characters of Markdown in one part. The client refused results from 53,885
# characters up in run v1-012b, and a part has to fit a token cap we cannot read (dense tables and non-ASCII titles
# cost more tokens per character), so this is about a third of the smallest refusal.
ASK_RESULT_CHARS = 20_000
# Part 1 also carries the location lines and, for a concept, the cite list; it keeps at least this share of the
# limit for Markdown however long that header is, so a long header can never leave part 1 empty.
_MIN_SHARE = 4


def header_budget() -> int:
    """The most characters a part-1 header may take and still leave its Markdown share inside the part limit.

    Read at call time, so a changed ASK_RESULT_CHARS moves it too.
    """
    return ASK_RESULT_CHARS - ASK_RESULT_CHARS // _MIN_SHARE


def split_parts(text: str, limit: int, first_limit: int) -> List[str]:
    """`text` cut into parts of at most `limit` characters (`first_limit` for part 1) at boundaries.

    Only a single line longer than a part is ever cut mid-line, as there is no boundary inside it.
    """
    parts: List[str] = []
    rest = text
    while rest:
        cap = first_limit if not parts else limit
        if len(rest) <= cap:
            parts.append(rest)
            break
        window = rest[:cap]
        # A paragraph break in the second half of the window keeps paragraphs whole without tiny parts.
        cut = window.rfind("\n\n")
        cut = cut + 2 if cut >= cap // 2 else window.rfind("\n") + 1
        if cut <= 0:
            cut = cap   # one line longer than a part: no boundary to cut at
        parts.append(rest[:cut])
        rest = rest[cut:]
    return parts or [""]


def paged(markdown: str, part: int, header: str, next_call: str) -> str:
    """Part `part` of the Markdown, the header first on part 1 only, and a last line naming the next call.

    `next_call` is the call with `{n}` where the next part number goes, such as `paper("ABCD1234", part={n})`.

    Raises:
        Refusal: When `part` is outside 1 to the number of parts, naming that number.
    """
    first = max(ASK_RESULT_CHARS - len(header), ASK_RESULT_CHARS // _MIN_SHARE)
    parts = split_parts(markdown, ASK_RESULT_CHARS, first)
    total = len(parts)
    if not 1 <= part <= total:
        raise Refusal(f"part {part} does not exist: this result has {total} part{'s' if total != 1 else ''}")
    body = (header if part == 1 else "") + parts[part - 1]
    if total == 1:
        return body
    if part < total:
        tail = f"part {part} of {total}; call {next_call.format(n=part + 1)} for the next part"
    else:
        tail = f"part {part} of {total}, the last"
    return body + ("" if body.endswith("\n") else "\n") + "\n" + tail + "\n"


__all__ = ["ASK_RESULT_CHARS", "header_budget", "paged", "split_parts"]
