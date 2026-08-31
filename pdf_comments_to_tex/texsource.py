"""Read a LaTeX project as one searchable stream that remembers where it came from.

Three jobs, in order:

1. **Expand the project.** Papers are rarely one file. `\\input` and `\\include` are
   followed transitively and spliced in place, exactly where TeX would put them,
   so the stream is in document order. A tool that reads only the root file finds
   nothing for most comments on a real paper, and worse, can match the wrong file
   with no way to tell.

2. **Strip the markup that never reaches the page.** Comments, math, and the
   commands whose *names* are letters but whose output is not (`\\ref{fig:x}`
   prints "3", `\\label{sec:y}` prints nothing). Left in, those inject letters
   into the stream that no PDF will ever contain, and they break every match that
   spans them.

3. **Reduce to the shared alphabet** (see `normalize`), keeping an origin chain so
   a match position in the reduced stream resolves back to a real `file:line`.

The origin chain is composed rather than approximated: reduced offset -> stripped
offset -> document offset -> (file, line). Every step is exact, so a hit is a fact
about the source rather than a guess near it.
"""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from pathlib import Path

from .normalize import reduce_text

__all__ = ['TexSource', 'find_root', 'find_roots', 'collect_macros', 'expand_macros']

# Commands whose braced arguments are machinery, not prose. Their arguments must
# be dropped whole: `\ref{fig:method}` would otherwise contribute "reffigmethod"
# to a stream that is supposed to mirror the printed page, where it reads "3".
DROP_ARGS = frozenset("""
    ref eqref cref Cref autoref nameref pageref vref
    cite citep citet citealp citealt citeauthor citeyear nocite
    label bibliography bibliographystyle bibitem
    includegraphics usepackage documentclass RequirePackage
    newcommand renewcommand providecommand def newenvironment renewenvironment
    DeclareMathOperator newtheorem theoremstyle
    setlength addtolength settowidth hspace vspace
    input include includeonly graphicspath
    hypersetup geometry captionsetup pagestyle thispagestyle
    addcontentsline index glsadd
    begin end
    setcounter addtocounter refstepcounter stepcounter
    vskip hskip rule
""".split())

# `\href{url}{text}` and `\textcolor{spec}{text}`: the first argument is
# machinery, the second is prose that does reach the page.
DROP_FIRST_ARG = frozenset(['href', 'textcolor', 'colorbox', 'fcolorbox'])

# `\newcommand{\x}[2]{body}` puts an optional argument BETWEEN two mandatory
# ones, so a loop that skips only brace groups stops at the `[` and leaves the
# definition body sitting in the stream. These are the commands where that
# shape is standard. It cannot be the default: elsewhere a `[` after an
# argument is ordinary prose (`\cite{smith} [but see note]`) and eating it
# would delete text the page really shows.
DROP_ARGS_INNER_OPTIONAL = frozenset([
    'newcommand', 'renewcommand', 'providecommand',
    'newenvironment', 'renewenvironment', 'newtheorem',
])

# Commands that DEFINE a macro. Their body is a template, not prose, and must
# be copied through expansion untouched: expanding inside it would splice one
# macro's text into another's definition.
DEFINING = frozenset(['newcommand', 'renewcommand', 'providecommand'])

# A macro whose body calls a macro is normal. A macro that reaches itself is
# not, and without a bound it does not terminate.
MAX_EXPANSION_DEPTH = 8

# Environments whose body is typeset as mathematics. A highlight can never land
# on this text as words, so keeping it only creates false matches.
MATH_ENVS = frozenset("""
    equation equation* align align* alignat alignat* gather gather*
    multline multline* eqnarray eqnarray* displaymath math flalign flalign*
    split dmath dmath*
""".split())

_INPUT_RE = re.compile(r'\\(?:input|include)\s*\{([^}]*)\}')


def _escaped(s: str, i: int) -> bool:
    """True when s[i] is preceded by an odd run of backslashes."""
    n = 0
    j = i - 1
    while j >= 0 and s[j] == '\\':
        n += 1
        j -= 1
    return n % 2 == 1


def _code_part(line: str) -> str:
    """The line with any trailing comment removed."""
    for i, ch in enumerate(line):
        if ch == '%' and not _escaped(line, i):
            return line[:i]
    return line


