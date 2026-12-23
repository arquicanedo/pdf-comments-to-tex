"""Pull annotations and text geometry out of a PDF.

Two sources, because neither alone is enough. `pypdf` gives the annotation
objects (what the reviewer wrote, and the quads it covers) but no text. Poppler's
`pdftotext -bbox-layout` gives word and line boxes but knows nothing about
annotations. Intersecting them is what turns a highlight into the words under it.

The coordinate systems disagree and that is the one thing to get right here:
Poppler reports boxes with the origin at the TOP left, PDF annotations use the
BOTTOM left, so every annotation y is flipped through the page height before it
can be compared with a word box.

Each annotation yields two things, and the second matters more than it looks. The
**anchor** is what the reviewer marked. The **contexts** are progressively wider
character windows centred on that mark, and they are what make a one-word
highlight locatable: "matched" appears twenty times, the text around this
particular "matched" appears once.

The window is centred on the mark rather than being the line containing it,
because a typeset line break falls wherever justification puts it. A mark sitting
at the end of a line would get context on only one side, and a mark on a short
last-line-of-paragraph would get almost none. Centring also means the window
crosses the line break freely, which costs nothing: the source has no break
there, so the reduced text is contiguous either way.
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from pypdf import PdfReader

__all__ = ['Annotation', 'read_annotations', 'read_text_lines', 'PopplerMissing']

# Preview saves incrementally and leaves stale xref entries, which pypdf reports
# as "Ignoring wrong pointing object". Harmless, and noisy enough to read as a
# failure when it is not.
logging.getLogger('pypdf').setLevel(logging.ERROR)

XH = '{http://www.w3.org/1999/xhtml}'
PAD = 1.5          # points of slack, so a tight highlight still covers its words
SKIP = {'Link', 'Popup'}

# Half-widths, in characters, of the context windows offered around a mark.
# Narrow first: the least context that disambiguates is the least likely to span
# something the reduction removes (inline math, a cross-reference), so the
# matcher takes the narrowest window that resolves uniquely rather than the most
# informative one.
CONTEXT_RADII = (25, 60, 140)


class PopplerMissing(RuntimeError):
    pass


@dataclass
class Box:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str


@dataclass
class Annotation:
    index: int
    page: int
    subtype: str
    author: str | None
    note: str
    anchor: str            # the marked words, or the nearest line for a bare note
    contexts: list[str]    # widening character windows centred on the mark
    exact: bool            # True when the anchor came from quads rather than proximity
    warnings: list[str] = field(default_factory=list)


def _layout(path: str) -> tuple[dict[int, list[Box]], dict[int, list[Box]]]:
    """Per page, word boxes and line boxes, both in top-left points."""
    if shutil.which('pdftotext') is None:
        raise PopplerMissing(
            "pdftotext not found. It ships with Poppler and is required to read "
            "text geometry.\n"
            "  macOS:         brew install poppler\n"
            "  Debian/Ubuntu: apt install poppler-utils\n"
            "  Fedora:        dnf install poppler-utils"
        )
    # Bytes, not text=True. Poppler emits UTF-8; `text=True` would decode with
    # the LOCALE codec, which on a Western Windows install is cp1252, and 0x81
    # and 0x9d are undefined there. A closing curly quote is E2 80 9D, so this
    # raised UnicodeDecodeError before reaching the parser on 17 of the 28 papers
    # in the corpus this was checked against: not an edge case, an ordinary one.
    # ElementTree decodes bytes itself, honouring an XML declaration if one ever
    # appears (Poppler currently emits none and its output is UTF-8 regardless).
    try:
        xml = subprocess.run(
            ['pdftotext', '-bbox-layout', path, '-'],
            capture_output=True, check=True).stdout
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode('utf-8', 'replace').strip()
        raise PopplerMissing(f'pdftotext failed on {path}: {err}') from e

    # pdftotext copies a glyph's text mapping into the XML unescaped, and some math fonts map glyphs to
    # control characters (newtxmath's extensible delimiters come out as U+0001-U+0003), which XML 1.0
    # forbids, so the parse fails on the whole document. Drop them: they carry no words to match.
    xml = re.sub(rb'[\x00-\x08\x0b\x0c\x0e-\x1f]', b'', xml)

    words: dict[int, list[Box]] = {}
    lines: dict[int, list[Box]] = {}
    for i, page in enumerate(ET.fromstring(xml).iter(XH + 'page'), 1):
        words[i] = [
            Box(float(w.get('xMin')), float(w.get('yMin')),
                float(w.get('xMax')), float(w.get('yMax')), w.text or '')
            for w in page.iter(XH + 'word')
        ]
        # Lines are recorded as index ranges into the flat word list, not as
        # separate text, so a mark found by proximity can still be centred in the
        # same word stream a mark found by quads is.
        lines[i] = []
        k = 0
        for ln in page.iter(XH + 'line'):
            n_words = sum(1 for _ in ln.iter(XH + 'word'))
            lines[i].append((k, k + n_words,
                             Box(float(ln.get('xMin')), float(ln.get('yMin')),
                                 float(ln.get('xMax')), float(ln.get('yMax')), '')))
            k += n_words
    return words, lines


def _quad_rects(quads: list[float], height: float) -> list[tuple[float, float, float, float]]:
    """Annotation quads as top-left rectangles, padded."""
    rects = []
    for i in range(0, len(quads) - 7, 8):
        xs, ys = quads[i:i + 8:2], quads[i + 1:i + 8:2]
        rects.append((min(xs) - PAD, height - max(ys) - PAD,
                      max(xs) + PAD, height - min(ys) + PAD))
    return rects


def _covered(rects, words: list[Box]) -> list[int]:
    """Indices of the words whose centre falls inside any rectangle."""
    hits = []
    for i, w in enumerate(words):
        cx, cy = (w.x0 + w.x1) / 2, (w.y0 + w.y1) / 2
        for (l, t, r, b) in rects:
            if l <= cx <= r and t <= cy <= b:
                hits.append(i)
                break
    return hits


def _nearest_line(rect: list[float], lines, height: float) -> tuple[int, int] | None:
    """Word index range of the line nearest an annotation carrying no quads."""
    if not lines:
        return None
    cx = (rect[0] + rect[2]) / 2
    cy = height - (rect[1] + rect[3]) / 2

    def dist(entry) -> float:
        _lo, _hi, ln = entry
        lx = min(max(cx, ln.x0), ln.x1)
        ly = min(max(cy, ln.y0), ln.y1)
        return ((cx - lx) ** 2 + (cy - ly) ** 2) ** 0.5

    lo, hi, _ = min(lines, key=dist)
    return lo, hi


def _window(words: list[Box], lo: int, hi: int, radius: int) -> str:
    """The marked words plus up to `radius` characters of text on either side.

    Expansion is by whole words outward from the mark, so a window never ends
    mid-word and never depends on where the typesetter broke the line.
    """
    left, budget = lo, radius
    while left > 0 and budget > 0:
        left -= 1
        budget -= len(words[left].text) + 1
    right, budget = hi, radius
    while right < len(words) and budget > 0:
        budget -= len(words[right].text) + 1
        right += 1
    return ' '.join(w.text for w in words[left:right])


def _line_span(lines, lo: int, hi: int) -> tuple[int, int] | None:
    """Word index range of every typeset line the mark touches."""
    touched = [(a, b) for (a, b, _box) in lines if a < hi and b > lo]
    if not touched:
        return None
    return min(a for a, _ in touched), max(b for _, b in touched)


def _contexts(words: list[Box], lines, lo: int, hi: int) -> list[str]:
    """The context ladder: windows centred on the mark, plus its typeset line.

    Both are needed and neither subsumes the other. A centred window is balanced
    around the mark and does not care where the line broke, which is what a mark
    at the end of a line needs. But a window also runs into things a typeset line
    never contains: a running header, a page number, the "Figure 3:" a caption
    generates. None of those exist in the source, so a window that reaches one
    stops matching. The line rung is immune to that because it is one contiguous
    run of prose.

    Offering both and letting the matcher take whichever resolves uniquely is
    worth four percentage points of confident answers on the corpus this was
    tuned against, versus windows alone.

    Sorted by length so "narrowest that resolves" remains well defined.
    """
    out: list[str] = []
    spans = [(lo, hi, r) for r in CONTEXT_RADII]
    cand = [_clean(_window(words, a, b, r)) for (a, b, r) in spans]
    ls = _line_span(lines, lo, hi)
    if ls is not None:
        cand.append(_clean(' '.join(w.text for w in words[ls[0]:ls[1]])))
    for c in sorted({c for c in cand if c}, key=len):
        out.append(c)
    return out


def _clean(s: str) -> str:
    return re.sub(r'\s+', ' ', s).strip()


def read_annotations(path: str) -> list[Annotation]:
    reader = PdfReader(path)
    words, lines = _layout(path)
    out: list[Annotation] = []
    n = 0

    for pno, page in enumerate(reader.pages, 1):
        height = float(page.mediabox.height)
        # The y-flip assumes an upright page. A rotated one needs its axes
        # swapped, and silently returning wrong coordinates would be worse than
        # saying so.
        rotate = int(page.get('/Rotate') or 0) % 360
        page_warn = [f'page {pno} is rotated {rotate} degrees; '
                     'coordinates may be wrong'] if rotate else []

        for ref in (page.get('/Annots') or []):
            try:
                a = ref.get_object()
            except Exception:
                continue
            sub = str(a.get('/Subtype', '')).lstrip('/')
            if sub in SKIP:
                continue
            n += 1
            pwords = words.get(pno, [])
            quads = a.get('/QuadPoints')
            span: tuple[int, int] | None = None
            exact = True

            if quads:
                rects = _quad_rects([float(q) for q in quads], height)
                idx = _covered(rects, pwords)
                if idx:
                    span = (idx[0], idx[-1] + 1)
                else:
                    # A highlight can legitimately cover no word centre: a mark on
                    # a single punctuation character (a stray colon, a comma) is a
                    # normal review gesture and one of the commonest reasons to
                    # annotate at all. Fall back to the nearest line so the comment
                    # stays locatable instead of being dropped for being precise.
                    rect = [float(v) for v in (a.get('/Rect') or [0, 0, 0, 0])]
                    span = _nearest_line(rect, lines.get(pno, []), height)
                    exact = False
            else:
                rect = [float(v) for v in (a.get('/Rect') or [0, 0, 0, 0])]
                span = _nearest_line(rect, lines.get(pno, []), height)
                exact = False

            if span is None:
                anchor, contexts = '', []
            else:
                lo, hi = span
                anchor = _clean(' '.join(w.text for w in pwords[lo:hi]))
                contexts = _contexts(pwords, lines.get(pno, []), lo, hi)

            out.append(Annotation(
                index=n,
                page=pno,
                subtype=sub,
                author=str(a['/T']) if a.get('/T') else None,
                note=str(a.get('/Contents', '') or '').strip(),
                anchor=anchor,
                contexts=contexts,
                exact=exact,
                warnings=list(page_warn),
            ))
    return out


def read_text_lines(path: str) -> list[str]:
    """Every typeset line of text in the PDF, in reading order.

    Used by the self-check: a line of a document's own PDF is a probe whose
    correct answer is known to exist in the source, so the tool can be measured
    on any paper without anyone annotating anything first.
    """
    words, lines = _layout(path)
    out: list[str] = []
    for pno in sorted(words):
        pw = words[pno]
        for (lo, hi, _box) in lines.get(pno, []):
            t = _clean(' '.join(w.text for w in pw[lo:hi]))
            if t:
                out.append(t)
    return out
