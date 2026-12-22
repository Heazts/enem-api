"""PDF parsing with layout awareness, coordinates and image extraction.

ENEM booklets are two-column documents wrapped in decorative furniture (a
repeated ``ENEM2024`` watermark band at the top and bottom of every page, plus a
vertical rule graphic). Naive ``page.get_text()`` returns blocks in an order
that interleaves the two columns, which silently corrupts every statement it
touches. This module therefore:

* assigns each text block to a column using the page mid-line and emits blocks
  in true reading order (page -> column -> vertical position);
* discards page furniture - barcode, running header and footer, back cover - by
  its text where that is enough and by its place on the page where it is not;
* keeps the bounding box of every block so extracted content can be audited
  against the original page;
* extracts embedded images, discarding template furniture by detecting bitmaps
  that repeat across many pages rather than by guessing at sizes, and serving
  each figure the way the page shows it: its colours, its orientation and only
  the part a clipping path lets through;
* reports which pages carry no text layer, so OCR is applied only where it is
  actually needed instead of over the whole document;
* repairs passages whose font has no usable character map by reading the glyph
  names of the embedded font (``importer/glyph_recovery.py``). Only blocks that
  actually contain undecodable characters are rebuilt; every other block keeps
  the exact text the extractor produced.
"""

from __future__ import annotations

import hashlib
import io
import logging
import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf
from PIL import Image

from importer import text_quality
from importer.glyph_recovery import GlyphRecovery, RecoveredText, origin_key
from importer.parsers.image_placement import PlacedImage, placed_images

logger = logging.getLogger(__name__)

WATERMARK_RE = re.compile(r"(?:ENEM\s*\d{4})+", re.IGNORECASE)

# Day marker used by the running footer, e.g. "1º dia" / "1º DIA".
DAY_MARKER_RE = re.compile(r"\d\s*[º°o]?\s*dia", re.IGNORECASE)

# Per-page barcode. The alphabet varies by edition - "*010175AZ3*" in 2024,
# "*AMAR75sab5*" in 2011 - so it is matched by shape rather than by a fixed
# prefix. It names the booklet, so left in place it makes the same question
# hash differently in each colour. The numbers printed beside it may come in the
# same block: the year of the edition ("2015 *AZUL75SAB17*", "*amar25dom2* 2010")
# or the number of the booklet ("01 *010175AZ32*").
BARCODE = r"\*[A-Za-z0-9]{4,}\*"
BARCODE_RE = re.compile(rf"^(?:\d{{1,4}}\s+)*{BARCODE}(?:\s+(?:{BARCODE}|\d{{1,4}}))*$")

# A line that holds nothing but a year. It is the running header of 2010 and
# 2013-2016 ("ENEM 2013", the word being a drawing) or the label of a chart axis.
YEAR_LINE_RE = re.compile(r"^[^\S\n]*(?:19|20)\d{2}[^\S\n]*$", re.MULTILINE)
YEARS_ONLY_RE = re.compile(r"^\s*(?:(?:19|20)\d{2}\s*)+$")
NUMBERS_ONLY_RE = re.compile(r"^[\d\s]+$")

# The running header and footer are looked for in this fraction of the page, at
# its top and at its bottom.
MARGIN_FRACTION = 0.15

# A page with fewer characters than this almost certainly has no text layer.
MIN_TEXT_CHARS_PER_PAGE = 80

# Image formats a browser can display. Anything else has to be re-rendered or it
# reaches the API as bytes no client can show - JPEG 2000 is the common case in
# the INEP booklets.
BROWSER_SAFE_EXTENSIONS = {"png", "jpeg", "jpg", "gif", "webp", "bmp"}

# Colorspaces MuPDF will write straight to PNG. Component count alone is not a
# valid test: Separation(DeviceCMYK,Black) reports n == 1 yet still cannot be
# written, so the colorspace has to be identified by name.
PNG_SAFE_COLORSPACES = {"DeviceGray", "DeviceRGB"}

# Drawings the page is made of rather than photographs stored in it are cut from
# the rendered page, at no more than this many pixels per point.
MAX_ZOOM = 8.0

# A line at least this long that starts and ends this far, in points, from the
# middle of the page shows that the page is printed in a single column there.
LONG_LINE_CHARS = 45
ACROSS_THE_MIDDLE = 30

