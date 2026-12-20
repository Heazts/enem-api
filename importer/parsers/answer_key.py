"""Official answer key (gabarito) parsing.

The published gabarito is a compact table. Most rows are ``<number> <letter>``,
but the day-1 foreign-language block is printed as a two-column table under an
``INGLES ESPANHOL`` heading:

    INGLES ESPANHOL
    1 C C
    2 A D
    3 A D
    4 A D
    5 E A

Questions 2..5 have a *different* correct answer depending on which language
version the candidate sat. Reading only the first letter - as a naive
``(\\d+)\\s+([A-E])`` scan does - silently records the English key as if it were
universal, which is wrong for four of the five questions.

In 2009 a single file serves all four colours of a day: a table with one
``<number> <letter>`` column pair per colour under a ``Gab_Azul Gab_Amarelo ...``
heading. Read as a token stream it yields the first colour's letter for every
row, which is the wrong key for the other three booklets. Such a table is only
read for an explicitly requested colour, by column; without one it yields
nothing.

Nothing here infers an answer. A number absent from the document is absent from
the result.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf

logger = logging.getLogger(__name__)

DUAL_ROW_RE = re.compile(r"^(\d{1,3})\s+([A-E])\s+([A-E])$")
SINGLE_ROW_RE = re.compile(r"^(\d{1,3})\s+([A-E])$")
CANCELLED_ROW_RE = re.compile(r"^(\d{1,3})\s+(anulad\w+)$", re.IGNORECASE)

LANGUAGE_HEADER_TOKENS = {
    "ingles": "en",
    "espanhol": "es",
}

# "Questões de 91 a 95 (opção inglês)" - the heading that opens each
# foreign-language block inside a booklet.
BOOKLET_LANGUAGE_HEADING_RE = re.compile(
    r"quest[oõ]es\s+de\s+(\d+)\s+a\s+(\d+)\s*\(\s*op[cç][aã]o\s*:?\s*(\w+)\s*\)",
    re.IGNORECASE,
)

# "Gab_Amarelo" - one column heading of a key table shared by several colours.
COLOUR_COLUMN_RE = re.compile(r"^gab_([a-z]+)$")

# A marked booklet is only trusted when nearly every question in it yields one
# unambiguous mark. Below this share the layout was not understood, and no
# answer is taken from the document at all.
MARKED_BOOKLET_MIN_RESOLVED = 0.85
MARKED_BOOKLET_MIN_QUESTIONS = 30


def _strip_accents(value: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFD", value) if unicodedata.category(ch) != "Mn")


@dataclass(slots=True)
class AnswerEntry:
    number: int
    letter: str | None
    language: str  # 'pt-BR', 'en' or 'es'
    page: int | None = None
    cancelled: bool = False


@dataclass
class AnswerKeyDocument:
    entries: list[AnswerEntry] = field(default_factory=list)
    dual_language_numbers: set[int] = field(default_factory=set)

    def letter_for(self, number: int, language: str = "pt-BR") -> str | None:
        for entry in self.entries:
            if entry.number == number and entry.language == language:
                return entry.letter
        return None

    def as_mapping(self) -> dict[tuple[int, str], str | None]:
        return {(e.number, e.language): e.letter for e in self.entries}

    @property
    def numbers(self) -> set[int]:
        return {e.number for e in self.entries}


class AnswerKeyParser:
    """Parses a gabarito PDF into per-language answer entries."""

    def parse(self, path: str | Path, *, colour: str | None = None) -> AnswerKeyDocument:
        """Parse a key file; ``colour`` selects the column of a multi-colour table."""
        doc = pymupdf.open(Path(path))
        try:
            # Some official "gabarito" files are the complete booklet with a
            # green circle drawn around the correct alternative. Scanning their
            # text as a compact answer table produces stray, incorrect entries.
            if doc.page_count >= 20:
                return self._parse_marked_booklet(doc) or AnswerKeyDocument()

            if self._colour_columns(doc[0]):
                return self._parse_colour_table(doc, colour)

            document = AnswerKeyDocument()
            seen: set[tuple[int, str]] = set()

            for index in range(doc.page_count):
                self._parse_page(
                    text=doc[index].get_text(),
                    page_number=index + 1,
                    document=document,
                    seen=seen,
                )

            document.entries.sort(key=lambda e: (e.number, e.language))
            return document
        finally:
            doc.close()

    @staticmethod
    def _colour_columns(page: pymupdf.Page) -> list[tuple[str, float, float]]:
        """``(colour, x_start, y)`` of each ``Gab_<colour>`` heading, left to right.

        Only a page with two or more such headings is a multi-colour table. A
        column starts at the colour label printed just before its heading
        ("Azul Gab_Azul") and ends where the next column starts.
        """
        words = page.get_text("words")
        headings = []
        for word in words:
            match = COLOUR_COLUMN_RE.match(_strip_accents(word[4]).lower())
            if match:
                label = [
                    other
                    for other in words
                    if abs(other[1] - word[1]) < 3 and other[2] <= word[0] + 1 and other is not word
                ]
                start = max(label, key=lambda other: other[0])[0] if label else word[0]
                headings.append((match.group(1), start, word[1]))
        headings.sort(key=lambda heading: heading[1])
        return headings if len({colour for colour, _, _ in headings}) >= 2 else []

    def _parse_colour_table(self, doc: pymupdf.Document, colour: str | None) -> AnswerKeyDocument:
        document = AnswerKeyDocument()
        wanted = _strip_accents(colour or "").lower()
        if not wanted:
            logger.warning("key table covers several colours and no colour was given; nothing read")
            return document

        seen: set[int] = set()
        for index in range(doc.page_count):
            page = doc[index]
            columns = self._colour_columns(page)
            names = [name for name, _, _ in columns]
            if wanted not in names:
                if columns:
                    logger.warning("key table has no %s column (has %s); nothing read", wanted, ", ".join(names))
                    return AnswerKeyDocument()
                continue
            position = names.index(wanted)
            _, x_start, header_y = columns[position]
            x_end = columns[position + 1][1] if position + 1 < len(columns) else page.rect.width + 1

            rows: dict[int, list[tuple[float, str]]] = {}
            for x0, y0, _x1, _y1, text, *_ in page.get_text("words"):
                if y0 > header_y + 2 and x_start - 1 <= x0 < x_end - 1:
                    rows.setdefault(round(y0 / 3), []).append((x0, text.strip()))
            for _, cells in sorted(rows.items()):
                tokens = [text for _, text in sorted(cells)]
                if len(tokens) != 2 or not tokens[0].isdigit():
                    continue
                number = int(tokens[0])
                if not 1 <= number <= 250 or number in seen:
                    continue
                answer = tokens[1]
                if len(answer) == 1 and answer.upper() in "ABCDE":
                    entry = AnswerEntry(number=number, letter=answer.upper(), language="pt-BR", page=index + 1)
                elif _strip_accents(answer).lower().startswith("anulad"):
                    entry = AnswerEntry(
                        number=number, letter=None, language="pt-BR", page=index + 1, cancelled=True
                    )
                else:
                    continue
                seen.add(number)
                document.entries.append(entry)

        document.entries.sort(key=lambda e: (e.number, e.language))
        return document

    @staticmethod
    def _is_answer_mark(drawing: dict) -> bool:
        """The ring INEP draws around the correct alternative.

        It is a stroked, unfilled ellipse about the size of the alternative
        bullet. The colour changed between the two days of 2010 - pure green
        (0, 0.67, 0) on day 1, teal (0, 0.5, 0.5) on day 2 - so the test is "no
        red, clearly green" rather than one exact colour.
        """
        rect = drawing["rect"]
        stroke = drawing.get("color")
        if not stroke or drawing.get("fill"):
            return False
        red, green, _blue = stroke[:3]
        return red < 0.1 and green >= 0.45 and 10 < rect.width < 20 and 8 < rect.height < 16

    def _parse_marked_booklet(self, doc: pymupdf.Document) -> AnswerKeyDocument | None:
        """Read the ringed alternative of every question that has exactly one.

        A question is answered only when its span holds exactly five
        alternative bullets and exactly one ring centred on one of them;
        anything else (a table drawn with bullet-like squares, a figure-based
        alternative block) leaves that question without an answer rather than
        guessing. The foreign-language block is printed twice under the same
        numbers, so each question is tagged with the language of the
        "(opção inglês/espanhol)" heading that precedes it.
        """
        headers: list[tuple[tuple[int, int, float, float], int]] = []
        green: list[tuple[tuple[int, int, float, float], pymupdf.Rect, int]] = []
        alternatives: list[tuple[tuple[int, int, float, float], pymupdf.Rect]] = []
        language_headings: list[tuple[tuple[int, int, float, float], str, int, int]] = []

        for page_index, page in enumerate(doc):
            mid_x = page.rect.width / 2

            def position(
                rect: pymupdf.Rect, page_index: int = page_index, mid_x: float = mid_x
            ) -> tuple[int, int, float, float]:
                return (page_index, int(rect.x0 >= mid_x), rect.y0, rect.x0)

            for x0, y0, x1, y1, content, _no, btype in page.get_text("blocks"):
                if btype != 0:
                    continue
                match = BOOKLET_LANGUAGE_HEADING_RE.search(content)
                if match:
                    code = LANGUAGE_HEADER_TOKENS.get(_strip_accents(match.group(3)).lower())
                    if code:
                        language_headings.append(
                            (
                                position(pymupdf.Rect(x0, y0, x1, y1)),
                                code,
                                int(match.group(1)),
                                int(match.group(2)),
                            )
                        )

            words = page.get_text("words")
            for word in words:
                if word[4].lower() not in {"questão", "quest�o"}:
                    continue
                number = next(
                    (
                        int(other[4])
                        for other in words
                        if re.fullmatch(r"[0-9]{1,3}", other[4])
                        and 1 <= int(other[4]) <= 250
                        and 0 < other[0] - word[2] < 15
                        and abs(other[1] - word[1]) < 2
                    ),
                    None,
                )
                if number is not None:
                    headers.append((position(pymupdf.Rect(word[:4])), number))

            for drawing in page.get_drawings():
                rect = drawing["rect"]
                fill = drawing.get("fill")
                if self._is_answer_mark(drawing):
                    green.append((position(rect), rect, page_index + 1))
                elif (
                    fill
                    and all(0.08 < channel < 0.2 for channel in fill)
                    and 5 < rect.width < 9
                    and 5 < rect.height < 9
                ):
                    alternatives.append((position(rect), rect))

        if len(headers) < MARKED_BOOKLET_MIN_QUESTIONS or not green:
            return None
        ordered_headers = sorted(headers)
        ordered_headings = sorted(language_headings)

        def language_of(start: tuple, number: int) -> str:
            language = "pt-BR"
            for heading_position, code, first, last in ordered_headings:
                if heading_position > start:
                    break
                language = code if first <= number <= last else "pt-BR"
            return language

        keyed = [(start, number, language_of(start, number)) for start, number in ordered_headers]
        key_counts = Counter((number, language) for _, number, language in keyed)

        ordered_alternatives = sorted(alternatives)
        resolved: list[AnswerEntry] = []
        for index, (start, number, language) in enumerate(keyed):
            if key_counts[(number, language)] != 1:
                continue  # the same number twice in one language: cannot tell them apart
            end = keyed[index + 1][0] if index + 1 < len(keyed) else None
            bullets = [rect for pos, rect in ordered_alternatives if pos > start and (end is None or pos < end)]
            selected = [
                (rect, page_number) for pos, rect, page_number in green if pos > start and (end is None or pos < end)
            ]
            if len(bullets) != 5 or len(selected) != 1:
                continue
            circle, page_number = selected[0]
            distances = [
                abs((rect.x0 + rect.x1 - circle.x0 - circle.x1) / 2)
                + abs((rect.y0 + rect.y1 - circle.y0 - circle.y1) / 2)
                for rect in bullets
            ]
            if min(distances) >= 5 or sorted(distances)[1] < 5:
                continue  # not centred on one bullet, or on two at once
            resolved.append(
                AnswerEntry(
                    number=number,
                    letter="ABCDE"[distances.index(min(distances))],
                    language=language,
                    page=page_number,
                )
            )

        if len(resolved) < MARKED_BOOKLET_MIN_RESOLVED * len(keyed):
            logger.warning(
                "marked booklet not trusted: %s of %s questions carry one unambiguous mark",
                len(resolved),
                len(keyed),
            )
            return None
        document = AnswerKeyDocument(entries=sorted(resolved, key=lambda e: (e.number, e.language)))
        document.dual_language_numbers = {e.number for e in resolved if e.language in ("en", "es")}
        return document

    def _parse_page(
        self,
        *,
        text: str,
        page_number: int,
        document: AnswerKeyDocument,
        seen: set[tuple[int, str]],
    ) -> None:
        """Parse one page as a token stream.

        Extractors disagree on layout: ``pdftotext -raw`` yields ``"46 C"`` on a
        single line while PyMuPDF yields ``"46"`` and ``"C"`` on separate lines.
        Flattening to tokens and attaching every letter that follows a number
        until the next number handles both, and derives the single/dual column
        distinction from the data instead of assuming it.
        """
        tokens = [t for t in (tok.strip() for tok in text.split()) if t]

        dual_languages: tuple[str, str] | None = None
        pending_languages: list[str] = []
        current_number: int | None = None
        letters: list[str] = []

        def commit() -> None:
            nonlocal current_number, letters
            if current_number is None:
                return
            if len(letters) >= 2:
                languages = dual_languages or ("en", "es")
                document.dual_language_numbers.add(current_number)
            elif len(letters) == 1:
                languages = ("pt-BR",)
            else:
                languages = ()

            for language, letter in zip(languages, letters, strict=False):
                key = (current_number, language)
                if key not in seen:
                    seen.add(key)
                    document.entries.append(
                        AnswerEntry(
                            number=current_number,
                            letter=letter,
                            language=language,
                            page=page_number,
                        )
                    )
            current_number = None
            letters = []

        for token in tokens:
            normalized = _strip_accents(token).lower()

            if normalized in LANGUAGE_HEADER_TOKENS:
                commit()
                pending_languages.append(LANGUAGE_HEADER_TOKENS[normalized])
                if len(pending_languages) >= 2:
                    dual_languages = (pending_languages[-2], pending_languages[-1])
                continue

            if normalized.startswith("anulad"):
                if current_number is not None:
                    key = (current_number, "pt-BR")
                    if key not in seen:
                        seen.add(key)
                        document.entries.append(
                            AnswerEntry(
                                number=current_number,
                                letter=None,
                                language="pt-BR",
                                page=page_number,
                                cancelled=True,
                            )
                        )
                    current_number = None
                    letters = []
                continue

            if token.isdigit():
                commit()
                number = int(token)
                current_number = number if 1 <= number <= 250 else None
                continue

            if len(token) == 1 and token.upper() in "ABCDE" and current_number is not None:
                letters.append(token.upper())
                continue

            # Any other token (section titles, "Azul", "CADERNO 1", ...) ends
            # the current row and resets the dual-language context.
            commit()
            pending_languages = []

        commit()


def answer_key_report(document: AnswerKeyDocument) -> dict:
    return {
        "entries": len(document.entries),
        "distinct_numbers": len(document.numbers),
        "dual_language_numbers": sorted(document.dual_language_numbers),
        "cancelled": sorted(e.number for e in document.entries if e.cancelled),
        "languages": sorted({e.language for e in document.entries}),
    }
