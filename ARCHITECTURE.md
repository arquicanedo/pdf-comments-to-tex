# Architecture

Five modules, about a thousand lines. The README says what the tool does. This
is how it works.

## The shape

Two readers that don't know about each other, feeding one matcher.

```mermaid
flowchart TD
    P["<b>pdfside.py</b><br/>what the reviewer marked"]
    T["<b>texsource.py</b><br/>what the author wrote"]
    N["<b>normalize.py</b><br/>the shared alphabet"]
    L["<b>locate.py</b><br/>anchor to file and line"]
    C["<b>cli.py</b><br/>text or JSON"]

    P -->|"anchor + context ladder"| L
    T -->|"searchable stream + origin chain"| L
    L --> C
    N -.->|"used by"| P
    N -.->|"used by"| T
    N -.->|"used by"| L
```

`pdfside` doesn't know LaTeX exists and `texsource` doesn't know PDFs exist. All
the reconciliation happens in `locate`. When I changed the context strategy it
touched two files and no logic anywhere else.

Both readers call `normalize`, which is why the matcher is 159 lines instead of a
pile of special cases.

## The core idea, deleting the differences

A PDF and the LaTeX that produced it never agree character for character.
Ligatures, accent macros, markup between and inside words, hyphenation at line
breaks, a cross-reference that expands to a number appearing nowhere in the
source.

The obvious approach is to bridge those differences. You normalise whitespace,
then join the search words with a permissive separator that can step over markup.
Every difference then has to be expressible as a separator pattern, and the ones
you didn't anticipate just fail.

This tool deletes them instead. Both sides get reduced to lowercase ASCII
letters, with everything else dropped, including spaces.

```
PDF     "the deﬁnition is bounded above"   ->  thedefinitionisboundedabove
LaTeX   "the \emph{deﬁnition} is bounded"   ->  thedefinitionisbounded
```

In that alphabet the differences are gone.

| problem | why it goes away |
|---|---|
| markup inside a word | braces are not letters, so nothing separates the halves |
| hyphenation at a line break | hyphen and newline are both gone, the word rejoins |
| the ﬁ ligature, U+FB01 | NFKD splits it into `f` and `i` |
| accented letters | NFKD strips the combining mark |
| a word dropped at a sloppy highlight edge | shortens the needle, does not break it |

Matching is then an ordinary substring search.

## Keeping track of where the text came from

Reducing the text is easy. The work is reducing it and still knowing where each
character came from. Every function returns the reduced text plus an origin list,
where
`origin[i]` is the offset in the input that produced `out[i]`.

```mermaid
flowchart BT
    R["<b>reduced offset</b><br/>where the substring search landed"]
    S["<b>stripped offset</b><br/>after comments, math and machinery are gone"]
    D["<b>document offset</b><br/>all files spliced in include order"]
    F["<b>sections/method.tex, line 88</b>"]

    R -->|"norm_origin[]"| S
    S -->|"strip_origin[]"| D
    D -->|"bisect over chunk starts"| F
```

`TexSource.__init__` composes the first two maps once, so a lookup is a single
index followed by a bisect. Every step is exact, so a hit points at a specific
character in the source.

There's one subtlety worth keeping. `reduce_text` applies NFKD per character
rather than to the whole string. A ligature expands one input character into two
outputs, and both have to point at that single input offset. Normalising the
whole string first would shift every offset after the first ligature by one, and
nothing would report it. A test pins `origin == [0, 1, 1, 2]` for the input
`"aﬁb"`.

The chain is verified end to end against a real paper. 4000 sampled positions,
zero wrong character origins, zero wrong line numbers.

## Reading the LaTeX

```mermaid
flowchart LR
    A["main.tex"] --> B
    A2["sections/*.tex"] --> B
    B["<b>expand</b><br/>follow input and include<br/>splice in document order"]
    B --> C["<b>strip</b><br/>comments, math,<br/>machinery commands"]
    C --> D["<b>reduce</b><br/>letters only"]
    D --> E["searchable stream<br/>+ origin chain"]
```

**Expand.** Includes are followed transitively and spliced exactly where TeX
would put them, including mid-line, with a cycle guard. Without this a tool reads
only the root file. On a real paper it finds nothing for most comments, and it
can match the wrong file without any way to tell.

**Strip.** Comments, math, and commands whose names are letters but whose output
isn't. A cross-reference would otherwise contribute the letters of its own
command name and label to a stream meant to mirror a printed page that reads
"3".

The policy is three tiers.