# Colour spaces in which the numbers of an image mean what they mean outside the
# PDF. In a Separation they are amounts of ink, so a JPEG taken out of the file
# shows up as a negative of what is printed.
PLAIN_COLORSPACES = {"", "DeviceGray", "DeviceRGB", "CalGray", "CalRGB", "ICCBased"}

# An image the page shows less of than this is served cut to the part it shows. A
# frame that trims the border of a picture is not worth a re-render.
WHOLE_IMAGE_FRACTION = 0.9


@dataclass(slots=True)
class TextBlock:
    page: int  # 1-based
    column: int  # 0 = left, 1 = right
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    # True when undecodable glyphs in this block were read back through the
    # glyph names of the embedded font (see ``importer.glyph_recovery``).
    recovered: bool = False

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (self.x0, self.y0, self.x1 - self.x0, self.y1 - self.y0)


@dataclass(slots=True)
class ExtractedImage:
    page: int
    xref: int
    column: int
    x0: float
    y0: float
    x1: float
    y1: float
    width: int
    height: int
    ext: str
    data: bytes
    # Of the stream the PDF embeds, whatever is made of it below.
    sha256: str
    # Why the raw stream was re-rendered, if it was. Empty when the embedded
    # bytes are served as-is.
    rendered_reason: str | None = None
    # False when a clipping path leaves nothing of it on the page.
    shown: bool = True

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (self.x0, self.y0, self.x1 - self.x0, self.y1 - self.y0)

    @property
    def identity(self) -> tuple[str, str | None]:
        """Tells the pictures of a question apart: two can be cut from one scan."""
        return (self.sha256, self.rendered_reason)

    @property
    def name(self) -> str:
        """File name, without the extension: one for each way of rendering a stream."""
        if self.rendered_reason is None:
            return self.sha256[:12]
        return f"{self.sha256[:12]}-{hashlib.sha256(self.rendered_reason.encode()).hexdigest()[:8]}"


@dataclass(slots=True)
class PageInfo:
    number: int
    width: float
    height: float
    char_count: int
    has_text_layer: bool
    single_column: bool = False


@dataclass
class ParsedPdf:
    path: Path
    page_count: int
    pages: list[PageInfo] = field(default_factory=list)
    blocks: list[TextBlock] = field(default_factory=list)
    images: list[ExtractedImage] = field(default_factory=list)
    # Characters repaired through glyph names, and the blocks they landed in.
    recovered_characters: int = 0
    recovered_blocks: int = 0
    recovery_summary: dict | None = None

    @property
    def pages_needing_ocr(self) -> list[int]:
        return [p.number for p in self.pages if not p.has_text_layer]

    @property
    def text_was_recovered(self) -> bool:
        return self.recovered_blocks > 0


@dataclass(slots=True)
class _PageText:
    """Text of one page while its furniture is still being told apart."""

    height: float
    # Blocks whose own text does not give them away as furniture.
    blocks: list[TextBlock] = field(default_factory=list)
    # Blocks already discarded; the barcode and the footer among them mark the
    # lines on which nothing but furniture is printed.
    furniture: list[TextBlock] = field(default_factory=list)
    # Where a line holds nothing but a year, in whole points.
    year_spots: set[tuple[int, int]] = field(default_factory=set)


def _is_booklet_footer(text: str) -> bool:
    """True for the running footer that identifies the booklet.

    The separator changes between editions - "• ... 1º DIA • CADERNO 1 • AZUL"
    in 2024, "CH - 1º dia | Caderno 1 - AZUL" in 2011 - so it is matched by the
    day marker plus "caderno" rather than by any one separator. Left in place it
    is appended to the statement, and because it names the colour the same
    question then hashes differently in every booklet.
    """
    return "CADERNO" in text.upper() and bool(DAY_MARKER_RE.search(text))


def _is_furniture(text: str) -> bool:
    """True for decorative watermark blocks that carry no exam content.

    The watermark band is the token ``ENEM<year>`` repeated across the page, but
    individual glyphs are occasionally mangled in the text layer (``ENEM20E4``),
    so a strict pattern-strip leaves residue behind. Counting the repetitions is
    robust to that: no genuine exam block repeats ``ENEM`` five times.
    """
    if "".join(text.upper().split()).count("ENEM") >= 5:  # 2025 spaces it: "E N E M 2 0 2 5"
        return True

    stripped = text.strip()
    if BARCODE_RE.match(stripped) or _is_booklet_footer(stripped):
        return True

    # Watermark residue, but only when a watermark was actually present.
    # A bare short block is legitimate content: maths and science questions
    # label figure-based alternatives with a lone "A".."E".
    if not WATERMARK_RE.search(stripped):
        return False
    return len(WATERMARK_RE.sub("", stripped).strip()) < 3


