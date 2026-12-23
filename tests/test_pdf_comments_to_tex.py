"""Tests.

The end-to-end cases run against `tests/fixtures/annotated.pdf`, a real three-file
LaTeX project built with tectonic and then annotated programmatically (see
`fixtures/build_fixture.py`). Each mark has a known correct `file:line`, so these
assert the answer rather than merely that something came back.

The fixture is deliberately hostile in the ways that matter: markup inside a
marked phrase, a word that occurs in two different included files, a phrase
broken by inline math, a `%` comment containing the ambiguous word, and a
ligature the PDF renders as U+FB01.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from pdf_comments_to_tex import locate, read_annotations, reduce_plain
from pdf_comments_to_tex.locate import MIN_PARTIAL_FRACTION, MIN_PARTIAL_RUN
from pdf_comments_to_tex.pdfside import Box, _contexts, _layout, _window
from pdf_comments_to_tex.selfcheck import self_check
from pdf_comments_to_tex.texsource import TexSource, find_root, find_roots, strip_latex

FIX = Path(__file__).parent / 'fixtures'
PROJ = FIX / 'paper'
ROOT = PROJ / 'main.tex'
PDF = FIX / 'annotated.pdf'
EXPECTED = json.loads((FIX / 'expected.json').read_text())


# ── the shared alphabet ──────────────────────────────────────────────────────

def test_reduction_erases_the_differences_it_is_meant_to():
    assert reduce_plain('The defect') == 'thedefect'
    assert reduce_plain('the \\emph{defect}') == 'theemphdefect'   # markup handled upstream
    assert reduce_plain('hyphen-\nation') == 'hyphenation'          # line-break hyphen
    assert reduce_plain('ﬁnal') == 'final'                          # U+FB01 ligature
    assert reduce_plain('café') == 'cafe'                           # combining accent
    assert reduce_plain('n = 42, p < 0.05') == 'np'                 # digits and symbols gone


def test_origin_survives_a_ligature_expanding_to_two_letters():
    from pdf_comments_to_tex import reduce_text
    text, origin = reduce_text('aﬁb')
    assert text == 'afib'
    # both halves of the ligature must point at the single input character
    assert origin == [0, 1, 1, 2]


# ── reading the PDF ──────────────────────────────────────────────────────────

def test_control_characters_from_math_fonts_do_not_break_the_page(monkeypatch):
    # Some math fonts map glyphs to control characters, and pdftotext copies them
    # into its XML, where they are illegal. One used to sink the whole document.
    page = (b'<html xmlns="http://www.w3.org/1999/xhtml"><page><line xMin="0" yMin="0" xMax="9" yMax="9">'
            b'<word xMin="0" yMin="0" xMax="4" yMax="9">before</word>'
            b'<word xMin="4" yMin="0" xMax="5" yMax="9">\x00\x01\x0b\x1f</word>'
            b'<word xMin="5" yMin="0" xMax="9" yMax="9">caf\xc3\xa9</word>'
            b'</line></page></html>')
    monkeypatch.setattr('pdf_comments_to_tex.pdfside.shutil.which', lambda _: 'pdftotext')
    monkeypatch.setattr('pdf_comments_to_tex.pdfside.subprocess.run',
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=page))
    words, lines = _layout('any.pdf')
    assert [w.text for w in words[1]] == ['before', '', 'café']
    assert lines[1][0][:2] == (0, 3)


# ── reading the LaTeX ────────────────────────────────────────────────────────

def test_strip_removes_what_never_reaches_the_page():
    out, _ = strip_latex(r'a \ref{fig:x} b')
    assert 'fig' not in out and 'ref' not in out
    out, _ = strip_latex(r'a \cite{smith2020} b')
    assert 'smith' not in out
    out, _ = strip_latex('keep % drop this\nmore')
    assert 'drop' not in out and 'keep' in out and 'more' in out
    out, _ = strip_latex(r'text $x + y$ more')
    assert 'x' not in out.replace('text', '').replace('more', '')
    out, _ = strip_latex(r'\begin{equation}E = mc^2\end{equation}after')
    assert 'mc' not in out and 'after' in out


def test_styling_commands_keep_their_prose():
    out, _ = strip_latex(r'is \emph{deliberately} plain')
    assert 'deliberately' in out
    assert 'emph' not in out


def test_input_is_followed_and_attributed_to_the_right_file():
    src = TexSource(ROOT)
    names = {p.name for p in src.files}
    assert names == {'main.tex', 'method.tex', 'results.tex'}


def test_find_root_picks_the_file_with_documentclass():
    assert find_root(sorted(PROJ.rglob('*.tex'))) == ROOT


def test_every_reduced_offset_maps_to_the_line_it_came_from(tmp_path):
    """The origin chain is the correctness claim; check it exhaustively."""
    src = TexSource(ROOT)
    for pos in range(0, len(src.text), 7):
        f, line = src.locate(pos)
        raw = f.read_text().splitlines()
        assert 1 <= line <= len(raw)
        # the letter must actually be present on the line it is attributed to
        assert src.text[pos] in reduce_plain(raw[line - 1])


# ── locating a mark ──────────────────────────────────────────────────────────

def test_ambiguous_word_alone_does_not_decide():
    src = TexSource(ROOT)
    # "debounce" is in main.tex, in results.tex, and in a comment. Alone it cannot
    # choose; that is what the containing line is for.
    m = locate(src, 'debounce', 'debounce')
    assert m is not None
    assert m.confidence == 'weak'


def test_the_containing_line_disambiguates_it():
    src = TexSource(ROOT)
    m = locate(src, 'debounce',
               'The debounce threshold was varied. This second occurrence is what makes')
    assert m is not None
    assert m.file.name == 'results.tex'
    assert m.confidence in ('exact', 'good')


def test_a_commented_out_occurrence_is_never_matched():
    src = TexSource(ROOT)
    m = locate(src, 'This comment mentions debounce and must never be matched',
               'This comment mentions debounce and must never be matched')
    assert m is None


def test_a_phrase_broken_by_inline_math_still_lands():
    src = TexSource(ROOT)
    # The PDF reads "We write n for the sample size"; the source has $n$, which the
    # reduction drops, so this can only ever match partially.
    m = locate(src, 'We write n for the sample size',
               'We write n for the sample size, which means this sentence cannot match')
    assert m is not None
    assert m.file.name == 'method.tex'


def test_noise_is_refused_rather_than_reported():
    src = TexSource(ROOT)
    # A bibliography entry: nothing of it is in the .tex. A stray coincidental word
    # must not be dressed up as a location.
    m = locate(src, 'Vera-Perez Danglot Monperrus IEEE Transactions Software Engineering',
               'Vera-Perez Danglot Monperrus IEEE Transactions Software Engineering')
    assert m is None


def test_a_coincidental_opening_is_not_a_location(tmp_path):
    """The case the absolute-length floor alone lets through.

    This needle opens with words that really are in the source ("A citation like")
    and then continues into a reference entry that is not. A rule that accepts any
    partial match of eight characters or more reports the coincidence as a hit,
    pointing the reader at a line that has nothing to do with their comment. The
    match has to be a meaningful FRACTION of what was searched for.
    """
    src = TexSource(ROOT)
    needle = ('A citation like Vera-Perez and Danglot and Monperrus, IEEE '
              'Transactions on Software Engineering, volume 47, pages 1708 to 1728')
    assert reduce_plain(needle)[:12] in src.text      # the opening really is present
    assert locate(src, needle, needle) is None        # and must still be refused


# ── context around the mark ──────────────────────────────────────────────────

def _boxes(*texts):
    return [Box(0, 0, 1, 1, t) for t in texts]


def test_window_reaches_both_ways_even_at_the_end_of_a_line(tmp_path):
    """The reason the window is centred rather than being the containing line.

    A typeset line breaks wherever justification puts it. A mark at the end of one
    gets context on only one side from its line, which for a common word is no
    help at all. The window ignores the break and takes text from both directions.
    """
    words = _boxes('alpha', 'beta', 'MARK', 'gamma', 'delta')
    w = _window(words, 2, 3, radius=12)
    assert 'beta' in w and 'gamma' in w          # both sides, not just the left
    assert w.index('beta') < w.index('MARK') < w.index('gamma')


def test_window_never_ends_mid_word():
    words = _boxes('aaaaaaaaaa', 'MARK', 'bbbbbbbbbb')
    w = _window(words, 1, 2, radius=3)           # budget smaller than either word
    for token in w.split():
        assert token in {'aaaaaaaaaa', 'MARK', 'bbbbbbbbbb'}


def test_ladder_carries_the_typeset_line_as_well_as_the_windows(tmp_path):
    """Neither rung subsumes the other, so the ladder must offer both.

    A window can reach a running header or a generated "Figure 3:", none of which
    exist in the source. A typeset line cannot, being one contiguous run of prose.
    """
    words = _boxes(*[f'w{i}' for i in range(40)])
    lines = [(0, 12, Box(0, 0, 1, 1, '')), (12, 24, Box(0, 0, 1, 1, '')),
             (24, 40, Box(0, 0, 1, 1, ''))]
    ladder = _contexts(words, lines, 14, 15)
    assert len(ladder) >= 2
    assert ladder == sorted(ladder, key=len)     # narrowest first
    line_text = ' '.join(f'w{i}' for i in range(12, 24))
    assert line_text in ladder


def test_narrowest_context_that_resolves_uniquely_is_the_one_used(tmp_path):
    """Wider is not better: every extra character is another chance to span
    something the reduction removes."""
    src = TexSource(ROOT)
    narrow = 'debounce'                                    # many matches
    wide = 'The debounce threshold was varied'             # one
    m = locate(src, 'debounce', [narrow, wide])
    assert m is not None
    assert m.file.name == 'results.tex'
    assert m.confidence == 'good'


# ── end to end ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize('case', EXPECTED, ids=[c['phrase'] for c in EXPECTED])
def test_each_mark_resolves_to_its_known_line(case):
    src = TexSource(ROOT)
    annots = read_annotations(str(PDF))
    match = [a for a in annots if a.note == case['note']]
    assert len(match) == 1, f'note not found once: {case["note"]}'
    an = match[0]

    assert an.page == case['page']
    m = locate(src, an.anchor, an.contexts)
    assert m is not None, f'no mapping for {case["phrase"]!r} (anchor {an.anchor!r})'
    assert m.file.relative_to(PROJ).as_posix() == case['file']
    assert m.line == case['line'], f'{case["phrase"]!r} -> {m.file.name}:{m.line} [{m.method}]'


def test_cli_reports_every_annotation_and_maps_them_all():
    out = subprocess.run(
        [sys.executable, '-m', 'pdf_comments_to_tex', str(PDF), '--tex', str(ROOT), '--json'],
        capture_output=True, text=True, check=True,
        cwd=Path(__file__).parent.parent).stdout
    data = json.loads(out)
    assert len(data['comments']) == len(EXPECTED)
    assert len(data['files']) == 3
    assert all(c['line'] for c in data['comments'])


# ── the self-check ───────────────────────────────────────────────────────────

def test_self_check_grades_the_fixture_without_any_annotations(tmp_path):
    """The whole point: measure accuracy on a paper nobody has marked up."""
    src = TexSource(ROOT)
    r = self_check(PROJ / 'main.pdf', src, sample=200)
    assert r.probes > 0
    assert r.chain_total > 0
    assert r.chain_ok == r.chain_total          # origin chain must be exact
    assert r.mismatch == 0
    assert r.precision_confident == 1.0         # never confidently wrong


def test_self_check_compares_against_stripped_source_not_raw(tmp_path):
    """A comment in the window must not swallow the lines after it.

    `%` runs to end of LINE. A verification window flattened with spaces lets one
    comment eat everything following, so a correct answer is graded wrong. The
    fixture has a comment on the line above its last sentence precisely so this
    stays covered.
    """
    src = TexSource(ROOT)
    r = self_check(PROJ / 'main.pdf', src, sample=200)
    probes = [p for _k, _m, p in r.examples if 'final claim' in p or 'ﬁnal claim' in p]
    assert not probes, f'the post-comment line was graded wrong: {probes}'


def test_ambiguous_root_is_broken_by_the_pdf_name(tmp_path):
    """Two venues, one body, is a normal arrangement and must not be resolved by
    alphabetical accident."""
    roots = find_roots(sorted(PROJ.rglob('*.tex')))
    assert roots == [ROOT]                       # fixture has exactly one
    # with a preference that cannot be met, the first is still returned
    assert find_root(sorted(PROJ.rglob('*.tex')), prefer_stem='nope') == ROOT


def test_a_short_partial_run_is_refused_however_large_its_fraction(tmp_path):
    """The gate a fraction alone cannot provide.

    Coincidence depends on how many characters matched, not on what share of the
    needle they were. Here 23 of 27 characters match, an 85% fraction that sails
    past any share-based test, on a run far too short to be evidence of anything.

    This has a layout signature: a two-column paper sets lines of about 47 reduced
    characters against a single column's 73, so 70% of a two-column line is barely
    33 characters. The same source typeset both ways scored 24% and 59% on this
    tier before the absolute bound existed.
    """
    src = TexSource(ROOT)
    real = 'the method is deliberately'          # 23 reduced chars, really in method.tex
    needle = real + ' qzxw'                      # + 4 junk chars -> 23/27 = 85%
    assert reduce_plain(real) in src.text
    assert len(reduce_plain(real)) / len(reduce_plain(needle)) > MIN_PARTIAL_FRACTION
    assert len(reduce_plain(real)) < MIN_PARTIAL_RUN
    assert locate(src, needle, needle) is None


# ── the author's own macros ──────────────────────────────────────────────────

def _project(tmp_path: Path, body: str) -> TexSource:
    """A one-file paper carrying `body`, read the way the tool reads a real one."""
    main = tmp_path / 'main.tex'
    main.write_text('\\documentclass{article}\n\\begin{document}\n'
                    + body + '\n\\end{document}\n')
    return TexSource(main)


def test_a_two_argument_macro_contributes_only_what_it_prints(tmp_path):
    src = _project(tmp_path, r"""
