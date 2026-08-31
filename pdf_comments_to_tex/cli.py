"""Command line entry point."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from .locate import locate
from .pdfside import PopplerMissing, read_annotations
from .selfcheck import format_report, self_check
from .texsource import TexSource, find_root, find_roots

__all__ = ['main']


def _guess_root(pdf: Path, given: Path | None) -> Path | None:
    """The project root: what was asked for, else the paper next to the PDF.

    Where several roots exist, the PDF's own filename breaks the tie, and the
    ambiguity is reported rather than resolved silently.
    """
    def pick(d: Path) -> Path | None:
        texs = sorted(d.rglob('*.tex'))
        roots = find_roots(texs)
        if len(roots) > 1:
            chosen = find_root(texs, prefer_stem=pdf.stem)
            others = [r.name for r in roots if r != chosen]
            print(f'note: {len(roots)} files declare \\documentclass; using '
                  f'{chosen.name} (also found {", ".join(others)}). '
                  f'Pass --tex explicitly to override.', file=sys.stderr)
            return chosen
        return roots[0] if roots else None

    if given is not None:
        return pick(given) if given.is_dir() else given
    # A PDF usually sits in, or one level below, the directory it was built from.
    for d in (pdf.parent, pdf.parent.parent):
        if d.is_dir() and (root := pick(d)) is not None:
            return root
    return None


def _report(args: argparse.Namespace) -> int:
    pdf = Path(args.pdf)
    if not pdf.is_file():
        print(f'no such file: {pdf}', file=sys.stderr)
        return 2

    try:
        annots = read_annotations(str(pdf))
    except PopplerMissing as e:
        print(str(e), file=sys.stderr)
        return 3

    src = None
    root = _guess_root(pdf, Path(args.tex) if args.tex else None)
    if root is not None and root.is_file():
        src = TexSource(root)
    elif not args.json:
        print('no LaTeX source found; reporting comments without source lines.\n'
              'Pass --tex <root.tex or project dir> to enable mapping.\n',
              file=sys.stderr)

    rows = []
    for an in annots:
        m = locate(src, an.anchor, an.contexts) if src and an.anchor else None
        rows.append((an, m))

    if args.json:
        print(json.dumps({
            'pdf': str(pdf),
            'root': str(src.root) if src else None,
            'files': [str(f) for f in src.files] if src else [],
            'comments': [
                {
                    'index': an.index,
                    'page': an.page,
                    'type': an.subtype,
                    'author': an.author,
                    'note': an.note,
                    'anchor': an.anchor,
                    'anchored': an.exact,
                    'file': str(m.file) if m else None,
                    'line': m.line if m else None,
                    'method': m.method if m else None,
                    'confidence': m.confidence if m else None,
                    'warnings': an.warnings,
                }
                for an, m in rows
            ],
        }, indent=2))
        return 0

    if src:
        n_files = len(src.files)
        print(f'source: {src.root}' + (f' (+{n_files - 1} included)' if n_files > 1 else ''))
        for w in src.warnings:
            print(f'  warning: {w}')
        print()

    for an, m in rows:
        head = f'--- #{an.index}  page {an.page}  {an.subtype}'
        if an.author:
            head += f'  by {an.author}'
        print(head)
        if an.anchor:
            print(f'    {"on" if an.exact else "near"}: "{an.anchor}"')
        if m:
            print(f'    tex: {m.file}:{m.line}   [{m.method}, {m.confidence}]')
        elif src and an.anchor:
            print('    tex: not found')
        print(f'    note: {an.note or "(no text)"}')
        for w in an.warnings:
            print(f'    warning: {w}')

    located = sum(1 for _, m in rows if m)
    exact = sum(1 for _, m in rows if m and m.confidence == 'exact')
    print(f'\n{len(rows)} annotation(s) in {pdf}')
    if src:
        print(f'{located}/{len(rows)} mapped to a source line ({exact} exact)')
    return 0


def _run_self_check(args: argparse.Namespace) -> int:
    pdf = Path(args.pdf)
    if not pdf.is_file():
        print(f'no such file: {pdf}', file=sys.stderr)
        return 2
    root = _guess_root(pdf, Path(args.tex) if args.tex else None)
    if root is None or not root.is_file():
        print('no LaTeX source found. Pass --tex <root.tex or project dir>.',
              file=sys.stderr)
        return 2
    src = TexSource(root)
    try:
        r = self_check(pdf, src, sample=args.sample)
    except PopplerMissing as e:
        print(str(e), file=sys.stderr)
        return 3
    print(format_report(r, pdf, src))
    for w in src.warnings:
        print(f'  warning: {w}')
    # Non-zero when the chain is broken or a confident answer was wrong: this is
    # a check, so it should be usable as one.
    if r.chain_total and r.chain_ok != r.chain_total:
        return 1
    p = r.precision_confident
    return 1 if (p is not None and p < 1.0) else 0


def _count_annots(path: Path) -> int:
    from pypdf import PdfReader
    try:
        reader = PdfReader(str(path))
    except Exception:
        return 0
    n = 0
    for page in reader.pages:
        for ref in (page.get('/Annots') or []):
            try:
                sub = str(ref.get_object().get('/Subtype', '')).lstrip('/')
            except Exception:
                continue
            if sub not in ('Link', 'Popup'):
                n += 1
    return n


def _refresh(review: Path, built: Path) -> int:
    """Replace the review copy with a fresh build, archiving it if it carries marks.

    Overwriting an annotated PDF destroys work that exists nowhere else: the
    annotations live inside that one file, and review directories are usually
    gitignored because they hold build output. This guard is code rather than a
    habit because the habit failed once and a round of comments was lost.
    """
    if not built.is_file():
        print(f'no such file: {built}', file=sys.stderr)
        return 2
    if review.exists():
        n = _count_annots(review)
        if n:
            i = 1
            while (arc := review.with_name(f'{review.stem}-round{i}.pdf')).exists():
                i += 1
            shutil.copy2(review, arc)
            print(f'archived {n} annotation(s) -> {arc}')
        else:
            print('no annotations on the current copy, nothing to archive')
    review.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built, review)
    print(f'refreshed {review} from {built}')
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog='pdf-comments-to-tex',
        description='Extract reviewer comments from an annotated PDF and map each '
                    'one to the line of LaTeX that produced it. No SyncTeX required.')
    p.add_argument('pdf', nargs='?', help='annotated PDF')
    p.add_argument('--tex', metavar='PATH',
                   help='project root .tex, or a directory to search for it '
                        '(default: look beside the PDF)')
    p.add_argument('--json', action='store_true', help='machine-readable output')
    p.add_argument('--refresh', nargs=2, metavar=('REVIEW', 'BUILT'),
                   help='put a fresh build in front of a reviewer WITHOUT losing '
                        'their marks: replaces REVIEW with BUILT, archiving REVIEW '
                        'first if it carries annotations. Use instead of cp; '
                        'annotations live inside the PDF and nothing else has a copy')
    p.add_argument('--self-check', action='store_true',
                   help='measure mapping accuracy on this paper using its own PDF '
                        'as probes; needs no annotations. Give it a FRESHLY BUILT '
                        'pdf, since drift between pdf and source reads as error.')
    p.add_argument('--sample', type=int, default=300, metavar='N',
                   help='probes to use for --self-check (default 300)')

    args = p.parse_args(argv)
    if args.refresh:
        return _refresh(Path(args.refresh[0]), Path(args.refresh[1]))
    if args.self_check:
        if not args.pdf:
            print('--self-check needs a built PDF of the paper', file=sys.stderr)
            return 2
        return _run_self_check(args)
    if not args.pdf:
        p.print_help()
        return 2
    return _report(args)


if __name__ == '__main__':
    raise SystemExit(main())
