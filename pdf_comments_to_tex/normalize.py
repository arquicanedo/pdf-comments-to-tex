"""Reduce PDF text and LaTeX source to one shared alphabet.

The whole tool rests on this module. A PDF and the LaTeX that produced it never
agree character for character: ligatures, accent macros, markup between and
inside words, hyphenation at line breaks, `~` ties, `\\ref` expanding to a number
that appears nowhere in the source. Matching them directly means anticipating
every one of those differences as a special case, which is how you end up with a
matcher that fails on a paper you have not seen.

So instead of bridging the gap, delete it. Both sides are reduced to lowercase
ASCII letters with everything else dropped, including spaces:

    "the residual is bounded"        ->  "theresidualisbounded"
    "the \\emph{residual} is bounded"  ->  "theresidualisbounded"

Once both sides live in that alphabet the differences stop existing rather than
being handled, and matching is an ordinary substring search:

  * markup inside a word (`\\emph{high}lighted`) leaves no trace
  * a word dropped at a sloppy highlight edge shortens the needle, it does not
    break it, because there is no separator that has to line up
  * hyphenation at a line break ("hyphen-" + "ation") rejoins for free, since
    the hyphen and the newline are both simply gone
  * ligatures and accents fold via NFKD before the filter

Every function here returns the reduced text together with an origin list, where
`origin[i]` is the offset in the input that produced `out[i]`. That list is what
turns a match position back into a real line number, and it is why this cannot
just be a regex.
"""
from __future__ import annotations

import unicodedata

__all__ = ['reduce_text', 'reduce_plain']


def reduce_text(s: str, base: int = 0) -> tuple[str, list[int]]:
    """Reduce to lowercase ASCII letters, keeping each output char's origin.

    `base` is added to every recorded offset, so callers reducing a fragment of a
    larger document can report offsets in the document's frame.

    NFKD is applied per character rather than to the whole string, because a
    decomposition can expand one character into several ("ﬁ" -> "f", "i") and each
    piece must still point at the single input offset it came from. Normalising
    the whole string first would shift every offset after the first ligature.
    """
    out: list[str] = []
    origin: list[int] = []
    for i, ch in enumerate(s):
        if ch.isascii() and ch.isalpha():
            out.append(ch.lower())
            origin.append(base + i)
            continue
        # Everything else gets one chance to become ASCII letters via
        # decomposition: ligatures split, accented letters shed their combining
        # marks. Anything still not a plain letter is dropped.
        if ch.isalpha():
            for piece in unicodedata.normalize('NFKD', ch):
                if piece.isascii() and piece.isalpha():
                    out.append(piece.lower())
                    origin.append(base + i)
    return ''.join(out), origin


def reduce_plain(s: str) -> str:
    """`reduce_text` when the origin map is not needed (the PDF side)."""
    return reduce_text(s)[0]