def _year_spots(page: pymupdf.Page, contents: Iterable[str]) -> set[tuple[int, int]]:
    """Positions on the page where a line holds nothing but a year.

    Read line by line because the year of the header often comes in the block of
    the page barcode, whose own position says nothing about it.
    """
    if not any(YEAR_LINE_RE.search(content) for content in contents):
        return set()
    return {
        (round(line["bbox"][0]), round(line["bbox"][1]))
        for block in page.get_text("dict", flags=pymupdf.TEXTFLAGS_BLOCKS)["blocks"]
        for line in block.get("lines", ())
        if YEAR_LINE_RE.fullmatch("".join(span["text"] for span in line["spans"]))
    }


def _content_blocks(pages: list[_PageText], repeat_page_fraction: float) -> list[TextBlock]:
    """Blocks in reading order, without what only its place shows to be furniture.

    Read as content, each of these joined whatever the previous column or page
    ended with - usually alternative E of its last question:

    * the year of the edition in the running header. By its text it could be the
      label of a chart axis, so it is taken for the header only where the
      document prints a year at that same spot on page after page;
    * whatever shares a line with the page barcode (the header) or with the name
      of the booklet (the footer): page and booklet numbers, "2ª aplicação";
    * the numbers on a page that holds nothing else. It is the back cover, with
      the year of the edition or the number of the booklet.
    """
    pages_per_spot = Counter(spot for page in pages for spot in page.year_spots)
    threshold = max(2, int(len(pages) * repeat_page_fraction))
    header_years = {spot for spot, count in pages_per_spot.items() if count >= threshold}

    def in_header_year_spot(block: TextBlock) -> bool:
        x, y = round(block.x0), round(block.y0)
        return any(abs(x - spot_x) <= 1 and abs(y - spot_y) <= 1 for spot_x, spot_y in header_years)

    content: list[TextBlock] = []
    for page in pages:
        margin = MARGIN_FRACTION * page.height
        header_bottom = max(
            (b.y1 for b in page.furniture if b.y1 <= margin and BARCODE_RE.match(b.text.strip())),
            default=float("-inf"),
        )
        footer_top = min(
            (b.y0 for b in page.furniture if b.y0 >= page.height - margin and _is_booklet_footer(b.text)),
            default=float("inf"),
        )
        kept = [
            block
            for block in page.blocks
            if block.y1 > header_bottom + 1
            and block.y0 < footer_top - 1
            and not (YEARS_ONLY_RE.match(block.text) and in_header_year_spot(block))
        ]
        if not all(NUMBERS_ONLY_RE.match(block.text) for block in kept):
            content.extend(sorted(kept, key=lambda b: (b.column, b.y0, b.x0)))
    return content


