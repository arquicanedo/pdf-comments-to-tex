"""Turn a marked phrase into a source line, and say how sure it is.

Both sides are already reduced to the same alphabet, so the base operation is an
ordinary substring search. What is left is the interesting part: an anchor is not
always unique, and it is not always present.

**Not unique.** Most annotations are a highlight on a single word, and a note
about terminology on "debounce" is the norm rather than the exception. A word
occurs everywhere; the text immediately around this particular occurrence does
not. So the caller supplies a ladder of widening windows centred on the mark, and
the **narrowest one that resolves uniquely** wins. Narrowest, not widest: every
extra character is another chance to span something the reduction removes, so the
least context that answers the question is the most likely to be intact.

**Not present.** The reduction removes math from the LaTeX source, but a PDF
renders `$n$` as the letter "n", which survives on the PDF side and has no
counterpart in the stream. A phrase spanning inline math therefore cannot match
whole. The longest prefix or suffix of it still can, and reporting the line that
part landed on is far more useful than reporting nothing, provided the result
says it is partial.

Every result carries the method that produced it. A line number a human will act
on should be honest about whether it was found or inferred.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .normalize import reduce_plain
from .texsource import TexSource

__all__ = ['Match', 'locate', 'MIN_RUN']

# Shortest reduced run allowed to place a comment on its own. Eight letters is
# about one ordinary word ("debounce"), below which a hit says nothing.
MIN_RUN = 8

# Enumerating occurrences of a very common run is wasted work; past this many the
# anchor is not going to identify anything by itself.
MAX_OCC = 64

# A partial match must also be a meaningful FRACTION of what was searched for, not
# merely long in absolute terms. Nine matching characters out of eighty-five is
# noise that lands somewhere arbitrary, and reporting it as a location is worse
# than reporting nothing: the reader has no way to see that it is junk. This is
# what separates a phrase broken by inline math (most of it survives) from text
# that is not in the LaTeX at all, such as a bibliography entry typeset from the
# .bbl, where only a stray word happens to coincide.
#
# Set from evidence, not taste. Over 85 partial matches across three builds of two
# papers, graded by --self-check:
#
#     threshold   kept  correct  accuracy   dropped
#           30%     85       37      44%          0
#           50%     74       37      50%         11
#           70%     51       36      71%         34
#           80%     43       32      74%         42
#
# The correct count is flat from 30% to 70%: every match admitted below 70% was
# wrong. Raising the bar there costs ONE right answer and removes thirty-four
# wrong ones. Past 70% the trade reverses and real answers start being lost.
#
MIN_PARTIAL_FRACTION = 0.70

# ...and an ABSOLUTE length, because coincidence does not scale. A fraction gate
# alone is blind to how long the surviving run actually is, and the chance that a
# run turns up somewhere unrelated depends on its length in characters, not on
# what share of the needle it represents.
#
# That blindness has a layout signature. A two-column paper sets lines of about 47
# reduced characters against a single column's 73, so 70% of a two-column line is
# barely 33 characters: short enough to appear almost anywhere. The same source
# typeset both ways scored 24% and 59% on this tier for exactly that reason.
#
# The two populations separate cleanly by length. Across three builds, the median
# matched run was 46 and 66 characters when the answer was right, and 32 and 30
# when it was wrong. Sweeping the bound over 64 partial matches:
#
#     min chars   kept  correct  accuracy   correct lost
#             0     64       43      67%               0
#            30     56       43      77%               0
#            35     50       43      86%               0
#            40     44       43      98%               0
#            45     37       36      97%               7
#
# Forty is a knee, not a preference: every wrong partial match in the sample was
# shorter than it, and nothing correct is given up to exclude them. Past it real
# answers start disappearing for no gain in accuracy.
MIN_PARTIAL_RUN = 40


@dataclass
class Match:
    file: Path
    line: int
    method: str        # how it was found, shown to the user
    confidence: str    # 'exact' | 'good' | 'weak'


def _occurrences(hay: str, needle: str, limit: int = MAX_OCC) -> list[int]:
    if not needle:
        return []
    out, i = [], hay.find(needle)
    while i >= 0 and len(out) < limit:
        out.append(i)
        i = hay.find(needle, i + 1)
    return out


def _longest_affix(hay: str, needle: str, prefix: bool) -> tuple[int, int]:
    """Longest prefix (or suffix) of `needle` occurring in `hay`, as (pos, length).

    Presence is monotone in length: if a run of length L is present, so is every
    shorter run at the same end. That makes this a binary search rather than a
    scan, which keeps it cheap on a needle that shares almost nothing with the
    source.
    """
    lo, hi, best = MIN_RUN, len(needle), (-1, 0)
    while lo <= hi:
        mid = (lo + hi) // 2
        frag = needle[:mid] if prefix else needle[len(needle) - mid:]
        pos = hay.find(frag)
        if pos >= 0:
            best = (pos, mid)
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _nearest(candidates: list[int], lo: int, hi: int) -> int:
    """The candidate inside [lo, hi], else the one closest to that span."""
    inside = [p for p in candidates if lo <= p <= hi]
    if inside:
        return inside[0]
    return min(candidates, key=lambda p: min(abs(p - lo), abs(p - hi)))


def locate(src: TexSource, anchor: str, contexts: str | list[str]) -> Match | None:
    """Best source position for `anchor`, using widening `contexts` to break ties."""
    hay = src.text
    a = reduce_plain(anchor)
    ladder = [contexts] if isinstance(contexts, str) else list(contexts)

    def hit(pos: int, method: str, confidence: str) -> Match:
        f, ln = src.locate(pos)
        return Match(f, ln, method, confidence)

    occ = _occurrences(hay, a) if len(a) >= MIN_RUN else []

    if len(occ) == 1:
        return hit(occ[0], 'anchor', 'exact')

    # Walk the ladder narrowest first and stop at the first window that pins a
    # single place. A wider window is not better, only more fragile.
    best: tuple[str, list[int]] | None = None
    for ctx in ladder:
        c = reduce_plain(ctx)
        if len(c) < MIN_RUN:
            continue
        found = _occurrences(hay, c)
        if len(found) == 1:
            best = (c, found)
            break
        if found and (best is None or len(found) < len(best[1])):
            best = (c, found)

    if len(occ) > 1:
        if best and len(best[1]) == 1:
            c, found = best
            return hit(_nearest(occ, found[0], found[0] + len(c)), 'anchor in context', 'good')
        return hit(occ[0], f'anchor, {len(occ)} matches', 'weak')

    # The anchor is absent. A window around it is longer and may still be intact.
    if best:
        c, found = best
        start = found[0]
        unique = len(found) == 1
        method = 'context' if unique else f'context, {len(found)} matches'
        if a:
            inner = hay.find(a, start, start + len(c))
            if inner >= 0:
                return hit(inner, method, 'good' if unique else 'weak')
        return hit(start, method, 'good' if unique else 'weak')

    # Nothing matched whole. Take the longest surviving run from either end,
    # which is what a phrase spanning inline math leaves behind.
    widest = reduce_plain(ladder[-1]) if ladder else ''
    for needle, label in ((a, 'partial anchor'), (widest, 'partial context')):
        if len(needle) < MIN_RUN:
            continue
        pre = _longest_affix(hay, needle, prefix=True)
        suf = _longest_affix(hay, needle, prefix=False)
        pos, length = pre if pre[1] >= suf[1] else suf
        if pos >= 0 and length >= max(MIN_PARTIAL_RUN, MIN_PARTIAL_FRACTION * len(needle)):
            return hit(pos, f'{label} ({length} of {len(needle)} chars)', 'weak')

    return None
