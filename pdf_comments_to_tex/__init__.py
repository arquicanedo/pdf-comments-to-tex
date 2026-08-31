"""Map reviewer comments in an annotated PDF back to the LaTeX that produced them."""
from .locate import Match, locate
from .normalize import reduce_plain, reduce_text
from .pdfside import Annotation, PopplerMissing, read_annotations
from .texsource import TexSource, find_root

__version__ = '0.1.0'
__all__ = [
    'Annotation', 'Match', 'PopplerMissing', 'TexSource',
    'find_root', 'locate', 'read_annotations', 'reduce_plain', 'reduce_text',
]
