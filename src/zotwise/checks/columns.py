"""Column-order reading of a page for the quote check.

Older two-column PDFs (Elsevier and Academic Press, 1996 to 2003) draw each baseline across both columns, often
as one `TJ` array whose column gap is a large negative offset. pypdf then reads the page line by line across both
columns, and its `visitor_text` gets the two columns' text of a baseline as one fragment, so the split cannot be
seen there. This module therefore cuts the page into pieces itself:

- the content stream is rewritten in memory (never saved): every text-show operator, and every `TJ` offset of
  `GAP_EM` em or more, starts a new piece, marked by an identity `cm`, which makes pypdf flush its text buffer;
- pypdf decodes the text of each piece as usual (fonts, maps, glyph names), so the column reading uses the same
  characters as the as-written reading;
- the position of each piece comes from a small text-state walk over the same operators, with the glyph widths of
  pypdf's font metrics, since pypdf's own text matrix does not advance over shown text.

`column_text` then applies the two-column rule to the pieces. Text drawn inside a form XObject is left out of the
column reading: its pieces have no position here. The as-written reading is unchanged.
"""

import logging
import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pypdf import PageObject
from pypdf.generic import ArrayObject, ContentStream, FloatObject, NameObject

logger = logging.getLogger(__name__)

GAP_EM = 1.0         # a TJ offset of 1 em or more is a gap between pieces, not a word space
BAND = 0.04          # the band around the page middle, as a share of the page width
MIN_SIDE = 0.30      # each column holds at least this share of the characters
MAX_SPAN = 0.10      # fragments spanning the band hold less than this share
LINE_TOL = 0.5       # pieces whose baselines differ by under half a font height share a line
JOIN_TOL = 0.15      # pieces closer than this many font heights are joined with no space