class PdfDocumentParser:
    """Extracts ordered text and content images from an exam PDF."""

    def __init__(
        self,
        *,
        min_image_pixels: int = 2500,
        max_aspect_ratio: float = 8.0,
        repeat_page_fraction: float = 0.25,
        glyph_recovery: GlyphRecovery | None | bool = True,
    ) -> None:
        self.min_image_pixels = min_image_pixels
        self.max_aspect_ratio = max_aspect_ratio
        self.repeat_page_fraction = repeat_page_fraction
        if glyph_recovery is True:
            glyph_recovery = GlyphRecovery()
        self.glyph_recovery = glyph_recovery or None

    def parse(self, path: str | Path, *, extract_images: bool = True) -> ParsedPdf:
        path = Path(path)
        recovered: RecoveredText | None = None
        if self.glyph_recovery is not None:
            try:
                recovered = self.glyph_recovery.analyse(path)
            except Exception as exc:  # noqa: BLE001 - recovery is best effort
                logger.warning("glyph recovery failed for %s: %s", path.name, exc)
        doc = pymupdf.open(path)
        try:
            parsed = ParsedPdf(path=path, page_count=doc.page_count)
            if recovered is not None and recovered.recovered:
                parsed.recovery_summary = recovered.summary()
            raw_images: list[ExtractedImage] = []
            page_texts: list[_PageText] = []

            for index in range(doc.page_count):
                page = doc[index]
                number = index + 1
                mid_x = page.rect.width / 2

                text = page.get_text()
                parsed.pages.append(
                    PageInfo(
                        number=number,
                        width=page.rect.width,
                        height=page.rect.height,
                        char_count=len(text.strip()),
                        has_text_layer=len(text.strip()) >= MIN_TEXT_CHARS_PER_PAGE,
                    )
                )

                raw_blocks = page.get_text("blocks")
                parsed.pages[-1].single_column = _is_single_column(raw_blocks, mid_x)
                fixes = recovered.for_page(number) if recovered is not None else None
                rebuilt: set[int] = set()
                if fixes:
                    raw_blocks, rebuilt = self._apply_recovery(page, raw_blocks, fixes, parsed)

                page_text = _PageText(height=page.rect.height)
                for index, (x0, y0, x1, y1, content, _no, btype) in enumerate(raw_blocks):
                    if btype != 0 or not content.strip():
                        continue
                    block = TextBlock(
                        page=number,
                        column=0 if x0 < mid_x else 1,
                        x0=x0,
                        y0=y0,
                        x1=x1,
                        y1=y1,
                        text=content,
                        recovered=index in rebuilt,
                    )
                    (page_text.furniture if _is_furniture(content) else page_text.blocks).append(block)
                page_text.year_spots = _year_spots(
                    page, (block.text for block in (*page_text.blocks, *page_text.furniture))
                )
                page_texts.append(page_text)

                if extract_images:
                    raw_images.extend(self._page_images(doc, page, number, mid_x))

            parsed.blocks = _content_blocks(page_texts, self.repeat_page_fraction)
            if extract_images:
                parsed.images = self._drop_repeating(raw_images, doc.page_count)
            return parsed
        finally:
            doc.close()

    @staticmethod
    def _apply_recovery(
        page: pymupdf.Page,
        blocks: list,
        fixes: dict[tuple[float, float], list[str]],
        parsed: ParsedPdf,
    ) -> tuple[list, set[int]]:
        """Rebuild only the blocks that hold undecodable characters.

        The character-level layout (``rawdict``) yields the same blocks, lines
        and characters as the ``blocks`` output, with the origin of every glyph.
        A recovered character is addressed by that origin, so a block is
        rebuilt from its characters with the repaired ones swapped in. Blocks
        without undecodable characters are returned untouched - their text, and
        therefore the hash of every question built from them, does not change.

        Returns the blocks and the indexes of those that were rebuilt.
        """

        def box_key(box) -> tuple[float, float, float, float]:
            return tuple(round(value, 1) for value in box)

        layout: dict[tuple, list[dict]] = {}
        for block in page.get_text("rawdict", flags=pymupdf.TEXTFLAGS_BLOCKS)["blocks"]:
            if block.get("type") == 0:
                layout.setdefault(box_key(block["bbox"]), []).append(block)

        rebuilt_blocks = []
        rebuilt_indexes: set[int] = set()
        for index, entry in enumerate(blocks):
            x0, y0, x1, y1, content, number, btype = entry
            candidates = layout.get(box_key((x0, y0, x1, y1)))
            if btype != 0 or not candidates or not text_quality.junk_count(content):
                rebuilt_blocks.append(entry)
                continue
            block = candidates.pop(0)
            lines: list[str] = []
            replaced = 0
            for line in block["lines"]:
                characters: list[str] = []
                for span in line["spans"]:
                    for char in span["chars"]:
                        queue = fixes.get(origin_key(char["origin"]))
                        if queue:
                            characters.append(queue.pop(0))
                            replaced += 1
                        else:
                            characters.append(char["c"])
                lines.append("".join(characters))
            if not replaced:
                rebuilt_blocks.append(entry)
                continue
            parsed.recovered_characters += replaced
            parsed.recovered_blocks += 1
            rebuilt_indexes.add(index)
            rebuilt_blocks.append((x0, y0, x1, y1, "\n".join(lines) + "\n", number, btype))
        return rebuilt_blocks, rebuilt_indexes

    def _page_images(
        self, doc: pymupdf.Document, page: pymupdf.Page, number: int, mid_x: float
    ) -> list[ExtractedImage]:
        """The content images of a page, once for each time the page draws them."""
        by_size: defaultdict[tuple[int, int], dict[str, tuple[tuple, dict]]] = defaultdict(dict)
        for info in page.get_images(full=True):
            try:
                raw = doc.extract_image(info[0])
            except Exception:  # pragma: no cover - broken xref
                continue
            size = (raw.get("width", 0), raw.get("height", 0))
            if not self._is_content(*size):
                continue
            # The raw stream is what the PDF stores, not what it displays. Hash
            # it before any re-render so the identity of an image stays stable
            # across runs and across the template-detection pass below.
            by_size[size].setdefault(hashlib.sha256(raw["image"]).hexdigest(), (info, raw))
        if not by_size:
            return []

        # The engine names no image. The size tells which one it draws, except
        # for pictures of the same size, which only their pixels tell apart.
        boxes = {
            digest: page.get_image_rects(info[0]) or [page.get_image_bbox(info)]
            for alike in by_size.values()
            if len(alike) > 1
            for digest, (info, _) in alike.items()
        }
        out: dict[tuple, ExtractedImage] = {}
        for place in placed_images(page):
            for digest, (info, raw) in by_size.get(place.size, {}).items():
                # 2005 draws some figures twice in the same place.
                key = (digest, *(round(value) for value in place.visible))
                if key in out or (digest in boxes and not any(place.fills(box) for box in boxes[digest])):
                    continue
                out[key] = self._drawn_image(doc, page, place, info, raw, digest, number, mid_x)
                break
        return list(out.values())

    def _drawn_image(
        self,
        doc: pymupdf.Document,
        page: pymupdf.Page,
        place: PlacedImage,
        info: tuple,
        raw: dict,
        digest: str,
        number: int,
        mid_x: float,
    ) -> ExtractedImage:
        """One drawing of an image: what the page shows of it, for a browser to show."""
        part = place.visible_pixels if place.visible_fraction < WHOLE_IMAGE_FRACTION else None
        shown = part is None or self._is_content(part.width, part.height)
        width, height = place.size
        data, ext, reason = raw["image"], raw.get("ext", "png"), None
        if shown and doc.xref_get_key(info[0], "ImageMask")[1] == "true":
            data, width, height = _cut_from_page(page, place)
            ext, reason = "png", "stencil"
        elif shown:
            data, ext, reason = self._displayable(doc, info, raw)
            if part is not None or place.turns:
                data, width, height, note = _as_drawn(data, part, place.turns)
                ext, reason = "png", f"{reason},{note}" if reason else note
        return ExtractedImage(
            page=number,
            xref=info[0],
            column=0 if place.visible.x0 < mid_x else 1,
            x0=place.visible.x0,
            y0=place.visible.y0,
            x1=place.visible.x1,
            y1=place.visible.y1,
            width=width,
            height=height,
            ext=ext,
            data=data,
            sha256=digest,
            rendered_reason=reason,
            shown=shown,
        )

    def _is_content(self, width: int, height: int) -> bool:
        return width * height >= self.min_image_pixels and not self._is_strip(width, height)

    def _is_strip(self, width: int, height: int) -> bool:
        """Rules, sidebars and decorative strips."""
        return max(width, height) / max(1, min(width, height)) > self.max_aspect_ratio

    def _displayable(self, doc: pymupdf.Document, info: tuple, raw: dict) -> tuple[bytes, str, str | None]:
        """Return bytes a browser can actually show, re-rendering when needed.

        Serving the embedded stream verbatim is wrong whenever the PDF asks for
        it to be *interpreted*: a CMYK JPEG comes out with swapped colours, one
        in a Separation comes out as a negative. A ``/Decode [1 0]`` array means
        the image is stored inverted, an SMask carries the transparency separately,
        and JPEG 2000 does not render at all outside Safari. In each of those
        cases the faithful result is what the page displays, so the image is
        rendered through MuPDF and stored as PNG. Images with none of those
        traits keep their original bytes, which is both smaller and byte-exact.
        """
        xref, smask_xref, colorspace = info[0], info[1], info[5]
        ext = raw.get("ext", "png")
        reasons = []
        if ext.lower() not in BROWSER_SAFE_EXTENSIONS:
            reasons.append(f"format:{ext}")
        if raw.get("colorspace") not in (1, 3):
            reasons.append(f"colorspace:{raw.get('colorspace')}")
        if smask_xref:
            reasons.append("smask")
        try:
            decode = doc.xref_get_key(xref, "Decode")
            if decode and decode[0] == "array":
                reasons.append("decode-array")
        except Exception:  # pragma: no cover - key lookup is best effort
            pass
        if not reasons and ext != "png" and colorspace not in PLAIN_COLORSPACES:
            # A stream that is no image file by itself was made into a PNG by the
            # engine, which reads the colour space; a JPEG is copied as it is.
            reasons.append(f"colorspace:{colorspace}")

        if not reasons:
            return raw["image"], ext, None

        try:
            pix = pymupdf.Pixmap(doc, xref)
            if pix.colorspace.name not in PNG_SAFE_COLORSPACES:
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            if smask_xref:
                try:
                    mask = pymupdf.Pixmap(doc, smask_xref)
                    if mask.colorspace is None or mask.colorspace.name != "DeviceGray":
                        mask = pymupdf.Pixmap(pymupdf.csGRAY, mask)
                    pix = pymupdf.Pixmap(pix, mask)
                except Exception:  # pragma: no cover - unusable mask
                    logger.debug("could not apply smask %s for image %s", smask_xref, xref)
            return pix.tobytes("png"), "png", ",".join(reasons)
        except Exception as exc:
            # Keeping the original bytes is better than dropping the figure:
            # the question still carries its image, just in a format some
            # clients cannot display. The reason is recorded either way.
            logger.warning("could not render image %s (%s): %s", xref, ",".join(reasons), exc)
            return raw["image"], ext, None

    def _drop_repeating(self, images: list[ExtractedImage], page_count: int) -> list[ExtractedImage]:
        """Remove logos/templates, identical bitmaps present on many pages, and
        whatever no page shows."""
        if not images or page_count == 0:
            return images
        pages_per_hash: dict[str, set[int]] = {}
        for img in images:
            pages_per_hash.setdefault(img.sha256, set()).add(img.page)

        threshold = max(2, int(page_count * self.repeat_page_fraction))
        furniture = {h for h, pages in pages_per_hash.items() if len(pages) >= threshold}
        if furniture:
            logger.info("discarding %s repeating template image(s)", len(furniture))
        return [img for img in images if img.shown and img.sha256 not in furniture]