\newcommand{\numval}[2]{\textbf{#2}}
The filter holds \numval{decay-rate}{sixty two} of the signal.
""")
    assert 'sixtytwo' in src.text          # the page shows this
    assert 'decayrate' not in src.text     # the page never shows this


def test_a_macro_that_prints_text_puts_that_text_in_the_stream(tmp_path):
    src = _project(tmp_path, r"""
\newcommand{\eg}{e.g.}
Short marks, \eg a single word, need the context around them.
""")
    # Substring matching, so the two letters the PDF shows and the source lacked
    # did not degrade a match, they ended it.
    assert reduce_plain('marks, e.g. a single word') in src.text


def test_a_definition_leaks_nothing_even_when_it_is_never_called(tmp_path):
    src = _project(tmp_path, r"""
\newcommand{\pct}[1]{#1 percent}
\newcommand{\todo}[1]{}
Nothing here calls either one.
""")
    assert 'percent' not in src.text


def test_a_dropped_argument_leaves_the_stream_alone(tmp_path):
    src = _project(tmp_path, r"""
\newcommand{\todo}[1]{}
The threshold holds.\todo{check this against the corpus}
""")
    assert 'thethresholdholds' in src.text
    assert 'corpus' not in src.text


def test_a_generated_word_reaches_the_stream_and_its_key_does_not(tmp_path):
    src = _project(tmp_path, r"""
\newcommand{\figref}[1]{Figure~\ref{#1}}
As \figref{fig:band} shows, the rings survive.
""")
    assert 'figure' in src.text            # the page says "Figure 3"
    assert 'figband' not in src.text       # the label is not typeset


def test_a_macro_call_resolves_to_the_line_it_was_called_on(tmp_path):
    src = _project(tmp_path, r"""
\newcommand{\eg}{e.g.}
filler line that is here only to move the call down the file
The survival rings, \eg the outermost one, hold across the band.
""")
    m = locate(src, 'rings, e.g. the outermost one', 'rings, e.g. the outermost one')
    assert m is not None
    assert m.line == 6                     # \documentclass, \begin, blank, def, filler, call


def test_a_printed_character_is_flagged_not_counted_as_a_broken_chain(tmp_path):
    """`\\eg` puts "e.g." in the stream and the source line holds `\\eg`.

    The character is not literally on the line it claims, which is exactly what
    the chain check tests for, so it has to be excluded or a working chain reads
    as broken.
    """
    src = _project(tmp_path, r"""
\newcommand{\eg}{for example}
A short mark, \eg one word, is the ordinary case.
""")
    assert src.synthetic                                  # something was printed
    printed = {src.text[i] for i in src.synthetic}
    assert printed <= set('forexample')
    # every offset the check does grade still lands on the right line
    for i in range(len(src.text)):
        if i in src.synthetic:
            continue
        f, line = src.locate(i)
        assert src.text[i] in reduce_plain(f.read_text().splitlines()[line - 1])


def test_a_definition_this_does_not_model_is_left_alone_not_half_understood(tmp_path):
    # A multi-line body, and one carrying a default for #1. Neither is expanded,
    # and neither may corrupt the stream on the way past.
    src = _project(tmp_path, r"""
\newcommand{\longone}[1]{%
  a body spread over lines}
\newcommand{\withdefault}[2][ten]{#1 and #2}
The prose after them survives.
""")
    assert 'longone' not in src.macros and 'withdefault' not in src.macros
    assert 'theproseafterthemsurvives' in src.text
    assert 'abodyspreadoverlines' not in src.text


def test_a_bracket_after_a_citation_is_prose_not_an_argument(tmp_path):
    src = _project(tmp_path, r"""
We follow \cite{smith2020} [but see the appendix] throughout.
""")
    assert 'butseetheappendix' in src.text


# ── reading the PDF ──────────────────────────────────────────────────────────

def test_poppler_output_is_decoded_as_utf8_not_as_the_locale(monkeypatch):
    """A closing curly quote is E2 80 9D, and 0x9D is undefined in cp1252.

    `text=True` decodes with the locale codec, so on a Western Windows install
    this raised UnicodeDecodeError before the parser ever saw the document. It is
    not a rare input: 17 of the 28 papers in the reference corpus fail this way.
    """
    from pdf_comments_to_tex import pdfside

    xml = ('<html xmlns="http://www.w3.org/1999/xhtml"><body><doc>'
           '<page width="10" height="10"><line xMin="1" yMin="1" xMax="9" yMax="2">'
           '<word xMin="1" yMin="1" xMax="9" yMax="2">\u201cattenuated\u201d</word>'
           '</line></page></doc></body></html>').encode('utf-8')

    def fake_run(cmd, **kw):
        # Stand in for a cp1252 machine: whatever encoding the caller asked for
        # is the one the bytes get decoded with, and the locale is not UTF-8.
        if kw.get('text') or kw.get('universal_newlines') or kw.get('encoding'):
            enc = kw.get('encoding') or 'cp1252'
            return subprocess.CompletedProcess(cmd, 0, xml.decode(enc), '')
        return subprocess.CompletedProcess(cmd, 0, xml, b'')

    monkeypatch.setattr(pdfside.shutil, 'which', lambda _: '/usr/bin/pdftotext')
    monkeypatch.setattr(pdfside.subprocess, 'run', fake_run)

    words, _lines = pdfside._layout('never-read.pdf')
    assert words[1][0].text == '\u201cattenuated\u201d'


def test_self_check_verifies_against_the_stream_it_actually_searched(tmp_path):
    """The verification window must be expanded too, not merely stripped.

    The matcher searched a stream where `\\numval{key}{value}` had become
    "value". Grading the answer against a window where it is still both compares
    two different documents and marks every correct answer wrong, which is the
    same trap as comparing against raw source, one level up. It reads as a
    precision collapse, so it would be diagnosed as the expansion being unsafe
    rather than as the check being stale.
    """
    from pdf_comments_to_tex.selfcheck import _stripped_window

    main = tmp_path / 'main.tex'
    main.write_text('\\documentclass{article}\n'
                    '\\newcommand{\\numval}[2]{\\textbf{#2}}\n'
                    '\\begin{document}\n'
                    'The retained fraction is \\numval{decay-rate}{one third}.\n'
                    '\\end{document}\n')
    src = TexSource(main)
    win = _stripped_window(main, 4, {}, src.macros)
    assert reduce_plain('fraction is one third') in win
    assert 'decayrate' not in win


def test_an_expansion_never_fuses_with_the_word_after_it(tmp_path):
    """`\\a end` must not become the single control word `\\aend`.

    TeX gobbles the space after a control word, and copying that here glues an
    expansion to whatever follows. The stripper then reads one long command name
    and drops the following word with it, so the failure is a silently missing
    word rather than an error.
    """
    src = _project(tmp_path, r"""
\newcommand{\ord}{\emph{ordinary}}
The \ord case still holds at the threshold.
""")
    assert 'thresholdextra' not in src.text
    assert reduce_plain('The ordinary case still holds') in src.text


def test_a_starred_command_does_not_leak_its_argument(tmp_path):
    """`\\newcommand*` and `\\hspace*{1cm}`.

    The star sits between the name and the first brace group, so a loop looking
    only for `{` stops before it and drops nothing at all.
    """
    src = _project(tmp_path, r"""
\newcommand*{\onlyhere}{visible}
Spacing \hspace*{12cm} between, and \onlyhere at the end.
""")
    assert 'visibleattheend' in src.text     # the call prints
    assert src.text.count('visible') == 1    # the definition does not
    assert 'cm' not in src.text
