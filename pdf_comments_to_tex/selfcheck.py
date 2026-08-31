"""Measure the mapping's accuracy on any paper, without needing any annotations.

The problem with trusting this tool on a new paper is that the mapping is
*inferred*. There is no oracle saying a comment belongs on line 88, so a wrong
answer looks exactly like a right one.

There is one source of probes with a known correct answer, though, and every
paper already has it: **its own PDF**. Each typeset line of the document came
from somewhere in the source, so feeding a line back in and asking where it came
from is a question whose answer can be checked. No reviewer, no annotations, no
waiting for someone to mark up a draft.

What that measures, and what it does not:

  * It DOES measure the reduction, the include expansion, the origin chain and
    the whole-line matching path, on this paper's own vocabulary and macros.
  * It does NOT measure the context ladder. A full typeset line is nearly always
    unique, so it resolves by anchor alone. The ladder only earns its keep on a
    short mark, which needs a human highlighting one word.
  * It CANNOT grade the ambiguous path honestly. When an anchor occurs many
    times the tool reports the first, and this check only asks whether the text
    is at the reported line, which any occurrence satisfies. So
    `anchor, N matches` scores 100% here and that number means nothing: on a real
    annotation the reviewer marked ONE occurrence and first-wins may be the wrong
    one. Only annotated comments can measure that path.
  * It does NOT measure anything if the source has changed since the PDF was
    built. Rebuild first, or the drift is reported as tool error.

The headline number is not coverage, it is **precision on confident answers**. A
tool that maps 70% and is right every time it says `exact` is more useful than
one that maps 95% and is quietly wrong a tenth of the time, because only the
first can be acted on without checking.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from pathlib import Path

from .locate import locate
from .normalize import reduce_plain
from .pdfside import read_text_lines
from .texsource import TexSource, expand_macros, strip_latex

__all__ = ['SelfCheckResult', 'self_check']

# Shortest probe worth using. A very short typeset line (a page number, a lone
# section number) carries no information and would only add noise.
MIN_PROBE = 20

# How far either side of the reported line to look when confirming. A typeset
# line can straddle a source line boundary, and stripping can pull text together
# from further apart, so the window is generous on purpose: this is checking that
# the answer is in the right PLACE, not that an offset is exact. The origin chain
# is what pins the offset, and it is checked separately below.
WINDOW = 4


@dataclass
class SelfCheckResult:
    probes: int = 0
    found: int = 0             # reported line's neighbourhood contains the probe
    partial: int = 0           # contains its opening but not the whole
    mismatch: int = 0          # reported a line, the text is not there
    unmapped: int = 0          # refused to answer
    by_confidence: dict = field(default_factory=dict)   # conf -> [correct, total]
    by_method: dict = field(default_factory=dict)      # method -> (correct, total)
    chain_ok: int = 0
    chain_total: int = 0
    chain_printed: int = 0     # offsets a macro printed, which this cannot grade
    examples: list = field(default_factory=list)        # (kind, method, probe)

    @property
    def precision_confident(self) -> float | None:
        """Of the answers labelled exact or good, how many were right."""
        ok = tot = 0
        for conf in ('exact', 'good'):
            c, t = self.by_confidence.get(conf, (0, 0))
            ok += c
            tot += t
        return ok / tot if tot else None

    @property
    def coverage(self) -> float:
        return (self.probes - self.unmapped) / self.probes if self.probes else 0.0


def _stripped_window(path: Path, line: int, cache: dict, macros: dict) -> str:
    """The source around `line`, put through the SAME pipeline the tool matched with.

    Comparing against the RAW source instead is the obvious mistake and it makes
    the tool look far worse than it is: every line holding any markup leaves the
    command names interleaved in the window, so a correct answer fails the check.

    Expansion has to happen here too, and for the same reason one level up. The
    matcher searched a stream where `\numval{key}{value}` had become "value", so
    a window where it is still both is a different document, and a right answer
    fails against it. `macros` comes from the whole project because a definition
    lives in the preamble and a call does not.
    """
    raw = cache.setdefault(path, path.read_text(errors='replace').splitlines())
    lo, hi = max(0, line - 1 - WINDOW), min(len(raw), line + WINDOW)
    # Joined with newlines, not spaces. A `%` comment runs to end of LINE, so a
    # window flattened with spaces lets one comment swallow every line after it,
    # and the correct answer then fails the check.
    win = expand_macros('\n'.join(raw[lo:hi]), macros)[0]
    return reduce_plain(strip_latex(win)[0])


def self_check(pdf: Path, src: TexSource, sample: int = 300,
               seed: int = 0) -> SelfCheckResult:
    """Round-trip this paper's own PDF text through the mapper and grade it."""
    r = SelfCheckResult()

    # The origin chain, independently of any matching: does every reduced offset
    # claim a line that really holds that character?
    rng = random.Random(seed)
    # A character a macro PRINTED is excluded, not forgiven. `\eg` puts "e.g."
    # into the stream and the source line holds `\eg`, so the predicate used here
    # -- the character appears on the line it claims -- cannot hold for it by
    # construction. The answer is still right: that IS the line to send a reader
    # to. Counting it would report a working chain as broken, which is worse than
    # not measuring it, because the flag is what makes this check usable in CI.
    r.chain_printed = len(src.synthetic)
    checkable = [i for i in range(len(src.text)) if i not in src.synthetic]
    if checkable:
        positions = rng.sample(checkable, min(2000, len(checkable)))
        cache: dict = {}
        for pos in positions:
            f, line = src.locate(pos)
            raw = cache.setdefault(f, f.read_text(errors='replace').splitlines())
            r.chain_total += 1
            if 1 <= line <= len(raw) and src.text[pos] in reduce_plain(raw[line - 1]):
                r.chain_ok += 1

    probes = [t for t in read_text_lines(str(pdf)) if len(reduce_plain(t)) >= MIN_PROBE]
    if len(probes) > sample:
        probes = random.Random(seed + 1).sample(probes, sample)

    cache = {}
    for t in probes:
        r.probes += 1
        m = locate(src, t, t)
        if m is None:
            r.unmapped += 1
            r.examples.append(('unmapped', '-', t))
            continue

        key = ''.join('N' if ch.isdigit() else ch for ch in m.method)

        a = reduce_plain(t)
        win = _stripped_window(m.file, m.line, cache, src.macros)
        if a in win:
            kind, correct = 'found', True
            r.found += 1
        elif a[:40] in win or a[-40:] in win:
            kind, correct = 'partial', True
            r.partial += 1
        else:
            kind, correct = 'mismatch', False
            r.mismatch += 1
            r.examples.append(('mismatch', m.method, t))

        ok, tot = r.by_confidence.get(m.confidence, (0, 0))
        r.by_confidence[m.confidence] = (ok + int(correct), tot + 1)
        mok, mtot = r.by_method.get(key, (0, 0))
        r.by_method[key] = (mok + int(correct), mtot + 1)

    return r