@dataclass(frozen=True)
class Chunk:
    text: str
    file: Path
    line: int


def find_root(paths: list[Path], prefer_stem: str | None = None) -> Path | None:
    """The file carrying `\\documentclass`, which is the project's entry point.

    A directory can hold more than one root: the same body typeset for two venues
    is a normal arrangement. Taking the first alphabetically then picks a root
    that may not be the one the PDF was built from, silently. When the PDF's own
    name is known it decides, and `find_roots` exposes the ambiguity for a caller
    that wants to warn about it.
    """
    roots = find_roots(paths)
    if not roots:
        return None
    if prefer_stem:
        for r in roots:
            if r.stem == prefer_stem:
                return r
    return roots[0]


def find_roots(paths: list[Path]) -> list[Path]:
    """Every file carrying `\\documentclass`, in the order given."""
    out = []
    for p in paths:
        try:
            if re.search(r'^\s*\\documentclass', p.read_text(errors='replace'), re.M):
                out.append(p)
        except OSError:
            continue
    return out


def _expand(path: Path, seen: set[Path], out: list[Chunk], warn: list[str]) -> None:
    """Splice `path` and everything it inputs into `out`, in document order."""
    rp = path.resolve()
    if rp in seen:                      # \input cycles are rare but fatal if unguarded
        warn.append(f'skipped already-included {path} (cycle)')
        return
    seen.add(rp)
    try:
        text = path.read_text(errors='replace')
    except OSError as e:
        warn.append(f'could not read {path}: {e}')
        return

    for lineno, line in enumerate(text.splitlines(keepends=True), 1):
        m = _INPUT_RE.search(_code_part(line))
        if not m:
            out.append(Chunk(line, path, lineno))
            continue
        target = _resolve(path, m.group(1))
        if target is None:
            warn.append(f'{path}:{lineno}: cannot resolve \\input{{{m.group(1)}}}')
            out.append(Chunk(line, path, lineno))
            continue
        # Keep whatever shares the line with the \input, so a mid-line include
        # does not silently drop its neighbours.
        if m.start():
            out.append(Chunk(line[:m.start()], path, lineno))
        _expand(target, seen, out, warn)
        tail = line[m.end():]
        if tail.strip():
            out.append(Chunk(tail, path, lineno))
        else:
            out.append(Chunk('\n', path, lineno))


def _resolve(parent: Path, target: str) -> Path | None:
    target = target.strip()
    if not target:
        return None
    base = parent.parent / target
    for cand in (base, base.with_suffix('.tex'), Path(str(base) + '.tex')):
        if cand.is_file():
            return cand
    return None


def _skip_group(doc: str, i: int) -> int:
    """Index just past a balanced `{...}` starting at i, or i if none starts there."""
    if i >= len(doc) or doc[i] != '{':
        return i
    depth = 0
    j = i
    while j < len(doc):
        if doc[j] == '{' and not _escaped(doc, j):
            depth += 1
        elif doc[j] == '}' and not _escaped(doc, j):
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return len(doc)


def _skip_optional(doc: str, i: int) -> int:
    """Index just past a `[...]` optional argument starting at i, or i."""
    if i >= len(doc) or doc[i] != '[':
        return i
    j = doc.find(']', i)
    return i if j < 0 else j + 1


def _skip_ws(doc: str, i: int) -> int:
    while i < len(doc) and doc[i] in ' \t':
        i += 1
    return i


_DEF_HEAD_RE = re.compile(
    r'\\(?:new|renew|provide)command\s*\*?\s*'
    r'(?:\{\s*\\([A-Za-z]+)\s*\}|\\([A-Za-z]+))'
    r'[ \t]*(?:\[(\d+)\])?[ \t]*')