| tier | behaviour | examples |
|---|---|---|
| `DROP_ARGS` | name and braced arguments both dropped | `ref`, `cite`, `label`, `begin`, `includegraphics` |
| `DROP_FIRST_ARG` | first argument dropped, rest kept | `href`, `textcolor` |
| default | drop the name, keep the braced prose | `emph`, `textbf`, `section` |

The default is permissive on purpose. The common unknown command is a styling one
whose argument is prose you want to keep.

**Reduce**, carrying the origin forward.

## Locating a mark

```mermaid
flowchart TD
    A["reduce the anchor"] --> Q1{"how many hits?"}
    Q1 -->|"exactly one"| EX["method: anchor<br/><b>EXACT</b>"]
    Q1 -->|"more than one"| LAD
    Q1 -->|"none"| LAD

    LAD["walk the context ladder,<br/>narrowest rung first,<br/>stop at the first rung with one hit"] --> Q2{"which case?"}

    Q2 -->|"many anchor hits,<br/>context is unique"| G1["pick the anchor hit<br/>inside the context span<br/>method: anchor in context<br/><b>GOOD</b>"]
    Q2 -->|"many anchor hits,<br/>no unique context"| W1["first hit, flagged<br/>with the count<br/><b>WEAK</b>"]
    Q2 -->|"no anchor hits,<br/>a context matched"| G2["locate the anchor<br/>inside the span<br/>method: context<br/><b>GOOD</b> or <b>WEAK</b>"]
    Q2 -->|"nothing matched whole"| PA["longest surviving prefix<br/>or suffix, binary searched"]

    PA --> Q3{"at least 30%<br/>of the needle?"}
    Q3 -->|"yes"| W2["method: partial<br/><b>WEAK</b>"]
    Q3 -->|"no"| NO["<b>refuse</b><br/>return nothing"]
```

### The context ladder

A highlight on a common word cannot be placed by the word alone. "matched" might
occur twenty times, but the text around that particular occurrence occurs once.

The ladder holds two kinds of rung, sorted by length. Neither one covers what the
other does.

- **Windows centred on the mark** (radii 25, 60 and 140 characters, expanded by
  whole words so a window never ends mid-word). These sit evenly around the mark
  and don't care where the line broke. A mark at the end of a typeset line would
  otherwise get context on one side only.
- **The typeset line itself.** A window can reach a running header, a page
  number, or the "Figure 3:" that a caption generates. None of those exist in
  the source, so a window that reaches one stops matching. A line is one
  contiguous run of prose, so it can't reach them.

Measured over a 69-comment corpus.

| context | mapped | confident |
|---|---|---|
| line only | 57 | 24 |
| windows only | 61 | 20 |
| **both** | **61** | **28** |

I swept the ladder widths over seven candidates and they barely moved the
numbers. That's what pointed at a missing rung instead of badly chosen widths.

**The narrowest unique rung wins.** Every extra character is another chance to
span something the reduction removed, so the least context that answers the
question is the most likely to be intact.

### The partial fallback

One case justifies it. The reduction drops math from the source, but a PDF
renders inline math as ordinary letters. A phrase spanning it can never match
whole, and most of it still survives at one end.

Longest-affix uses a binary search. Presence is monotone in length, because if a
run of length L is present then so is every shorter run at that end.

### The partial-match fraction gate

A partial match has to be a meaningful fraction of what was searched for. Nine
matching characters out of eighty-five is a coincidence landing on an arbitrary
line, and reporting it is worse than saying nothing, because the reader can't see
that it is junk.

The threshold comes from evidence. Over 85 partial matches across three builds of
two papers, graded by `--self-check`.

| threshold | kept | correct | accuracy | dropped |
|---|---|---|---|---|
| 30% | 85 | 37 | 44% | 0 |
| 50% | 74 | 37 | 50% | 11 |
| **70%** | **51** | **36** | **71%** | **34** |
| 80% | 43 | 32 | 74% | 42 |

The correct count barely moves between 30% and 70%. Of the 34 matches admitted in
that band, 33 were wrong, so raising the bar to 70% removes all 33 and costs one
right answer. Past 70% the trade reverses and real answers start disappearing.

A fraction on its own isn't enough, because coincidence doesn't scale. The chance
a surviving run turns up somewhere unrelated depends on how many characters it
has, not on what share of the needle it represents.

That shows up in the layout. A two-column paper sets lines of about 47 reduced
characters against a single column's 73, so 70% of a two-column line is barely 33
characters, short enough to appear almost anywhere. The same source typeset both
ways scored 24% and 59% on this tier.

The two populations separate cleanly by absolute length. Median matched run was
46 and 66 characters when the answer was right, 32 and 30 when it was wrong.
Sweeping an absolute bound over 64 partial matches.