Matrix = Tuple[float, float, float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
SHOW_OPS = (b"Tj", b"TJ", b"'", b'"')


@dataclass(frozen=True)
class Fragment:
    """A piece of page text: start x and end x (from the page's left edge), baseline y, font height, text."""

    x: float
    y: float
    end: float
    height: float
    text: str


def _mult(m: Matrix, n: Matrix) -> Matrix:
    """m x n for PDF's row-vector matrices [a b c d e f]."""
    return (m[0] * n[0] + m[1] * n[2], m[0] * n[1] + m[1] * n[3],
            m[2] * n[0] + m[3] * n[2], m[2] * n[1] + m[3] * n[3],
            m[4] * n[0] + m[5] * n[2] + n[4], m[4] * n[1] + m[5] * n[3] + n[5])


def _chars(text: str) -> int:
    return sum(1 for ch in text if not ch.isspace())


# ---------------------------------------------------------------- the column rule


def _lines(frags: Sequence[Fragment]) -> List[List[Fragment]]:
    """Fragments grouped into lines top to bottom (PDF y grows upward), each line left to right."""
    lines: List[List[Fragment]] = []
    for f in sorted(frags, key=lambda f: (-f.y, f.x)):
        if lines and lines[-1][0].y - f.y < LINE_TOL * max(f.height, lines[-1][0].height, 1.0):
            lines[-1].append(f)
        else:
            lines.append([f])
    return [sorted(line, key=lambda f: f.x) for line in lines]


def _runs(frags: Sequence[Fragment]) -> List[Fragment]:
    """Pieces of one line closer than GAP_EM merged into runs: a title drawn word by word is one run, and the
    two halves of a baseline across the column gap are two."""
    runs: List[Fragment] = []
    for line in _lines(frags):
        for f in line:
            last = runs[-1] if runs else None
            if last is not None and last.y == line[0].y and f.x - last.end < GAP_EM * max(f.height, 1.0):
                runs[-1] = Fragment(last.x, last.y, max(last.end, f.end), max(last.height, f.height),
                                    last.text + f.text)
            else:
                runs.append(Fragment(f.x, line[0].y, f.end, f.height, f.text))
    return runs


def _render(frags: Sequence[Fragment]) -> str:
    out = []
    for line in _lines(frags):
        text = ""
        for i, f in enumerate(line):
            piece = f.text.replace("\n", " ")
            if i and f.x - line[i - 1].end >= JOIN_TOL * max(f.height, 1.0):
                text += " "
            text += piece
        out.append(text.strip())
    return "\n".join(t for t in out if t)


def column_text(fragments: Sequence[Fragment], page_width: float) -> Optional[str]:
    """The page in reading order, or None when it is not two columns.

    Two columns: at least 30% of the characters in runs that start right of the middle, at least 30% in runs
    that end left of it, and under 10% in runs spanning the band of 4% of the page width around it. Spanning
    runs (titles, full-width headers, wide tables) come first, then the left column, then the right, each top to
    bottom, a line break where the baseline changes.
    """
    frags = [f for f in fragments if f.text.strip()]
    total = sum(_chars(f.text) for f in frags)
    if not total or page_width <= 0:
        return None
    mid, half = page_width / 2, BAND * page_width / 2
    runs = _runs(frags)
    span = [r for r in runs if r.x < mid - half and r.end > mid + half]
    right = [r for r in runs if r.x >= mid]
    left = [r for r in runs if r.x < mid and r not in span]

    def share(group: List[Fragment], keep: Any = None) -> float:
        return sum(_chars(r.text) for r in group if keep is None or keep(r)) / total
    if share(right) < MIN_SIDE or share(left, lambda r: r.end <= mid) < MIN_SIDE or share(span) >= MAX_SPAN:
        return None
    return "\n".join(t for t in (_render(span), _render(left), _render(right)) if t)


# ---------------------------------------------------------------- pieces from a pypdf page


def _string_bytes(value: Any) -> bytes:
    raw = getattr(value, "original_bytes", None)
    if isinstance(raw, bytes):
        return raw
    return str(value).encode("latin-1", "replace")


class _Positions:
    """The text state of PDF 32000-1 section 9.3 and 9.4, enough to place each piece: CTM stack, text and line
    matrices, font and size, character and word spacing, horizontal scaling, leading."""

    def __init__(self, fonts: Dict[str, Any]):
        self.fonts = fonts
        self.ctm: Matrix = IDENTITY
        self.stack: List[Tuple[Matrix, Any, float, float, float, float, float]] = []
        self.tm: Matrix = IDENTITY
        self.tlm: Matrix = IDENTITY
        self.font: Any = None
        self.two_byte = False
        self.size = 0.0
        self.tc = self.tw = 0.0
        self.th = 1.0
        self.tl = 0.0

    def point(self) -> Tuple[float, float, float]:
        """Device x and y of the text origin, and the font height there."""
        m = _mult(self.tm, self.ctm)
        return m[4], m[5], abs(self.size) * math.hypot(m[2], m[3])

    def _move(self, tx: float, ty: float) -> None:
        self.tlm = _mult((1.0, 0.0, 0.0, 1.0, tx, ty), self.tlm)
        self.tm = self.tlm

    def _advance(self, dx: float) -> None:
        self.tm = _mult((1.0, 0.0, 0.0, 1.0, dx, 0.0), self.tm)

    def show(self, value: Any) -> None:
        raw = _string_bytes(value)
        widths = getattr(self.font, "character_widths", None) or {"default": 500}
        step = 2 if self.two_byte else 1
        for i in range(0, len(raw) - step + 1, step):
            code = int.from_bytes(raw[i:i + step], "big")
            w = float(widths.get(chr(code), widths.get("default", 500))) / 1000
            space = self.tw if step == 1 and code == 32 else 0.0
            self._advance((w * self.size + self.tc + space) * self.th)

    def offset(self, n: float) -> None:
        self._advance(-n / 1000 * self.size * self.th)

    def apply(self, operands: List[Any], op: bytes) -> None:
        """Every operator but the show operators, which the caller splits into pieces."""
        try:
            nums = [float(o) for o in operands if isinstance(o, (int, float))]
        except (TypeError, ValueError):
            nums = []
        if op == b"q":
            self.stack.append((self.ctm, self.font, self.size, self.tc, self.tw, self.th, self.tl))
        elif op == b"Q" and self.stack:
            self.ctm, self.font, self.size, self.tc, self.tw, self.th, self.tl = self.stack.pop()
            self.two_byte = self._is_two_byte(self.font)
        elif op == b"cm" and len(nums) == 6:
            self.ctm = _mult((nums[0], nums[1], nums[2], nums[3], nums[4], nums[5]), self.ctm)
        elif op == b"BT":
            self.tm = self.tlm = IDENTITY
        elif op == b"Tf" and operands:
            self.font = self.fonts.get(str(operands[0]))
            self.two_byte = self._is_two_byte(self.font)
            self.size = nums[-1] if nums else self.size
        elif op == b"Tc" and nums:
            self.tc = nums[0]
        elif op == b"Tw" and nums:
            self.tw = nums[0]
        elif op == b"Tz" and nums:
            self.th = nums[0] / 100
        elif op == b"TL" and nums:
            self.tl = nums[0]
        elif op == b"Td" and len(nums) == 2:
            self._move(nums[0], nums[1])
        elif op == b"TD" and len(nums) == 2:
            self.tl = -nums[1]
            self._move(nums[0], nums[1])
        elif op == b"Tm" and len(nums) == 6:
            self.tm = self.tlm = (nums[0], nums[1], nums[2], nums[3], nums[4], nums[5])
        elif op == b"T*":
            self._move(0.0, -self.tl)

    @staticmethod
    def _is_two_byte(font: Any) -> bool:
        return getattr(font, "sub_type", "") == "Type0"


def _fonts(page: PageObject) -> Dict[str, Any]:
    """Font resource name -> pypdf font metrics, for the widths. A font pypdf cannot read gets the default."""
    # pypdf's Font is not exported; the version is pinned in uv.lock and the tests build real PDFs through it.
    from pypdf.generic._font import Font
    out: Dict[str, Any] = {}
    resources = page.get("/Resources")
    fonts = resources.get_object().get("/Font") if resources is not None else None
    if fonts is None:
        return out
    for name, ref in fonts.get_object().items():
        try:
            out[str(name)] = Font.from_font_resource(ref.get_object())
        except Exception as exc:  # noqa: BLE001  (a broken font dict can raise anything; widths then default)
            logger.debug("font %s metrics failed: %s: %s", name, type(exc).__name__, exc)
    return out


def _marker() -> List[Any]:
    """A fresh identity `cm` operand list: a no-op that makes pypdf flush its text, recognised by identity."""
    return [FloatObject(1), FloatObject(0), FloatObject(0), FloatObject(1), FloatObject(0), FloatObject(0)]


def page_fragments(page: PageObject) -> List[Fragment]:
    """The page's text as positioned pieces. The page's content is replaced in memory by the rewritten stream,
    so this is called after the as-written text has been read."""
    contents = page.get_contents()
    if contents is None:
        return []
    fonts = _fonts(page)
    pos = _Positions(fonts)
    ops: List[Tuple[List[Any], bytes]] = []
    starts: Dict[int, Tuple[float, float, float]] = {}   # id of a marker operand list -> piece start
    ends: Dict[int, float] = {}
    order: List[int] = []

    def begin() -> None:
        close()
        m = _marker()
        ops.append((m, b"cm"))
        starts[id(m)] = pos.point()
        order.append(id(m))

    def close() -> None:
        # Only the first call counts: it comes right after the piece's last glyph, before any move.
        if order:
            ends.setdefault(order[-1], pos.point()[0])

    for operands, op in ContentStream(contents, page.pdf).operations:
        if op not in SHOW_OPS:
            if op in (b"BT", b"ET", b"Td", b"TD", b"Tm", b"T*", b"Q", b"cm", b"Do"):
                close()
            pos.apply(operands, op)
            ops.append((operands, op))
            continue
        if op in (b"'", b'"'):
            close()
            if op == b'"' and len(operands) == 3:
                pos.apply([operands[0]], b"Tw")
                pos.apply([operands[1]], b"Tc")
            pos.apply([], b"T*")
        if op != b"TJ" or not operands or not isinstance(operands[0], list):
            begin()
            ops.append((operands, op))
            if operands:
                pos.show(operands[-1])
            close()
            continue
        begin()
        piece: List[Any] = []
        for el in operands[0]:
            if isinstance(el, (int, float)):
                if -float(el) >= GAP_EM * 1000 and piece:
                    ops.append(([ArrayObject(piece)], b"TJ"))
                    ops.append(([ArrayObject([el])], b"TJ"))
                    close()
                    pos.offset(float(el))
                    begin()
                    piece = []
                    continue
                pos.offset(float(el))
            else:
                pos.show(el)
            piece.append(el)
        ops.append(([ArrayObject(piece)], b"TJ"))
        close()

    rewritten = ContentStream(None, page.pdf)
    rewritten.operations = ops
    page[NameObject("/Contents")] = rewritten
    texts: Dict[int, str] = {}
    current: List[Optional[int]] = [None]

    def before(op: Any, args: Any, cm: Any, tm: Any) -> None:
        if op == b"Do":
            current[0] = -1                # XObject text has no position here: left out

    def after(op: Any, args: Any, cm: Any, tm: Any) -> None:
        if op == b"cm" and id(args) in starts:
            current[0] = id(args)

    def text(t: str, cm: Any, tm: Any, font: Any, size: Any) -> None:
        if current[0] is not None and current[0] != -1 and t:
            texts[current[0]] = texts.get(current[0], "") + t

    page.extract_text(visitor_operand_before=before, visitor_operand_after=after, visitor_text=text)
    left = float(page.mediabox.left)
    out = []
    for key in order:
        x, y, h = starts[key]
        t = texts.get(key, "")
        if t.strip():
            out.append(Fragment(x - left, y, max(ends.get(key, x), x) - left, h, t))
    return out


def page_columns(page: PageObject) -> Optional[str]:
    """The column reading of a pypdf page, or None (not two columns, or the stream could not be walked)."""
    try:
        return column_text(page_fragments(page), float(page.mediabox.width))
    # A parser walk on arbitrary content can raise almost anything; the page then has no column reading.
    except Exception as exc:  # noqa: BLE001
        logger.debug("column reading failed: %s: %s", type(exc).__name__, exc)
        return None