def collect_macros(doc: str) -> dict[str, tuple[int, str]]:
    r"""One-line `\newcommand` definitions, as name -> (argument count, body).

    Without these, a paper's own macros are the biggest hole in the reduction, in
    both directions at once.

    Too much gets through. The default policy for an unknown `\cmd{...}` is to
    keep the braced content, which is right for `\emph` and wrong for anything
    taking two arguments: `\numval{decay-rate}{0.62}` puts "decayrate" into a
    stream that is supposed to mirror the page, where only the number appears.
    Any paper with a numbers pipeline or a `\todo{...}` habit hits this, and it
    does not fail loudly. It quietly breaks every window that spans the call.

    Too little gets through. `\eg` prints "e.g." and contributes nothing, so the
    source is now missing letters the PDF has. Matching here is substring, not
    fuzzy, so two missing letters do not degrade a match, they end it.

    Both are the same hole: no model of what the author's own commands print.
    Reading the definitions closes both, which is why this expands rather than
    merely dropping the arguments that do not reach the page.

    Deliberately conservative. A definition is taken only when its shape is
    unambiguous, because a macro understood halfway is worse than one left alone:
    the stream is corrupted rather than merely incomplete, and nothing downstream
    can tell.
    """
    out: dict[str, tuple[int, str]] = {}
    for m in _DEF_HEAD_RE.finditer(doc):
        if _escaped(doc, m.start()):
            continue
        nargs = int(m.group(3) or 0)
        j = m.end()
        # A second optional argument is a DEFAULT for #1, which changes the call
        # syntax to `\cmd[x]{y}`. Rare in a paper and easy to misparse.
        if j < len(doc) and doc[j] == '[':
            continue
        if j >= len(doc) or doc[j] != '{':
            continue
        end = _skip_group(doc, j)
        body = doc[j + 1:end - 1]
        # One line only. A multi-line body is a block of machinery, not a piece
        # of prose standing in for a word, and it is where the shapes this does
        # not model live. An unescaped `%` is refused for a sharper reason: it
        # comments out the rest of the line in the real source, including the
        # closing brace this already matched, so the body read here is not the
        # body TeX sees.
        if '\n' in body or any(c == '%' and not _escaped(body, k)
                               for k, c in enumerate(body)):
            continue
        out[m.group(1) or m.group(2)] = (nargs, body)
    return out


def _skip_definition(text: str, j: int) -> int:
    r"""Index just past the whole of a `\newcommand{\x}[n]{body}` starting at `j`.

    `j` is the offset after the command name.
    """
    if j < len(text) and text[j] == '*':
        j += 1
    while j < len(text) and text[j] in ' \t\n':
        j += 1
    if j < len(text) and text[j] == '{':
        j = _skip_group(text, j)
    elif j < len(text) and text[j] == '\\':
        j += 1
        while j < len(text) and text[j].isalpha():
            j += 1
    j = _skip_optional(text, _skip_ws(text, j))          # [nargs]
    j = _skip_optional(text, _skip_ws(text, j))          # [default]
    return _skip_group(text, _skip_ws(text, j))


