"""Recovering text whose font carries no usable character map.

Several INEP booklets (2010 PPL, 2014 PPL, 2017, 2018 and almost all of 2021)
embed font subsets whose ``ToUnicode`` CMap is missing or incomplete. PDF text
extraction then has nothing to translate the character codes with and emits
them raw, so a sentence comes out as control characters and stray symbols::

    ']\\x11\\x05 \\x08\\x0c\\x11\\x05 \\x0f\\x03^\\x05'      (2021)
    'RQ\\x03PH\\x03LQ\\x03WKH\\x03ILOP'                    (2017)

The PDF still says exactly which glyph it draws for every character, and the
embedded font program still names every glyph. Those names are the recovery
path, and they come from the official file itself:

* **Standard glyph names** (``a``, ``aacute``, ``ccedilla``, ``uni00E7``) map to
  Unicode through the Adobe Glyph List. Nothing is inferred.
* **Numbered glyph names.** When Acrobat Distiller converts a TrueType font it
  names each glyph after its index in the *original* font: ``g70`` is glyph 70
  of ArialMT, ``cid00070`` is CID 70 of a font re-keyed with the identity
  ordering, and a TrueType subset that keeps the original numbering has glyph
  70 at index 70. Those indices are translated through a reference table built
  from complete copies of the same fonts that *other* official INEP PDFs embed
  together with their ``cmap`` - see ``scripts/build_glyph_reference.py``. A
  glyph index is only included there when every copy of the font found in the
  corpus agrees on its character.

Two guards keep a wrong assumption from producing plausible-looking garbage:

1. Fonts are identified exactly. Extraction only reports a font *name*, and a
   page often holds two or three fonts called ``ArialMT``; the analysis
   therefore runs on a private copy of the document in which every embedded
   font is renamed after its object number, so each character is traced to the
   one font program that actually draws it.
2. Every font's recovered text must read like natural language (share of
   vowels among letters, share of spaces). A subset whose numbering is not the
   original one fails that test, and its text is left untouched - still
   flagged as undecodable and still blocked from publication.

Only characters the extractor could not map are replaced; every other character
of the page is kept byte for byte, so questions that were already readable keep
their content hash and their identity.
"""

from __future__ import annotations

import io
import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import pymupdf

logger = logging.getLogger(__name__)

REFERENCE_PATH = Path(__file__).with_name("data") / "glyph_reference.json"

# Names an original glyph index rather than a character: "g70", "glyph00070",
# "cid00070".
NUMBERED_NAME_RE = re.compile(r"^(?:g|glyph|cid)(\d+)$")

# Typographic ligatures are written out as letters, which is how the intact
# booklets' text layers spell them. Keeping U+FB01 would make the same question
# hash differently from its clean sibling booklet.
LIGATURES = {
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
    "\ufb05": "st",
    "\ufb06": "st",
}

TAG_PREFIX = "EnemGlyphFont"

# Code points the extractor emits when it cannot map a character.
UNKNOWN = 0xFFFD

VOWELS = set("aeiouAEIOUáéíóúàâêôãõäëïöüÁÉÍÓÚÀÂÊÔÃÕÄËÏÖÜ")

# Natural-language bounds, measured on the published corpus: Portuguese and
# Spanish run at ~0.46 vowels among letters, English at ~0.38, and spaces are
# 13-18% of characters. A wrong glyph numbering lands far outside both.
VOWEL_RATIO_BOUNDS = (0.28, 0.62)
SPACE_RATIO_BOUNDS = (0.06, 0.32)
# Below this many recovered characters a font is too small to judge; its text
# still goes through the per-question undecodable check downstream.
MIN_CHARS_FOR_PLAUSIBILITY = 200


def normalize_family(name: str | None) -> str:
    """``ABCDEF+ArialMT,Bold`` / ``ArialMT-Identity-H`` -> ``Arial-BoldMT`` / ``ArialMT``."""
    if not name:
        return ""
    family = name.split("+", 1)[-1]
    for suffix in ("-Identity-H", "-Identity-V"):
        if family.endswith(suffix):
            family = family[: -len(suffix)]
    styles = {
        "ArialMT,Bold": "Arial-BoldMT",
        "ArialMT,Italic": "Arial-ItalicMT",
        "ArialMT,BoldItalic": "Arial-BoldItalicMT",
        "Arial,Bold": "Arial-BoldMT",
        "Arial,Italic": "Arial-ItalicMT",
        "Arial,BoldItalic": "Arial-BoldItalicMT",
        "Arial": "ArialMT",
    }
    return styles.get(family, family.replace(",", "-"))


