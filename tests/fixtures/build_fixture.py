#!/usr/bin/env -S uv run --quiet --with pypdf
"""Build the test fixture: a small multi-file paper, and an annotated PDF of it.

The annotations are synthesised rather than made by hand. A highlight is just a
`/QuadPoints` array over word boxes, and the boxes come from the same
`pdftotext -bbox-layout` the tool itself reads, so a highlight placed this way is
byte-identical in structure to one Preview or Skim would write. That keeps the
fixture reproducible and committable, and it lets a test assert the exact
`file:line` each mark should resolve to.

Regenerate with:  uv run tests/fixtures/build_fixture.py     (needs tectonic)
The outputs are committed, so running the tests does not need a TeX install.
"""
import json
import subprocess
import unicodedata
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (ArrayObject, DictionaryObject, FloatObject, NameObject,
                           NumberObject, TextStringObject)

HERE = Path(__file__).parent
PROJ = HERE / 'paper'
XH = '{http://www.w3.org/1999/xhtml}'

MAIN = r"""\documentclass{article}
\usepackage[T1]{fontenc}
\usepackage{amsmath}
\title{A Fixture Paper}
\author{Nobody}
\begin{document}
\maketitle

\section{Introduction}
\label{sec:intro}
This paper exists so a test can assert where a comment lands. The word
debounce appears here and also later, which makes it useless on its own
and is exactly why the containing line has to do the disambiguating.

\input{sections/method}

\input{sections/results}

\end{document}
"""

METHOD = r"""\section{Method}
\label{sec:method}
The method is \emph{deliberately} plain. A styling command splits this
sentence so that markup sits inside a phrase a reviewer might mark.

We write $n$ for the sample size, which means this sentence cannot match
whole against the source, because the letter n is typeset from math that
the reduction removes.

A citation like \cite{nobody2020} and a reference to
Section~\ref{sec:intro} both vanish from the source stream.
"""

RESULTS = r"""\section{Results}
\label{sec:results}
The debounce threshold was varied. This second occurrence is what makes
the bare word ambiguous across the project.

% This comment mentions debounce and must never be matched.
The final claim is stated plainly and appears exactly once anywhere.
"""


def write_project() -> None:
    (PROJ / 'sections').mkdir(parents=True, exist_ok=True)
    (PROJ / 'main.tex').write_text(MAIN)
    (PROJ / 'sections/method.tex').write_text(METHOD)
    (PROJ / 'sections/results.tex').write_text(RESULTS)


def build() -> Path:
    pdf = PROJ / 'main.pdf'
    subprocess.run(['tectonic', '-X', 'compile', 'main.tex', '--outdir', '.'],
                   cwd=PROJ, check=True, capture_output=True)
    return pdf


def word_boxes(pdf: Path):
    xml = subprocess.run(['pdftotext', '-bbox-layout', str(pdf), '-'],
                         capture_output=True, text=True, check=True).stdout
    pages = []
    for page in ET.fromstring(xml).iter(XH + 'page'):
        pages.append([(float(w.get('xMin')), float(w.get('yMin')),
                       float(w.get('xMax')), float(w.get('yMax')), (w.text or ''))
                      for w in page.iter(XH + 'word')])
    return pages


def _fold(s: str) -> str:
    """Letters only, lowercase, ligatures and accents resolved.

    The same reduction the tool uses. The fixture needs it for the same reason
    the tool does: this document really does typeset "final" as "ﬁnal" with a
    U+FB01 ligature, so a raw string comparison finds nothing.
    """
    out = []
    for ch in s:
        if ch.isalpha():
            for piece in unicodedata.normalize('NFKD', ch):
                if piece.isascii() and piece.isalpha():
                    out.append(piece.lower())
    return ''.join(out)


def find_run(words, phrase):
    """Index range of the first run of word boxes spelling `phrase`."""
    want = [_fold(w) for w in phrase.split()]
    for i in range(len(words) - len(want) + 1):
        if [_fold(w[4]) for w in words[i:i + len(want)]] == want:
            return i, i + len(want)
    raise SystemExit(f'fixture: phrase not found in PDF: {phrase!r}')


def highlight(page_height, boxes, note):
    quads = ArrayObject()
    xs, ys = [], []
    for (x0, y0, x1, y1, _t) in boxes:
        # back to bottom-left, the frame annotations use
        b0, b1 = page_height - y1, page_height - y0
        quads += [FloatObject(v) for v in (x0, b1, x1, b1, x0, b0, x1, b0)]
        xs += [x0, x1]; ys += [b0, b1]
    a = DictionaryObject()
    a.update({
        NameObject('/Type'): NameObject('/Annot'),
        NameObject('/Subtype'): NameObject('/Highlight'),
        NameObject('/Rect'): ArrayObject([FloatObject(min(xs)), FloatObject(min(ys)),
                                          FloatObject(max(xs)), FloatObject(max(ys))]),
        NameObject('/QuadPoints'): quads,
        NameObject('/Contents'): TextStringObject(note),
        NameObject('/T'): TextStringObject('fixture'),
        NameObject('/F'): NumberObject(4),
        NameObject('/C'): ArrayObject([FloatObject(1), FloatObject(1), FloatObject(0)]),
    })
    return a


# (phrase to mark, note, expected file, expected line)
MARKS = [
    ('deliberately plain', 'a phrase wrapped in styling markup',
     'sections/method.tex', 3),
    ('debounce threshold was varied', 'the second occurrence, not the first',
     'sections/results.tex', 3),
    ('final claim is stated plainly', 'unique anywhere in the project',
     'sections/results.tex', 7),
    ('sample size', 'the line around this one spans inline math',
     'sections/method.tex', 6),
]


def main() -> int:
    write_project()
    pdf = build()
    pages = word_boxes(pdf)
    reader = PdfReader(str(pdf))
    writer = PdfWriter()
    for p in reader.pages:
        writer.add_page(p)

    expected = []
    for phrase, note, exp_file, exp_line in MARKS:
        placed = False
        for pno, words in enumerate(pages):
            try:
                i, j = find_run(words, phrase)
            except SystemExit:
                continue
            height = float(reader.pages[pno].mediabox.height)
            page = writer.pages[pno]
            annot = highlight(height, words[i:j], note)
            arr = page.get(NameObject('/Annots'))
            if arr is None:
                page[NameObject('/Annots')] = ArrayObject([writer._add_object(annot)])
            else:
                arr.append(writer._add_object(annot))
            expected.append({'phrase': phrase, 'note': note,
                             'file': exp_file, 'line': exp_line, 'page': pno + 1})
            placed = True
            break
        if not placed:
            raise SystemExit(f'fixture: could not place {phrase!r}')

    out = HERE / 'annotated.pdf'
    with out.open('wb') as fh:
        writer.write(fh)
    (HERE / 'expected.json').write_text(json.dumps(expected, indent=2) + '\n')
    print(f'wrote {out} with {len(expected)} annotations')
    print(f'wrote {HERE / "expected.json"}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