def _expand_frag(text: str, origin: list[int], synth: list[bool],
                 macros: dict[str, tuple[int, str]], depth: int,
                 out_t: list[str], out_o: list[int], out_s: list[bool]) -> None:
    """Expand `text` into the three output lists, carrying provenance per char.

    `origin[i]` is the document offset that `text[i]` came from and `synth[i]` is
    whether it was printed by a macro rather than typed. The same signature
    serves the whole document, a macro body and an argument, which is what lets a
    macro inside an argument inside another macro come out with the right
    offsets.
    """
    i, n = 0, len(text)

    def copy(a: int, b: int) -> None:
        for k in range(a, b):
            out_t.append(text[k])
            out_o.append(origin[k])
            out_s.append(synth[k])

    while i < n:
        if text[i] != '\\':
            copy(i, i + 1)
            i += 1
            continue
        if i + 1 >= n or not text[i + 1].isalpha():
            # A control symbol (`\\`, `\{`, `\%`). Both characters go through
            # together so the second is never read as the start of a command.
            copy(i, min(n, i + 2))
            i = min(n, i + 2)
            continue

        j = i + 1
        while j < n and text[j].isalpha():
            j += 1
        name = text[i + 1:j]

        if name in DEFINING:
            end = _skip_definition(text, j)
            copy(i, end)
            i = end
            continue

        spec = macros.get(name)
        if spec is None or depth >= MAX_EXPANSION_DEPTH:
            copy(i, j)
            i = j
            continue

        nargs, body = spec
        args: list[tuple[str, list[int], list[bool]]] = []
        # Whitespace is skipped only while looking for arguments. TeX gobbles the
        # space after a control word, but doing that here fuses the expansion
        # with whatever follows: `\a end` becomes `\aend`, one long control word
        # that the stripper then drops along with the word after it. Nothing
        # downstream needs the space gone, since the reduction drops spaces
        # anyway, so keeping it is free and removes the whole failure.
        k, ok = (_skip_ws(text, j) if nargs else j), True
        for _ in range(nargs):
            k = _skip_ws(text, k)
            if k >= n or text[k] != '{':
                ok = False
                break
            end = _skip_group(text, k)
            args.append((text[k + 1:end - 1], origin[k + 1:end - 1],
                         synth[k + 1:end - 1]))
            k = end
        if not ok:
            # Called with fewer arguments than it declares. Something is going on
            # that this does not model, so leave the call exactly as it was.
            copy(i, j)
            i = j
            continue

        b_t: list[str] = []
        b_o: list[int] = []
        b_s: list[bool] = []
        p = 0
        while p < len(body):
            if body[p] == '#' and p + 1 < len(body) and body[p + 1].isdigit():
                a = int(body[p + 1]) - 1
                if 0 <= a < len(args):
                    at, ao, as_ = args[a]
                    b_t.append(at)
                    b_o.extend(ao)
                    b_s.extend(as_)
                p += 2
                continue
            # Literal text in the body was never typed at this point in the
            # source, so it is attributed to the CALL and flagged. The line is
            # the right one to send a reader to; the character is not on it.
            b_t.append(body[p])
            b_o.append(origin[i])
            b_s.append(True)
            p += 1
        before = len(out_t)
        _expand_frag(''.join(b_t), b_o, b_s, macros, depth + 1, out_t, out_o, out_s)
        if len(out_t) > before:
            # A fence, for the same fusing reason in the other direction: a body
            # ending in a control word (`{#1\bar}`) would otherwise run into the
            # text after the call. TeX never has this problem because it tokenised
            # the body at definition time. The space costs nothing: the reduction
            # drops it, so it never reaches the searchable stream.
            out_t.append(' ')
            out_o.append(origin[i])
            out_s.append(True)
        i = k


def expand_macros(doc: str, macros: dict[str, tuple[int, str]]
                  ) -> tuple[str, list[int], frozenset[int]]:
    r"""`doc` with the author's own macros expanded, plus provenance.

    Returns the expanded text, the document offset each character came from, and
    the offsets of characters a macro PRINTED. That last set exists because those
    characters break an invariant the rest of the tool relies on: every reduced
    character appears literally on the line it claims. A character `\eg` printed
    does not, by construction, and the self-check has to know the difference
    between that and a broken origin chain.
    """
    if not macros:
        return doc, list(range(len(doc))), frozenset()
    out_t: list[str] = []
    out_o: list[int] = []
    out_s: list[bool] = []
    _expand_frag(doc, list(range(len(doc))), [False] * len(doc),
                 macros, 0, out_t, out_o, out_s)
    return ''.join(out_t), out_o, frozenset(k for k, f in enumerate(out_s) if f)