@lru_cache(maxsize=1)
def load_reference(path: Path = REFERENCE_PATH) -> dict[str, dict[int, str]]:
    """Original-glyph-index -> character tables, keyed by font family."""
    if not path.exists():
        logger.warning("glyph reference table missing at %s; numbered glyphs stay unmapped", path)
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    return {
        family: {int(gid): char for gid, char in entry["glyphs"].items()}
        for family, entry in payload.get("fonts", {}).items()
    }


def glyph_name_to_text(name: str) -> str | None:
    """Unicode text for a standard glyph name, or None when it names no character."""
    from fontTools.agl import toUnicode

    text = toUnicode(name)
    if not text:
        return None
    # Private Use Area values come from symbol-encoded names such as uniF041;
    # they are not characters and must not be presented as recovered text.
    if any(0xE000 <= ord(ch) <= 0xF8FF for ch in text):
        return None
    return "".join(LIGATURES.get(ch, ch) for ch in text)


@dataclass(slots=True)
class FontGlyphs:
    """Glyph naming of one embedded font program."""

    xref: int
    family: str
    names: list[str]
    cid_keyed: bool = False
    cids: frozenset[int] = frozenset()

    def original_index(self, glyph: int) -> int | None:
        """Index of ``glyph`` in the complete font it was subset from, if named."""
        if self.cid_keyed:
            # For CID-keyed CFF the extractor reports the CID itself; the
            # identity ordering Distiller writes makes the CID the original
            # TrueType glyph index. Accept it only when the font has that CID.
            return glyph if glyph in self.cids else None
        if 0 <= glyph < len(self.names):
            match = NUMBERED_NAME_RE.match(self.names[glyph])
            if match:
                return int(match.group(1))
        return None

    def text_for(self, glyph: int, reference: dict[str, dict[int, str]]) -> str | None:
        original = self.original_index(glyph)
        if original is not None:
            char = reference.get(self.family, {}).get(original)
            return "".join(LIGATURES.get(ch, ch) for ch in char) if char else None
        if self.cid_keyed or not (0 <= glyph < len(self.names)):
            return None
        return glyph_name_to_text(self.names[glyph])


def read_font_glyphs(doc: pymupdf.Document, xref: int, base_name: str) -> FontGlyphs | None:
    """Parse an embedded font program into its glyph names. None if not embedded."""
    try:
        _name, _ext, _subtype, content = doc.extract_font(xref)
    except Exception:  # pragma: no cover - malformed font object
        return None
    if not content:
        return None

    from fontTools.cffLib import CFFFontSet
    from fontTools.ttLib import TTFont

    family = normalize_family(base_name)
    try:
        font = TTFont(io.BytesIO(content), lazy=True)
        return FontGlyphs(xref=xref, family=family, names=list(font.getGlyphOrder()))
    except Exception:
        pass
    try:
        cff = CFFFontSet()
        cff.decompile(io.BytesIO(content), None)
        top = cff[cff.fontNames[0]]
        names = list(top.charset)
        if getattr(top, "ROS", None):
            cids = frozenset(int(match.group(1)) for match in (NUMBERED_NAME_RE.match(n) for n in names) if match)
            return FontGlyphs(xref=xref, family=family, names=names, cid_keyed=True, cids=cids)
        return FontGlyphs(xref=xref, family=family, names=names)
    except Exception:
        return None


def _font_dicts_to_tag(doc: pymupdf.Document, xref: int) -> list[tuple[int, str]]:
    """Every (object, key) that carries this font's name."""
    keys = [(xref, "BaseFont")]
    descendant = doc.xref_get_key(xref, "DescendantFonts")
    holder = xref
    if descendant[0] == "array":
        match = re.search(r"(\d+)\s+0\s+R", descendant[1])
        if match:
            holder = int(match.group(1))
            keys.append((holder, "BaseFont"))
    descriptor = doc.xref_get_key(holder, "FontDescriptor")
    if descriptor[0] == "xref":
        keys.append((int(descriptor[1].split()[0]), "FontName"))
    return keys


def origin_key(origin: tuple[float, float]) -> tuple[float, float]:
    return (round(origin[0], 2), round(origin[1], 2))