def _is_single_column(blocks: list, mid_x: float) -> bool:
    """True when most of the running text of a page crosses its middle."""
    long = across = 0
    for x0, _y0, x1, _y1, text, _number, kind in blocks:
        lines = [line for line in text.splitlines() if len(line.strip()) >= LONG_LINE_CHARS] if kind == 0 else []
        long += len(lines)
        if x0 < mid_x - ACROSS_THE_MIDDLE and x1 > mid_x + ACROSS_THE_MIDDLE:
            across += len(lines)
    return across >= 3 and across > 0.6 * long


def _cut_from_page(page: pymupdf.Page, place: PlacedImage) -> tuple[bytes, int, int]:
    """A stencil as the page shows it: PNG, its width and height.

    A stencil only tells where the page gets ink. The colour of the ink, which
    may be white, and what lies under it are found on the page alone.
    """
    width, height = place.size
    area = max(place.area.width * place.area.height, 1.0)
    zoom = min(max(math.sqrt(width * height / area), 1.0), MAX_ZOOM)
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=place.visible, alpha=False)
    return pixmap.tobytes("png"), pixmap.width, pixmap.height


TURN_NAMES = {
    Image.Transpose.TRANSPOSE: "sideways",
    Image.Transpose.FLIP_LEFT_RIGHT: "mirrored",
    Image.Transpose.FLIP_TOP_BOTTOM: "flipped",
}


def _as_drawn(data: bytes, part: pymupdf.IRect | None, turns: list[Image.Transpose]) -> tuple[bytes, int, int, str]:
    """An image as the page draws it: PNG, its width and height, and a note of what was done."""
    notes = []
    image = Image.open(io.BytesIO(data))
    if part is not None:
        image = image.crop(tuple(part))
        notes.append(f"clip:{part.width}x{part.height}+{part.x0}+{part.y0}")
    for turn in turns:
        image = image.transpose(turn)
    if turns:
        notes.append("drawn:" + "-".join(TURN_NAMES[turn] for turn in turns))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue(), image.width, image.height, ",".join(notes)


def page_text(parsed: ParsedPdf, page: int) -> str:
    return "\n".join(b.text for b in parsed.blocks if b.page == page)