def strip_latex(doc: str) -> tuple[str, list[int]]:
    """Remove what never reaches the page, keeping each kept char's offset in `doc`.

    Default policy for an unrecognised `\\cmd{...}` is to drop the command name and
    keep the braced content, because the overwhelmingly common case is a
    text-styling command (`\\emph`, `\\textbf`, `\\section`) whose argument is prose.
    Braces themselves need no handling: they are not letters, so the reduction
    downstream removes them anyway.
    """
    out: list[str] = []
    origin: list[int] = []
    i, n = 0, len(doc)

    def keep(j: int) -> None:
        out.append(doc[j])
        origin.append(j)

    while i < n:
        ch = doc[i]

        if ch == '%' and not _escaped(doc, i):
            j = doc.find('\n', i)
            i = n if j < 0 else j + 1
            continue

        if ch == '$':                       # $...$ and $$...$$
            close = '$$' if doc.startswith('$$', i) else '$'
            j = i + len(close)
            while j < n:
                if doc.startswith(close, j) and not _escaped(doc, j):
                    break
                j += 1
            i = min(n, j + len(close))
            continue

        if ch == '\\':
            if i + 1 >= n:
                i += 1
                continue
            nxt = doc[i + 1]

            if nxt == '[':                  # \[ ... \] display math
                j = doc.find('\\]', i)
                i = n if j < 0 else j + 2
                continue
            if nxt == '(':                  # \( ... \) inline math
                j = doc.find('\\)', i)
                i = n if j < 0 else j + 2
                continue

            if not nxt.isalpha():
                # A one-character control symbol: \\ \{ \% \& and the accent
                # macros \' \" \^ \` \~ . None contribute letters, and the
                # letter an accent macro decorates follows and is kept normally.
                i += 2
                continue

            j = i + 1
            while j < n and doc[j].isalpha():
                j += 1
            name = doc[i + 1:j]
            j = _skip_ws(doc, j)

            if name in ('begin', 'end'):
                env_start = j
                j = _skip_group(doc, j)
                env = doc[env_start:j].strip('{} \t\n')
                if name == 'begin' and env in MATH_ENVS:
                    close = re.compile(r'\\end\s*\{' + re.escape(env) + r'\}')
                    m = close.search(doc, j)
                    i = n if m is None else m.end()
                    continue
                i = _skip_optional(doc, j)
                continue

            if name in DROP_ARGS:
                # `\newcommand*{\x}{...}` and `\hspace*{1cm}`: without this the
                # star stops the loop before it reaches the first brace group and
                # the whole argument lands in the stream.
                if j < n and doc[j] == '*':
                    j = _skip_ws(doc, j + 1)
                j = _skip_optional(doc, j)
                inner_opt = name in DROP_ARGS_INNER_OPTIONAL
                while j < n and (doc[j] == '{' or (inner_opt and doc[j] == '[')):
                    j = _skip_ws(doc, _skip_group(doc, j) if doc[j] == '{'
                                 else _skip_optional(doc, j))
                i = j
                continue

            if name in DROP_FIRST_ARG:
                i = _skip_group(doc, _skip_optional(doc, j))
                continue

            # Unknown or text-styling: drop the name and the optional argument,
            # then fall through so the braced prose is processed normally.
            i = _skip_optional(doc, j)
            continue

        keep(i)
        i += 1

    return ''.join(out), origin


class TexSource:
    """A LaTeX project reduced to one searchable stream with `file:line` provenance."""

    def __init__(self, root: Path):
        self.root = root
        self.warnings: list[str] = []
        chunks: list[Chunk] = []
        _expand(root, set(), chunks, self.warnings)
        self.chunks = chunks

        self._starts: list[int] = []
        pos = 0
        for c in chunks:
            self._starts.append(pos)
            pos += len(c.text)
        self.doc = ''.join(c.text for c in chunks)

        self.macros = collect_macros(self.doc)
        expanded, exp_origin, printed = expand_macros(self.doc, self.macros)
        stripped, strip_origin = strip_latex(expanded)
        norm, norm_origin = reduce_text(stripped)
        self.text = norm
        # Compose the three maps once, so lookup is a single index.
        self._origin = [exp_origin[strip_origin[k]] for k in norm_origin]
        # Reduced positions holding a character a macro PRINTED. They resolve to
        # the line the macro was called on, which is where a reader should go,
        # but the character is not literally there and anything verifying the
        # chain has to know that.
        self.synthetic = frozenset(
            i for i, k in enumerate(norm_origin) if strip_origin[k] in printed)

    @property
    def files(self) -> list[Path]:
        seen: dict[Path, None] = {}
        for c in self.chunks:
            seen.setdefault(c.file, None)
        return list(seen)

    def locate(self, norm_offset: int) -> tuple[Path, int]:
        """The `(file, line)` that produced `self.text[norm_offset]`."""
        doc_off = self._origin[norm_offset]
        k = bisect.bisect_right(self._starts, doc_off) - 1
        chunk = self.chunks[k]
        # A chunk is one source line (or a fragment of one), so any newlines
        # inside it before the offset advance the count.
        inner = doc_off - self._starts[k]
        return chunk.file, chunk.line + chunk.text.count('\n', 0, inner)
