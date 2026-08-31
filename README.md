# pdf-comments-to-tex

Your coauthor sent back a PDF covered in highlights. This tells you which line of
LaTeX each one is on.

```
$ pdf-comments-to-tex reviewed.pdf --tex paper/
--- #3  page 2  Highlight  by alex
    on: "eigengap"
    tex: sections/method.tex:88   [anchor in context, good]
    note: define this the first time it appears

12 annotation(s) in reviewed.pdf
12/12 mapped to a source line (7 exact)
```

**No SyncTeX needed.** It matches against your `.tex` files directly. A copy your
coauthor rebuilt still maps, and so does one whose line numbers you have since
edited past.

## Why this exists

I built this because a coauthor's marked-up PDF got overwritten by a `cp` and I
lost a round of comments. I use it on my own papers. It is AI-assisted, and every
threshold in it was set by measuring, not guessing. Run `--self-check` on your
paper before you trust it.

[ARCHITECTURE.md](ARCHITECTURE.md) has the measurements behind every threshold,
why the tool refuses instead of guessing, and where it still fails.

## Install

```
pip install git+https://github.com/arquicanedo/pdf-comments-to-tex
brew install poppler          # or: apt install poppler-utils
```

## Use

```
pdf-comments-to-tex reviewed.pdf --tex paper/            # a directory: finds the root
pdf-comments-to-tex reviewed.pdf --tex paper/main.tex    # or name it
pdf-comments-to-tex reviewed.pdf                         # or omit, if it sits by the source
pdf-comments-to-tex reviewed.pdf --tex paper/ --json     # as data, for a pipeline
```

Act on `exact` and `good`. Check the `weak` ones yourself.

## Never overwrite an annotated PDF

```
pdf-comments-to-tex --refresh review/paper.pdf build/paper.pdf
```

Use this instead of `cp` when you put a fresh build in front of a reviewer.
Annotations live inside the PDF, review folders are gitignored, and `git status`
won't warn you. This archives the marked-up copy first. I tried keeping it as a
note in the README and that didn't work, which is how I lost a round of
comments.

## Does it work on your paper?

```
pdf-comments-to-tex freshly-built.pdf --tex paper/ --self-check
```

You don't need annotations for this. Every typeset line of a paper's own PDF is a
probe with a checkable answer. Look at the precision line. Coverage tells you how
much it mapped, precision tells you how much of that was right.

## When to use something else

- **[pdfannots](https://github.com/0xabu/pdfannots)** if you only want the
  comments and not the source lines. More mature, more output formats.
- **[pdfannotex](https://github.com/bitowl/pdfannotex)** if you built the PDF and
  still have the `.synctex.gz`. It maps exactly, using the build's own record.
  This one infers.

Neither one protects your annotated copy, since both treat it as read-only
input.

## Limits

- Comments on **bibliography entries** don't map to anything, since they are
  typeset from `.bbl`.
- Text LaTeX **generates** (`\Cref` becoming "Section", a caption's "Figure 3:")
  is not in your source.
- **Macros** are expanded from the one-line `\newcommand`s in your source. A
  macro with a multi-line body, a default argument, or a definition in a `.sty`
  you don't `\input` is left alone, and a call to it becomes a hole like any
  other.
- **Rotated pages** get flagged in the output. They aren't mapped.
- If it isn't a LaTeX project (pandoc, Word) there is nothing to match against.

## Tests

```
uv run --with pypdf --with pytest python -m pytest tests/ -q
```

MIT.