| min chars | kept | correct | accuracy | correct lost |
|---|---|---|---|---|
| 0 | 64 | 43 | 67% | 0 |
| 30 | 56 | 43 | 77% | 0 |
| 35 | 50 | 43 | 86% | 0 |
| **40** | **44** | **43** | **98%** | **0** |
| 45 | 37 | 36 | 97% | 7 |

Forty is a knee. Every wrong partial match in the sample was shorter than that,
and excluding them gives up nothing correct.

With both bounds in place, on 300 probes per build.

| build | wrong | weak accuracy | coverage |
|---|---|---|---|
| two-column | **0.0%** | 100% | 88.0% |
| single-column | 0.3% | 94.1% | 89.3% |

Precision on `exact`/`good` stays at 100% on both, as before. The bounds made the
weak tier worth reading.

### Why the weak tier is split

`weak` covers two mechanisms that have nothing to do with each other. One number
for both hides which of them is failing.

| method | what it means | measured |
|---|---|---|
| `anchor, N matches` | the full anchor was found, at N places, first wins | the position is a real occurrence |
| `partial anchor` | only part of the anchor exists in the source at all | ~71% after the gate |

The self-check reports accuracy per method for that reason. It also can't grade
the first row honestly. It asks whether the text is at the reported line, and any
of the N occurrences satisfies that. On a real annotation the reviewer marked one
of them, and first-wins may pick the wrong one. Only annotated comments can
measure that path, so it's the one the fixture and the self-check both leave
open.

## What it cannot map

These are consequences of the PDF holding text the source never had.

- **Bibliography entries** are typeset from `.bbl`, so a comment on a reference
  has nothing in the `.tex` to match against. The tool refuses instead of
  guessing.
- **Text LaTeX generates**, like `\Cref` producing the word "Section", a
  `\caption` producing "Figure 3:", or any counter producing a number.
- **Rotated pages** break the y-flip, which assumes upright pages. These get
  flagged in the output instead of silently mis-mapped.
- **Non-LaTeX sources**. Markdown through pandoc has no `.tex` to match.

## Design stances

Three choices that could reasonably have gone the other way.

**Refuse instead of guessing.** Every result carries the method that found it and
a confidence of exact, good, or weak. Someone is about to act on that line
number, so it should be honest about whether it was found or inferred.

**No SyncTeX.** SyncTeX would be exact where this is inferred, but it needs the
build to have produced the file and kept it. Depending on it would give up the
case the tool exists for, which is a PDF a coauthor emailed you.

**Both readers stay ignorant of each other.** All reconciliation is in one place,
so the strategy can change without touching the readers.

## Measuring accuracy on an unseen paper

The mapping is inferred, so a wrong answer looks exactly like a right one. There
is an oracle available though, which is the paper's own PDF. Each typeset line
came from somewhere in the source, so it's a probe with a verifiable answer.
`--self-check` round-trips a few hundred of them and grades the result.

Two mistakes are easy to make in the checker itself, and both make a working tool
look broken.

- **Comparing against the raw source.** The tool matches the *stripped* stream,
  so a raw window leaves `emph`, `ref` and label text interleaved, and every line
  carrying markup grades as wrong.
- **Flattening the window with spaces.** A `%` comment runs to end of *line*, so
  a space-joined window lets one comment swallow everything after it.

Both are covered by tests that fail if either is reintroduced.

Measured this way on two real papers, one single-file and one multi-file.

| paper | probes | coverage | precision on exact/good |
|---|---|---|---|
| single-file | 300 | 88.7% | **100%** (250/250) |
| multi-file | 300 | 92.3% | **100%** (251/251) |

Every wrong answer on both carried the `weak` label, which is what the confidence
levels are there for.

## Testing

The end-to-end tests run against a committed three-file LaTeX project, built with
tectonic and then annotated programmatically. A highlight is only a `QuadPoints`
array over word boxes, so annotations can be synthesised from the same geometry
the tool reads. Every mark has a known correct `file:line` to assert against, and
replaying the fixture needs no human and no TeX install.

The fixture is built to be awkward. It has markup inside a marked phrase, a word
occurring in two different included files, a phrase broken by inline math, a
commented-out occurrence that must never match, and a ligature the PDF renders as
U+FB01.

Each behaviour that matters has been checked against a one-line mutation of the
code it tests, to confirm the test actually fails. That covers comment stripping,
include expansion, line-context disambiguation, the fraction gate, ligature
folding, the window rungs, the line rung, and the window expanding in both
directions.
