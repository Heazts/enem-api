"""Build ``importer/data/glyph_reference.json`` from the official PDFs.

The glyph recovery in ``importer/glyph_recovery.py`` needs to know which
character sits at each glyph index of the *complete* fonts the INEP booklets
were typeset with (ArialMT, Arial-BoldMT, ...). That knowledge is not typed in
by hand: it is read from complete copies of those fonts that other official
INEP PDFs embed **together with their cmap**.

Rules:

* Only fonts with the original glyph numbering are used (``numGlyphs`` >=
  900). Small subsets are renumbered - glyph 3 is no longer the space - so
  their indices say nothing about the complete font.
* The character for a glyph comes from the font's own Unicode cmap, or from
  its ``post`` glyph names through the Adobe Glyph List when it has no Unicode
  cmap. C0/C1 control codes and Private Use Area values are ignored: they are
  Windows-1252 aliases and symbol-font codes, not characters.
* A glyph index is kept only when **every** copy of the font found in the
  corpus agrees on its character. Different releases of Arial span this corpus
  (1 674 to 4 548 glyphs) and agree on every index the damaged booklets use.

The script also runs an independent check: in CFF subsets that carry both
numbered glyphs (``g70``) and standard ones (``c``), a numbered glyph whose
outline is byte-identical to a standard one must map to that same character.

Usage::

    python -m scripts.build_glyph_reference            # scans data/raw
    python -m scripts.build_glyph_reference --check    # only runs the check
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import logging
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pymupdf
from fontTools.agl import toUnicode
from fontTools.cffLib import CFFFontSet
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from importer.glyph_recovery import (  # noqa: E402
    NUMBERED_NAME_RE,
    REFERENCE_PATH,
    normalize_family,
)

logger = logging.getLogger("build_glyph_reference")

MIN_FULL_NUMBERING = 900

# Families the INEP booklets were typeset with. Others are left out to keep
# the table small; add a family here if a damaged booklet needs it.
FAMILIES = {
    "ArialMT",
    "Arial-BoldMT",
    "Arial-ItalicMT",
    "Arial-BoldItalicMT",
    "TimesNewRomanPSMT",
    "TimesNewRomanPS-BoldMT",
    "TimesNewRomanPS-ItalicMT",
    "TimesNewRomanPS-BoldItalicMT",
    "SymbolMT",
    "CambriaMath",
    "ComicSansMS",
}


def _is_character(code: int) -> bool:
    if code < 0x20 or 0x7F <= code <= 0x9F:
        return False
    if 0xE000 <= code <= 0xF8FF:
        return False
    return True


def font_characters(font: TTFont) -> dict[int, str]:
    """Glyph index -> character, from the Unicode cmap or the post names."""
    table: dict[int, str] = {}
    cmap = font.getBestCmap() or {}
    for code, name in sorted(cmap.items()):
        if not _is_character(code):
            continue
        gid = font.getGlyphID(name)
        table.setdefault(gid, chr(code))
    if table:
        return table
    if "post" in font and font["post"].formatType == 2.0:
        for gid, name in enumerate(font.getGlyphOrder()):
            text = toUnicode(name)
            if text and all(_is_character(ord(ch)) for ch in text):
                table[gid] = text
    return table


def iter_embedded_fonts(paths: list[Path]):
    """Yield (pdf path, pdf sha256, base name, font bytes) once per distinct font."""
    pymupdf.TOOLS.mupdf_display_errors(False)
    seen: set[str] = set()
    for path in paths:
        try:
            doc = pymupdf.open(path)
        except Exception:  # noqa: BLE001 - unreadable file, skip
            continue
        pdf_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        fonts: dict[int, str] = {}
        for page in doc:
            for xref, _ext, _type, base, *_rest in page.get_fonts(full=True):
                fonts.setdefault(xref, base)
        for xref, base in fonts.items():
            try:
                content = doc.extract_font(xref)[3]
            except Exception:  # noqa: BLE001
                continue
            if not content:
                continue
            digest = hashlib.sha1(content).hexdigest()
            if digest in seen:
                continue
            seen.add(digest)
            yield path, pdf_sha, base, content
        doc.close()


def build(paths: list[Path]) -> dict:
    votes: dict[str, dict[int, Counter]] = defaultdict(lambda: defaultdict(Counter))
    versions: dict[str, set[int]] = defaultdict(set)
    sources: dict[str, dict[str, str]] = defaultdict(dict)

    for path, pdf_sha, base, content in iter_embedded_fonts(paths):
        family = normalize_family(base)
        if family not in FAMILIES:
            continue
        try:
            font = TTFont(io.BytesIO(content), lazy=True)
            glyph_count = font["maxp"].numGlyphs
        except Exception:  # noqa: BLE001 - CFF or broken font: no numbering to learn
            continue
        if glyph_count < MIN_FULL_NUMBERING:
            continue
        try:
            characters = font_characters(font)
        except Exception:  # noqa: BLE001 - truncated or malformed cmap: learn nothing from it
            continue
        if not characters:
            continue
        versions[family].add(glyph_count)
        sources[family][path.name] = pdf_sha
        for gid, char in characters.items():
            votes[family][gid][char] += 1

    fonts = {}
    for family in sorted(votes):
        glyphs = {}
        disagreements = 0
        for gid in sorted(votes[family]):
            counter = votes[family][gid]
            if len(counter) == 1:
                glyphs[str(gid)] = next(iter(counter))
            else:
                disagreements += 1
        fonts[family] = {
            "glyph_counts_seen": sorted(versions[family]),
            "disagreeing_indices_dropped": disagreements,
            "source_documents": [{"file": name, "sha256": sha} for name, sha in sorted(sources[family].items())[:20]],
            "source_document_count": len(sources[family]),
            "glyphs": glyphs,
        }
    return {
        "description": (
            "Glyph index -> character for the complete fonts used by INEP booklets. "
            "Read from the Unicode cmap of complete fonts embedded in official INEP PDFs; "
            "an index is kept only when every copy found agrees."
        ),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "min_glyph_count": MIN_FULL_NUMBERING,
        "fonts": fonts,
    }


def check_twins(paths: list[Path], reference: dict[str, dict[int, str]]) -> Counter:
    """Numbered glyphs with a byte-identical standard twin must agree with the table."""
    result: Counter = Counter()
    for _path, _sha, base, content in iter_embedded_fonts(paths):
        family = normalize_family(base)
        table = reference.get(family)
        if not table:
            continue
        try:
            cff = CFFFontSet()
            cff.decompile(io.BytesIO(content), None)
            top = cff[cff.fontNames[0]]
            if getattr(top, "ROS", None):
                continue
            strings = top.CharStrings
            charset = list(top.charset)
        except Exception:  # noqa: BLE001 - not a bare CFF font, or one without a charset
            continue
        by_outline: dict[bytes, list[str]] = defaultdict(list)
        for name in charset:
            try:
                charstring = strings[name]
                charstring.compile()
                by_outline[charstring.bytecode].append(name)
            except Exception:  # noqa: BLE001
                continue
        for names in by_outline.values():
            numbered = [n for n in names if NUMBERED_NAME_RE.match(n)]
            standard = [n for n in names if not NUMBERED_NAME_RE.match(n) and toUnicode(n)]
            if not numbered or not standard:
                continue
            expected = toUnicode(standard[0])
            for name in numbered:
                index = int(NUMBERED_NAME_RE.match(name).group(1))
                got = table.get(index)
                if got is None:
                    result["twin_not_in_table"] += 1
                elif got == expected:
                    result["twin_agrees"] += 1
                elif len(expected) == 1 and expected.isspace() and got.isspace():
                    result["twin_agrees"] += 1  # space / no-break space share one outline
                else:
                    result["twin_disagrees"] += 1
                    logger.warning("twin mismatch %s %s: table %r vs %r", family, name, got, expected)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--raw-dir", type=Path, default=ROOT / "data" / "raw")
    parser.add_argument("--output", type=Path, default=REFERENCE_PATH)
    parser.add_argument("--check", action="store_true", help="only verify the existing table")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    paths = sorted(args.raw_dir.rglob("*.pdf"))
    if not paths:
        print(f"no PDFs under {args.raw_dir}; run the importer first", file=sys.stderr)
        return 1

    if not args.check:
        payload = build(paths)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
            encoding="utf-8",
        )
        summary = {family: len(entry["glyphs"]) for family, entry in payload["fonts"].items()}
        print(f"wrote {args.output} {summary}")

    stored = json.loads(args.output.read_text(encoding="utf-8"))
    reference = {
        family: {int(gid): char for gid, char in entry["glyphs"].items()} for family, entry in stored["fonts"].items()
    }
    print("twin check:", dict(check_twins(paths, reference)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