def format_report(r: SelfCheckResult, pdf: Path, src: TexSource) -> str:
    out = [f'self-check: {pdf.name} against {src.root.name}'
           + (f' (+{len(src.files) - 1} included)' if len(src.files) > 1 else ''),
           '']
    if r.chain_total:
        pct = r.chain_ok / r.chain_total
        flag = 'ok' if r.chain_ok == r.chain_total else 'BROKEN'
        out.append(f'  origin chain      {r.chain_ok}/{r.chain_total} offsets land on the '
                   f'right line  [{pct:.1%} {flag}]')
    if r.chain_printed:
        out.append(f'  macro expansion   {r.chain_printed} offsets printed by a macro, '
                   f'attributed to the call')
    out.append(f'  probes            {r.probes} typeset lines from the PDF')
    if not r.probes:
        out.append('\n  nothing to measure: no lines long enough in this PDF.')
        return '\n'.join(out)

    out += [
        '',
        f'  correct           {r.found:>5}  {r.found / r.probes:>6.1%}   text is at the reported line',
        f'  partly correct    {r.partial:>5}  {r.partial / r.probes:>6.1%}   opening is there, rest drifted',
        f'  WRONG             {r.mismatch:>5}  {r.mismatch / r.probes:>6.1%}   reported a line, text not there',
        f'  refused           {r.unmapped:>5}  {r.unmapped / r.probes:>6.1%}   said nothing (bibliography, etc.)',
        '',
        '  by confidence     correct / answered',
    ]
    for conf in ('exact', 'good', 'weak'):
        ok, tot = r.by_confidence.get(conf, (0, 0))
        if tot:
            out.append(f'    {conf:<14} {ok:>4} / {tot:<4}  {ok / tot:.1%}')

    p = r.precision_confident
    out += ['', '  by method        correct / used']
    for k, (ok, tot) in sorted(r.by_method.items(), key=lambda kv: -kv[1][1]):
        out.append(f'    {ok:>4} / {tot:<4} {ok / tot:>5.0%}  {k}')
    out += ['',
            f'  coverage          {r.coverage:.1%}  of probes got an answer']
    if p is not None:
        out.append(f'  PRECISION         {p:.1%}  of exact/good answers were right')
        out.append('')
        out.append('  Precision is the number that matters. Coverage can be traded for it;'
                   '\n  a confident wrong answer cannot be spotted by the reader.')
    if r.examples:
        out += ['', '  a few that did not land:']
        for kind, method, probe in r.examples[:8]:
            out.append(f'    [{kind}/{method}] {probe[:64]}')
    return '\n'.join(out)