@dataclass
class RecoveredText:
    """Recovered characters per page, addressed by glyph origin."""

    # page number (1-based) -> origin -> recovered strings in drawing order
    pages: dict[int, dict[tuple[float, float], list[str]]] = field(default_factory=dict)
    recovered_by_font: Counter = field(default_factory=Counter)
    unresolved_by_font: Counter = field(default_factory=Counter)
    rejected_fonts: dict[str, str] = field(default_factory=dict)

    def for_page(self, number: int) -> dict[tuple[float, float], list[str]]:
        return self.pages.get(number, {})

    @property
    def recovered(self) -> int:
        return sum(self.recovered_by_font.values())

    def summary(self) -> dict:
        return {
            "recovered_characters": self.recovered,
            "unresolved_characters": sum(self.unresolved_by_font.values()),
            "fonts": dict(self.recovered_by_font),
            "rejected_fonts": dict(self.rejected_fonts),
        }


def plausibility_problem(text: str) -> str | None:
    """Why ``text`` does not read like natural language, or None if it does."""
    if len(text) < MIN_CHARS_FOR_PLAUSIBILITY:
        return None
    letters = [ch for ch in text if ch.isalpha()]
    if len(letters) < MIN_CHARS_FOR_PLAUSIBILITY // 2:
        # Mostly digits and symbols (a formula font); there is no language to
        # measure, and a broken numbering would still surface as junk later.
        return None
    vowels = sum(1 for ch in letters if ch in VOWELS) / len(letters)
    spaces = text.count(" ") / len(text)
    low, high = VOWEL_RATIO_BOUNDS
    if not low <= vowels <= high:
        return f"vowel ratio {vowels:.2f} outside {low}-{high}"
    low, high = SPACE_RATIO_BOUNDS
    if not low <= spaces <= high:
        return f"space ratio {spaces:.2f} outside {low}-{high}"
    return None


class GlyphRecovery:
    """Maps the characters a PDF could not decode back to text through glyph names."""

    def __init__(self, reference: dict[str, dict[int, str]] | None = None) -> None:
        self.reference = load_reference() if reference is None else reference

    def analyse(self, path: str | Path) -> RecoveredText:
        result = RecoveredText()
        doc = pymupdf.open(Path(path))
        try:
            if not self._has_unknown_characters(doc):
                return result

            fonts: dict[str, FontGlyphs] = {}
            seen: set[int] = set()
            for page in doc:
                for xref, _ext, _type, base, *_rest in page.get_fonts(full=True):
                    if xref in seen:
                        continue
                    seen.add(xref)
                    glyphs = read_font_glyphs(doc, xref, base)
                    if glyphs is None:
                        continue
                    tag = f"{TAG_PREFIX}{xref}"
                    for obj, key in _font_dicts_to_tag(doc, xref):
                        doc.xref_set_key(obj, key, f"/{tag}")
                    fonts[tag] = glyphs

            per_font_text: dict[str, list[str]] = defaultdict(list)
            pending: list[tuple[int, tuple[float, float], str, str]] = []
            for index in range(doc.page_count):
                page = doc[index]
                for span in page.get_texttrace():
                    glyphs = fonts.get(span["font"])
                    for ucs, glyph, origin, _bbox in span["chars"]:
                        if ucs != UNKNOWN:
                            continue
                        if glyphs is None:
                            result.unresolved_by_font[span["font"]] += 1
                            continue
                        text = glyphs.text_for(glyph, self.reference)
                        if text is None:
                            result.unresolved_by_font[glyphs.family] += 1
                            continue
                        per_font_text[span["font"]].append(text)
                        pending.append((index + 1, origin_key(origin), span["font"], text))

            rejected: set[str] = set()
            for tag, pieces in per_font_text.items():
                problem = plausibility_problem("".join(pieces))
                if problem:
                    rejected.add(tag)
                    family = fonts[tag].family
                    result.rejected_fonts[f"{family} (obj {fonts[tag].xref})"] = problem
                    logger.warning("glyph recovery rejected for %s in %s: %s", family, Path(path).name, problem)

            for page_number, key, tag, text in pending:
                if tag in rejected:
                    result.unresolved_by_font[fonts[tag].family] += 1
                    continue
                result.pages.setdefault(page_number, {}).setdefault(key, []).append(text)
                result.recovered_by_font[fonts[tag].family] += 1
            return result
        finally:
            doc.close()

    @staticmethod
    def _has_unknown_characters(doc: pymupdf.Document) -> bool:
        for page in doc:
            for span in page.get_texttrace():
                if any(ch[0] == UNKNOWN for ch in span["chars"]):
                    return True
        return False
