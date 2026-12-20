"""Detection of text a PDF cannot be trusted to have decoded correctly.

Some INEP booklets embed subsetted **Type0 / Identity-H** fonts that carry no
``ToUnicode`` CMap and no ``cmap`` table of their own. With Identity-H the
character code *is* the glyph id, so with nothing to map it back through, the
extractor surfaces raw glyph ids as if they were codepoints. A sentence then
comes out as a mixture of control characters and unrelated scripts::

    (Use √3 ൌ1,7\x03݁1,7\x03ඥ1,3 )

``\x03`` alone accounts for tens of thousands of occurrences across the corpus:
in most subsetted fonts glyph 3 is the space.

Most of it *is* recoverable from the file after all: the embedded font still
names every glyph, and ``importer/glyph_recovery.py`` reads those names back
into text before extraction. This module is the safety net behind that step.
Whatever the recovery could not map - a font missing from the reference table,
a subset whose numbering failed the plausibility test - still comes out as
junk here.

What matters is therefore *detection*: text this damaged must never be stored
as though it were a statement, and must never reach the published corpus.
"""

from __future__ import annotations

import re

# Characters that are always a decoding failure in a Brazilian exam booklet.
#
# - C0/C1 control codes, minus the whitespace the layout legitimately uses.
# - U+FFFD, the replacement character an engine emits when it gives up.
# - Private Use Area, where subsetted fonts park unmapped glyphs.
# - Script blocks that cannot occur in Portuguese, English or Spanish text.
#   These show up because a glyph id happens to land inside them: Syriac,
#   Devanagari, Sinhala and Malayalam are all frequent in the damaged files.
JUNK_PATTERN = re.compile(
    "["
    "\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f"  # control codes (keeps \t \n \r)
    "�"  # replacement character
    "-"  # private use area
    "ऀ-෿"  # Devanagari through Malayalam
    "܀-ݏ"  # Syriac
    "]"
)

# Above this share of junk the text is treated as undecodable rather than
# merely blemished. Chosen from the corpus: intact statements score 0.000 and
# the damaged ones start around 0.02, with no cluster in between.
JUNK_RATIO_THRESHOLD = 0.02

# A statement can be short; a handful of stray glyphs in a long one is a broken
# formula rather than a broken font. Both conditions must hold to reject.
MIN_JUNK_CHARACTERS = 3

# A second failure mode produces no junk at all. When a simple TrueType font
# is drawn by glyph index and the index sequence happens to follow the standard
# Macintosh glyph order, every letter comes out shifted by 29 code points -
# "UHSUHVHQWD D UHODomR" for "representa a relação" (the 2010 *_com_gab*
# booklets). It is all printable ASCII, so the junk ratio is zero. What gives
# it away is the vowels: the real a/e/i/o/u become D/H/L/R/X. Published
# statements never fall below 0.35 vowels among letters (English verse is the
# floor); shifted text sits around 0.15.
SHIFTED_MIN_LETTERS = 60
SHIFTED_MAX_VOWEL_RATIO = 0.25
_VOWELS = frozenset("aeiouAEIOUáéíóúàâêôãõäëïöüÁÉÍÓÚÀÂÊÔÃÕÄËÏÖÜ")


def vowel_ratio(text: str | None) -> float | None:
    """Share of vowels among the letters of ``text``; None without letters."""
    letters = [ch for ch in text or "" if ch.isalpha()]
    if not letters:
        return None
    return sum(1 for ch in letters if ch in _VOWELS) / len(letters)


def looks_shifted(text: str | None) -> bool:
    """True for long text whose letters cannot be natural language."""
    letters = sum(1 for ch in text or "" if ch.isalpha())
    if letters < SHIFTED_MIN_LETTERS:
        return False
    ratio = vowel_ratio(text)
    return ratio is not None and ratio < SHIFTED_MAX_VOWEL_RATIO


def junk_ratio(text: str | None) -> float:
    """Share of characters that could not have come from a correct decode."""
    if not text:
        return 0.0
    return len(JUNK_PATTERN.findall(text)) / len(text)


def junk_count(text: str | None) -> int:
    return len(JUNK_PATTERN.findall(text or ""))


def is_undecodable(text: str | None) -> bool:
    """True when the text layer for this passage cannot be trusted at all."""
    if not text:
        return False
    if junk_count(text) >= MIN_JUNK_CHARACTERS and junk_ratio(text) >= JUNK_RATIO_THRESHOLD:
        return True
    return looks_shifted(text)


def describe(text: str | None) -> str:
    """Short, auditable summary used in parse warnings and import errors."""
    summary = f"{junk_count(text)} undecodable characters ({junk_ratio(text):.1%} of the text)"
    if looks_shifted(text):
        summary += f"; letters look shifted (vowel ratio {vowel_ratio(text):.2f})"
    return summary
