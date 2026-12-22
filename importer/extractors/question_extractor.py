"""Question extraction from a parsed ENEM booklet.

The extractor works on a line stream built from layout-ordered blocks rather
than on the blocks themselves, because a single alternative frequently wraps
across two blocks:

    block n   : "A\\tapresentar o conceito...\\nB\\tmostrar a contrariedade das ..."
    block n+1 : "essa atitude.\\nC\\tcriticar o impacto dessa cultura sobre a vida"

Treating a block as an alternative therefore truncates B and mangles C. Lines
are stable: an alternative always begins with ``<LETTER><TAB>`` and continues
until the next letter or the next question marker.

Language handling is a correctness requirement, not a nicety. Day 1 opens with
the foreign-language block printed twice - once under
``Questoes de 01 a 05 (opcao ingles)`` and once under ``(opcao espanhol)`` -
so questions 1..5 exist as two distinct sets sharing the same numbers, and the
official answer key differs between them. Collapsing them loses half the
content and mislabels the answers.
"""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from dataclasses import dataclass, field

from importer import text_quality
from importer.parsers.pdf_document import ExtractedImage, PageInfo, ParsedPdf, TextBlock

logger = logging.getLogger(__name__)

# The 2026 booklets set the marker with wide letter spacing, and the text layer
# then reads "Q U ES T Ã O 05". A single optional space between letters accepts
# that form while still requiring the whole word in order.
QUESTION_RE = re.compile(r"^Q\s?U\s?E\s?S\s?T\s?[AÃ]\s?O\s+(\d{1,3})\b", re.IGNORECASE)

# Older booklets (2009-era) print the word alone and the number on the next
# line: "Questão" / "8".
QUESTION_WORD_RE = re.compile(r"^Q\s?U\s?E\s?S\s?T\s?[AÃ]\s?O\s*$", re.IGNORECASE)
NUMBER_ONLY_RE = re.compile(r"^(\d{1,3})\s*$")

# Modern booklets separate the letter with a tab, which is unambiguous.
ALTERNATIVE_RE = re.compile(r"^([A-E])\t\s*(.*)$")

# 1998-2005 parenthesise the letter: "(A)   0,32 minuto.". Unambiguous in its
# own right - prose does not open a line with a bracketed single capital - and
# it is the only marker those editions give, since they print no "QUESTÃO N".
PAREN_ALTERNATIVE_RE = re.compile(r"^\(([A-E])\)\s*(.*)$")

# Older booklets use a plain space ("A a poluição da água..."). That pattern
# also matches ordinary prose, so it is only accepted when the letter is the
# next one expected in the A..E sequence.
ALTERNATIVE_LOOSE_RE = re.compile(r"^([A-E])\s+(\S.*)$")

# Maths and science questions frequently answer with figures: the letter is
# printed alone beside a diagram instead of introducing a line of text. Such a
# label is only honoured when it continues the A..E sequence, so a stray
# capital in prose cannot be mistaken for an alternative.
BARE_LETTER_RE = re.compile(r"^([A-E])[.)]?$")

# 2010 draws each alternative letter inside a graphic bullet, so the text layer
# keeps only the tab that followed it: "\t dos impactos sociais...". The letter
# is then implied by the order, exactly as the ringed answer key of the same
# year is read (see ``AnswerKeyParser._parse_marked_booklet``).
TAB_ALTERNATIVE_RE = re.compile(r"^\t\s*(\S.*)$")
# Far fewer tab-led lines than a real booklet of 90 x 5 alternatives holds, but
# far more than stray indentation could produce.
LETTERLESS_MIN_LINES = 100
# "Questões de 01 a 05 (opção inglês)". The 2022 booklets print a colon after
# "opção" - "(opção: inglês)" - and a pattern that required whitespace there
# left every 2022 foreign-language question tagged as Portuguese, so the answer
# key was matched by number alone and the English and Spanish versions of the
# same number could swap keys.
LANGUAGE_SECTION_RE = re.compile(
    r"quest[oõ]es\s+de\s+(\d+)\s+a\s+(\d+)\s*(?:\(\s*op[cç][aã]o\s*:?\s*(\w+)\s*\))?",
    re.IGNORECASE,
)
# The ENEM Digital booklets are printed one per language and never repeat the
# "(opção ...)" heading: the language is stated once, on the cover -
# "ATENÇÃO: as questões de 01 a 05 são relativas à língua estrangeira (inglês)."
# The printed booklets carry a similar sentence without the parenthesised
# language ("... à língua estrangeira. Você deverá responder ..."), which this
# pattern deliberately does not match.
FOREIGN_LANGUAGE_NOTICE_RE = re.compile(
    r"quest[oõ]es\s+de\s+(\d+)\s+a\s+(\d+)\s+s[aã]o\s+relativas\s+[aà]\s+l[ií]ngua\s+"
    r"estrangeira\s*\(\s*(\w+)\s*\)",
    re.IGNORECASE,
)
# The same heading after letter spacing broke it into fragments -
# "Q uestõ es de 01 a 05 ( opç ã o espanh ol)" in 2026 - matched on the line
# with all whitespace removed. Only consulted for short lines that the normal
# pattern did not match, so ordinary prose is never re-read this way.
LANGUAGE_SECTION_COMPACT_RE = re.compile(r"quest[oõ]esde(\d+)a(\d+)(?:\(op[cç][aã]o:?(\w+)\))?", re.IGNORECASE)
COMPACT_HEADING_MAX_CHARS = 50


def _despaced(value: str) -> str:
    return re.sub(r"\s+", "", value)


def _is_area_heading(stripped: str) -> bool:
    """True for an area heading, printed normally or with wide letter spacing."""
    if AREA_HEADING_RE.match(stripped):
        return True
    return len(stripped) < 90 and bool(AREA_HEADING_COMPACT_RE.match(_despaced(stripped).upper()))


SOURCE_LINE_RE = re.compile(r"^(dispon[ií]vel em|acesso em|fonte:|adaptado)", re.IGNORECASE)

# A bibliographic credit, e.g. "MOREIRA, J. B. Refugiados no Brasil. REMHU...".
# Case-sensitive on purpose: the surname is printed in capitals.
CITATION_RE = re.compile(r"^[A-ZÀ-Ý][A-ZÀ-Ý'’\-]+(?:\s+[A-ZÀ-Ý][A-ZÀ-Ý'’\-]+)*,\s*[A-ZÀ-Ý]\.")

# The area heading that opens each block, e.g.
# "LINGUAGENS, CÓDIGOS E SUAS TECNOLOGIAS".
AREA_HEADING_RE = re.compile(r"^(?:LINGUAGENS|CI[ÊE]NCIAS\s+(?:HUMANAS|DA\s+NATUREZA)|MATEM[ÁA]TICA)\b[^a-z]*$")
# The heading as it reads once letter spacing has split it apart
# ("CI Ê N CI AS DA N AT U R EZ A E S U AS T ECN O LO G I AS", 2026), compared
# with all whitespace removed. It must be one of the four area names exactly.
AREA_HEADING_COMPACT_RE = re.compile(
    r"^(?:LINGUAGENS,?C[ÓO]DIGOS|CI[ÊE]NCIAS(?:HUMANAS|DANATUREZA)|MATEM[ÁA]TICA)"
    r"ESUASTECNOLOGIAS$"
)

# The booklet names each area in the all-caps heading opening its block. That
# heading is authoritative: the composition of each day changed between
# editions - 2011 opens day 1 with Ciencias Humanas, 2024 with Linguagens - so
# deriving the area from the question number alone mislabels whole editions.
# Ciencias da Natureza is tested before Ciencias Humanas because both start
# with the same two words.
AREA_SLUG_PATTERNS = (
    ("ciencias-natureza", re.compile(r"CI[ÊE]NCIAS\s*DA\s*NATUREZA", re.IGNORECASE)),
    ("ciencias-humanas", re.compile(r"CI[ÊE]NCIAS\s*HUMANAS", re.IGNORECASE)),
    ("linguagens", re.compile(r"LINGUAGENS", re.IGNORECASE)),
    ("matematica", re.compile(r"MATEM[ÁA]TICA", re.IGNORECASE)),
)


def area_slug_from_heading(text: str) -> str | None:
    """Return the area slug named by a booklet heading, if it names one."""
    for slug, pattern in AREA_SLUG_PATTERNS:
        if pattern.search(text):
            return slug
    return None


# The imprint tail of a credit, e.g. "Rio de Janeiro: Unirio, 2019.". It is
# printed on its own line and, depending on the booklet, is not preceded by the
# author line inside the alternatives block, so it needs its own pattern.
PUBLICATION_RE = re.compile(r"^[A-ZÀ-Ý][^:]{2,40}:\s*[^,]{2,60},\s*(?:19|20)\d{2}\.?$")

# Header introducing a passage shared by the next questions, e.g.
# "Texto para as questões 117 e 118". It is printed after the previous
# question's alternatives, so without this it is appended to that question's
# alternative E - which both corrupts the answer and makes the same question
# hash differently between booklet colours, since the numbers it names differ.
SHARED_TEXT_HEADER_RE = re.compile(
    r"^(?:Textos?|Leia|Utilize|Considere|Observe)\b[^.]{0,90}?quest[oõ]es?\s+\d",
    re.IGNORECASE,
)

# The essay section follows the last question; without an explicit terminator
# its text is absorbed into question 90's final alternative.
SECTION_END_RE = re.compile(
    r"(proposta de reda[cç][aã]o|rascunho da reda[cç][aã]o|transcreva a sua reda[cç][aã]o"
    r"|instru[cç][oõ]es para a reda[cç][aã]o)",
    re.IGNORECASE,
)

# The label of an area left blank for scratch work, printed under the last
# alternative of a column in 2006-2010.
SCRATCH_LABEL_RE = re.compile(r"^(?:rascunho\s*)+$", re.IGNORECASE)

LANGUAGE_CODES = {
    "ingles": "en",
    "espanhol": "es",
}

LETTERS = ("A", "B", "C", "D", "E")


def _strip_accents(value: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFD", value) if unicodedata.category(ch) != "Mn")


def normalize_text(value: str) -> str:
    """Collapse whitespace without altering the characters themselves."""
    return re.sub(r"[ \t ]+", " ", value.replace("\r", " ")).strip()


def content_hash(year: int, language: str, statement: str, alts: list[str]) -> str:
    """Stable hash over normalized content, used for idempotent re-imports.

    The question **number is deliberately excluded**. The same logical question
    carries a different number in each booklet colour - verified against the
    2024 day-1 booklets, where "Amazones" is number 6 in Azul and number 9 in
    Amarelo with byte-identical alternatives. Hashing the number would make
    every colour a new question and defeat the whole
    ``question`` / ``question_occurrence`` split.

    Alternative order is part of the identity because the colours preserve it
    (A stays A), which is also why a single answer key per question is valid.
    """
    basis = "|".join(
        [
            str(year),
            language,
            _strip_accents(normalize_text(statement)).lower(),
            *[_strip_accents(normalize_text(a)).lower() for a in alts],
        ]
    )
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


# Where the figure of an alternative is, in points: it may start a little to the
# left of the letter, end that far above it or begin that far below it, and the
# letters of one column line up this well.
LABEL_OVERLAP = 8
LABEL_REACH = 20
LABEL_COLUMN_WIDTH = 10

# Stands in the text for a figure anchored to it, and says nothing by itself.
OBJECT_MARK = "\ufffc"

# The second column of questions starts at the middle of the page, or this close
# to it.
GUTTER = 12


@dataclass(slots=True)
class Line:
    page: int
    column: int
    order: int
    x: float
    y: float
    text: str
    recovered: bool = False


@dataclass
class ExtractedAlternative:
    letter: str
    text: str
    # Position of the letter label, used to pair a figure-based alternative
    # with the diagram printed next to it.
    label_page: int | None = None
    label_column: int | None = None
    label_x: float | None = None
    label_y: float | None = None
    image: ExtractedImage | None = None
    # The lines exactly as printed - the label line and its continuations - so
    # an entry demoted back to statement text is restored verbatim ("(A)" in a
    # table header stays "(A)").
    source_lines: list[str] = field(default_factory=list)
    # Lines skipped as trailing furniture (a source credit and whatever wraps
    # after it) while this alternative was the open one. They are dropped only
    # if the alternative turns out to be real; when it is demoted back to
    # statement text, they go back with it - see ``_demoted_lines``.
    trailing: list[str] = field(default_factory=list)
    # The line that holds nothing but this same letter, read as the end of the
    # text: when the other alternatives are figures, it is the real label.
    bare_label: Line | None = None

    @property
    def is_figure(self) -> bool:
        return not self.text.strip() and self.image is not None


def _demoted_lines(entry: ExtractedAlternative, *, keep_bare_label: bool = True) -> list[str]:
    """Statement lines to restore when a misread alternative is put back.

    A statement line that opens with "A " ("A figura mostra...") is read as
    alternative A until the real block appears. Meanwhile a credit line such as
    "Disponível em: ..." looks like furniture printed after the last
    alternative, so it and the lines after it - often the command of the
    question - are skipped. Putting back only the label text would silently
    lose them.

    A bare letter is usually a label inside a figure ("A", "B", "C" marking
    points or strips) and is restored too, except where the caller knows it is
    the empty twin of a doubled label (``keep_bare_label=False``).
    """
    if (entry.text or "").strip() or keep_bare_label:
        restored = list(entry.source_lines) or [f"{entry.letter} {entry.text}".strip()]
    else:
        restored = []
    return restored + entry.trailing


@dataclass
class ExtractedQuestion:
    number: int
    language: str
    statement: str
    alternatives: list[ExtractedAlternative]
    raw_text: str
    page_start: int
    page_end: int
    column: int
    y_start: float
    y_end: float
    x_start: float | None = None
    images: list[ExtractedImage] = field(default_factory=list)
    section: str | None = None
    # Area declared by the booklet heading that precedes the question.
    area_slug: str | None = None
    # Anomalies seen while parsing. Non-empty means the structure was
    # ambiguous, so the question must not be published unreviewed.
    parse_warnings: list[str] = field(default_factory=list)
    # True when part of the text came from glyph-name recovery rather than
    # straight from the PDF text layer.
    text_recovered: bool = False

    @property
    def has_full_alternatives(self) -> bool:
        return [a.letter for a in self.alternatives] == list(LETTERS)

    @property
    def extraction_confidence(self) -> float:
        score = 0.0
        if self.has_full_alternatives:
            score += 0.55
        elif self.alternatives:
            score += 0.2
        if len(self.statement) >= 40:
            score += 0.3
        elif self.statement:
            score += 0.1
        if all(len(a.text) >= 2 for a in self.alternatives) and self.alternatives:
            score += 0.15
        return round(min(score, 1.0), 2)

    def content_hash(self, year: int) -> str:
        return content_hash(year, self.language, self.statement, [a.text for a in self.alternatives])


# The instructions printed on a booklet's cover.
COVER_INSTRUCTIONS_RE = re.compile(
    r"^LEIA\s+ATENTAMENTE\s+(?:AS|ESTAS)\s+(?:SEGUINTES\s+)?INSTRU[CÇ][OÕ]ES", re.IGNORECASE
)
# The heading of the sheet for drafting the essay, the last page of the booklet
# that has one.
ESSAY_DRAFT_RE = re.compile(r"^TRANSCREVA\s+A\s+SUA\s+REDA[CÇ][AÃ]O", re.IGNORECASE)


def _is_marker(text: str) -> bool:
    return bool(QUESTION_RE.match(text) or QUESTION_WORD_RE.match(text))


def _pages_without_questions(lines: list[Line]) -> set[int]:
    """Pages that hold the cover instructions or the essay draft sheet, and no question.

    One 2016 PPL file contains the whole booklet twice. The second cover follows
    question 90 of the first copy and became part of its last alternative. The
    draft sheet did the same with what it prints above its heading, such as the
    year of the edition in 2014-2017.
    """
    texts = [(line.page, line.text.strip()) for line in lines]
    sheets = {page for page, text in texts if COVER_INSTRUCTIONS_RE.match(text) or ESSAY_DRAFT_RE.match(text)}
    return sheets - {page for page, text in texts if _is_marker(text)}


def _language_block_gaps(lines: list[Line]) -> dict[int, tuple[int, int]]:
    """Line index -> range, for the lines between the two foreign-language headings.

    The block is printed once per language under the same numbers, back to back,
    so between "91 a 95 (opção inglês)" and "91 a 95 (opção espanhol)" there is
    nothing but questions 91 to 95.
    """
    headings = []
    for index, line in enumerate(lines):
        text = line.text.strip()
        match = LANGUAGE_SECTION_RE.search(text) if len(text) < 60 else None
        if match and match.group(3) and _strip_accents(match.group(3)).lower() in LANGUAGE_CODES:
            headings.append((index, _strip_accents(match.group(3)).lower(), (int(match.group(1)), int(match.group(2)))))
    gaps: dict[int, tuple[int, int]] = {}
    for (start, first, first_range), (end, second, second_range) in zip(headings, headings[1:], strict=False):
        if first != second and first_range == second_range:
            gaps.update(dict.fromkeys(range(start + 1, end), first_range))
    return gaps


def _split_marker_number(
    lines: list[Line], index: int, number: int, printed_range: tuple[int, int] | None
) -> int | None:
    """The whole number of a marker whose last digits sit in a separate text run.

    The 2010 PPL blue booklet prints "Questão 91" as "Questão 9" plus a detached
    "1" on the same baseline. Read alone, 9 falls outside the block's range, so
    the Spanish block ended there and its other questions became Portuguese. The
    digits are joined only when the range printed in the heading settles it: the
    number as read is outside it and the joined number is inside.
    """
    if printed_range is None or printed_range[0] <= number <= printed_range[1] or index + 1 >= len(lines):
        return None
    marker, rest = lines[index], lines[index + 1]
    digits = rest.text.strip()
    if (
        not re.fullmatch(r"[0-9]{1,2}", digits)
        or (rest.page, rest.column) != (marker.page, marker.column)
        or abs(rest.y - marker.y) > 2
        or rest.x <= marker.x
    ):
        return None
    joined = int(f"{number}{digits}")
    return joined if printed_range[0] <= joined <= printed_range[1] else None


def build_line_stream(blocks: list[TextBlock]) -> list[Line]:
    """Explode layout-ordered blocks into a line stream, preserving position."""
    lines: list[Line] = []
    order = 0
    for block in blocks:
        raw_lines = [ln for ln in block.text.split("\n")]
        height = max(block.y1 - block.y0, 1.0)
        step = height / max(len(raw_lines), 1)
        for index, raw in enumerate(raw_lines):
            raw = raw.replace(OBJECT_MARK, "")
            if not raw.strip():
                continue
            lines.append(
                Line(
                    page=block.page,
                    column=block.column,
                    order=order,
                    x=block.x0,
                    y=block.y0 + index * step,
                    text=raw,
                    recovered=block.recovered,
                )
            )
            order += 1
    return lines


class QuestionExtractor:
    """Turns a parsed booklet into structured questions."""

    def __init__(self, *, attach_images: bool = True) -> None:
        self.attach_images = attach_images

    def extract(self, parsed: ParsedPdf) -> list[ExtractedQuestion]:
        lines = build_line_stream(parsed.blocks)
        questions: list[ExtractedQuestion] = []

        current: dict | None = None
        statement_lines: list[str] = []
        alternatives: list[ExtractedAlternative] = []
        raw_lines: list[str] = []
        language = "pt-BR"
        section: str | None = None
        # Range the current language applies to. The heading states it
        # explicitly ("Questões de 91 a 95 (opção espanhol)"), and older
        # booklets have no following heading to reset it, so questions after
        # the range would otherwise stay tagged as a foreign language - which
        # also stops their answer key from ever matching.
        language_range: tuple[int, int] | None = None
        # The last foreign-language block seen, and the range of the plain
        # heading ("Questões de 96 a 135") that followed it. Two-column reading
        # order can put the block's last question after that heading - 2013
        # prints Q94, the "96 a 135" heading and Q96 down the left column and
        # Q95 at the top of the right one - and such a question still belongs
        # to the block: its number lies in the block's range, not the heading's.
        last_foreign: tuple[str, tuple[int, int]] | None = None
        plain_range: tuple[int, int] | None = None
        # Positions where a non-question section (the essay block) begins. On a
        # day-1 booklet this sits *between* the two areas rather than at the
        # end, so it is a gap to exclude, not a final boundary.
        section_breaks: list[tuple[int, int, float, float]] = []
        skipping_trailing = False
        # Indices already consumed as part of a two-line question marker. The
        # number sits on its own line and must not also land in the statement.
        consumed: set[int] = set()
        current_area: str | None = None

        # 1998-2005 print no "QUESTÃO N" at all: the number sits alone on a line
        # before the stem. A lone number is far too common to trust on its own -
        # page numbers, list items and years all look the same - so it is only
        # read as a marker when the booklet gives no other marker anywhere, and
        # only when it continues the 1, 2, 3... sequence. A page number breaks
        # the sequence and is ignored; the real markers do not.
        legacy_numbering = not any(
            QUESTION_RE.match(line.text.strip()) or QUESTION_WORD_RE.match(line.text.strip()) for line in lines
        )
        # Letters inferred from order are only trusted in a booklet that prints
        # no lettered alternative anywhere; and a question whose tab-led lines do
        # not number exactly five is held for review instead of guessed.
        letterless_alternatives = not any(
            ALTERNATIVE_RE.match(line.text) or PAREN_ALTERNATIVE_RE.match(line.text.strip()) for line in lines
        ) and (sum(1 for line in lines if TAB_ALTERNATIVE_RE.match(line.text)) >= LETTERLESS_MIN_LINES)
        expected_number = 1

        def flush(end_line: Line | None) -> None:
            nonlocal current, statement_lines, alternatives, raw_lines
            if current is None:
                return
            # A letter must appear once. Repeats mean something else was read as
            # an alternative - typically a table whose rows begin with A..E.
            # Keep the first of each so the row set stays valid, and record the
            # anomaly so validation refuses to publish it unreviewed.
            warnings: list[str] = []
            if current.get("letterless_overflow"):
                # More tab-led lines than alternatives: one of them was not an
                # alternative, so every letter inferred from the order is suspect.
                warnings.append("more than five letterless alternatives; letters cannot be inferred")
            if len(alternatives) > len(LETTERS) or len({a.letter for a in alternatives}) != len(alternatives):
                # Portuguese statements routinely begin a line with "A ", so the
                # space-separated form picks up false positives such as
                # "A partir da relação apresentada...". The real block is the
                # run of A..E nearest the end of the question, so prefer the
                # last complete ascending sequence and drop what precedes it.
                recovered: list[ExtractedAlternative] | None = None
                for start in range(len(alternatives)):
                    tail = alternatives[start:]
                    if [a.letter for a in tail] == list(LETTERS):
                        recovered = tail
                if recovered is not None:
                    # The discarded entries were statement text misread as
                    # alternatives; put it back so nothing is lost.
                    discarded = alternatives[: len(alternatives) - len(recovered)]
                    for entry in discarded:
                        statement_lines.extend(_demoted_lines(entry))
                    alternatives = recovered
                else:
                    # Keep one entry per letter, preferring the one that
                    # actually carries text. The 2022 and 2023 booklets draw
                    # every label twice - a bare "A" immediately followed by
                    # "A <texto>" - so taking the first occurrence kept the
                    # empty one, and the figure pairing below then filled all
                    # five with images. That turned 679 ordinary text questions
                    # into questions whose alternatives were all diagrams.
                    # One entry per letter, applying the same rule the recovery
                    # above uses: the real alternative block sits nearest the
                    # end of the question, so the last text-bearing entry for a
                    # letter wins. That resolves both quirks seen in the corpus
                    # at once - the 2022/2023 booklets draw every label twice
                    # ("A" alone, then "A <texto>"), and prose inside a comic
                    # strip opens lines with "A " ("A HIGH WALL WITH NO").
                    #
                    # Unless no other letter has a text: then the alternatives
                    # are figures, and the one with a text is the command of the
                    # question, "A projeção ortogonal ... é", read as a label.
                    chosen: dict[str, ExtractedAlternative] = {}
                    with_text = {a.letter for a in alternatives if a.text.strip()}
                    figures = len(with_text) == 1 and len({a.letter for a in alternatives}) == len(LETTERS)
                    for candidate in alternatives:
                        existing = chosen.get(candidate.letter)
                        if existing is None or bool(candidate.text.strip()) != figures:
                            chosen[candidate.letter] = candidate
                    deduped = [chosen[letter] for letter in sorted(chosen)]

                    # Nothing extracted is thrown away: whatever lost the choice
                    # was statement text misread as a label, so it goes back.
                    kept = {id(entry) for entry in deduped}
                    for entry in alternatives:
                        if id(entry) not in kept:
                            statement_lines.extend(_demoted_lines(entry, keep_bare_label=False))

                    # Only an unresolved set is worth blocking a human on.
                    if [a.letter for a in deduped] != list(LETTERS):
                        warnings.append(
                            f"ambiguous alternative letters ({len(alternatives)} found, {len(deduped)} distinct)"
                        )
                    alternatives = deduped

            with_text = [a for a in alternatives if a.text.strip()]
            if len(alternatives) == len(LETTERS) and len(with_text) == 1:
                # 2020 and 2021 digital: "A quantidade ... é representada pela
                # expressão", then a line with the A of the first figure.
                (command,) = with_text
                label = command.bare_label
                if label is not None and command.source_lines[-1] == command.letter:
                    statement_lines.extend(command.source_lines[:-1])
                    command.text, command.source_lines = "", [command.letter]
                    command.label_page, command.label_column = label.page, label.column
                    command.label_x, command.label_y = label.x, label.y

            statement = normalize_text(" ".join(statement_lines))

            # Booklets whose fonts carry no usable character map yield glyph ids
            # instead of letters. The passage cannot be repaired from the file,
            # so it is flagged here and blocked by the validator rather than
            # stored as if it were readable text.
            undecodable: list[str] = []
            if text_quality.is_undecodable(statement):
                undecodable.append(f"statement: {text_quality.describe(statement)}")
            undecodable += [
                f"alternative {a.letter}: {text_quality.describe(a.text)}"
                for a in alternatives
                if text_quality.is_undecodable(a.text)
            ]
            if undecodable:
                warnings.append("undecodable text layer — " + "; ".join(undecodable))

            question = ExtractedQuestion(
                number=current["number"],
                language=current["language"],
                statement=statement,
                # Ordered by letter, not by position: figure-based alternatives
                # are printed as a two-column grid inside one text column, so
                # reading order yields D, A, B, E, C. The printed letter is the
                # authoritative order.
                alternatives=[
                    ExtractedAlternative(
                        letter=a.letter,
                        text=normalize_text(a.text),
                        label_page=a.label_page,
                        label_column=a.label_column,
                        label_x=a.label_x,
                        label_y=a.label_y,
                    )
                    for a in sorted(alternatives, key=lambda a: a.letter)
                ],
                raw_text="\n".join(raw_lines),
                page_start=current["page"],
                page_end=end_line.page if end_line else current["page"],
                column=current["column"],
                x_start=current["x"],
                y_start=current["y"],
                y_end=end_line.y if end_line else current["y"],
                section=current["section"],
                area_slug=current["area_slug"],
                parse_warnings=warnings,
                text_recovered=current.get("recovered", False),
            )
            questions.append(question)
            current = None
            statement_lines = []
            alternatives = []
            raw_lines = []

        pages_without_questions = _pages_without_questions(lines)
        language_block_gaps = _language_block_gaps(lines)

        for index, line in enumerate(lines):
            text = line.text
            stripped = text.strip()

            if line.page in pages_without_questions and (current is not None or questions):
                if current is not None:
                    flush(line)
                    # From the top of the page: a logo above the first line is
                    # not a figure of the question before it either.
                    section_breaks.append((line.page, 0, 0.0, 0.0))
                continue

            if SCRATCH_LABEL_RE.match(stripped):
                continue

            notice = FOREIGN_LANGUAGE_NOTICE_RE.search(stripped)
            if notice:
                key = _strip_accents(notice.group(3)).lower()
                if key in LANGUAGE_CODES:
                    language = LANGUAGE_CODES[key]
                    language_range = (int(notice.group(1)), int(notice.group(2)))
                    last_foreign, plain_range = (language, language_range), None
                    section = f"{notice.group(1)}-{notice.group(2)}:{key}"
                continue

            section_match = LANGUAGE_SECTION_RE.search(stripped)
            if section_match is None or len(stripped) >= 60:
                compact = _despaced(stripped)
                compact_match = (
                    LANGUAGE_SECTION_COMPACT_RE.match(compact) if len(compact) < COMPACT_HEADING_MAX_CHARS else None
                )
                if compact_match:
                    section_match = compact_match
                    stripped = compact
            if section_match and len(stripped) < 60:
                option = section_match.group(3)
                start_number = int(section_match.group(1))
                end_number = int(section_match.group(2))
                if option:
                    key = _strip_accents(option).lower()
                    language = LANGUAGE_CODES.get(key, "pt-BR")
                    language_range = (start_number, end_number)
                    if language != "pt-BR":
                        last_foreign, plain_range = (language, language_range), None
                    section = f"{section_match.group(1)}-{section_match.group(2)}:{key}"
                else:
                    language = "pt-BR"
                    language_range = None
                    plain_range = (start_number, end_number)
                    section = f"{section_match.group(1)}-{section_match.group(2)}"
                continue

            if SECTION_END_RE.search(stripped):
                flush(line)
                # Only after the first question: the cover page lists
                # "a Proposta de Redação" in its instructions, which would
                # otherwise open a break before any question exists.
                if questions:
                    section_breaks.append((line.page, line.column, line.x, line.y))
                continue

            if index in consumed:
                continue

            # An area heading opens the block of questions belonging to it and
            # stays in force until the next heading.
            if AREA_HEADING_RE.match(stripped):
                heading_area = area_slug_from_heading(stripped)
                if heading_area:
                    current_area = heading_area
            elif len(stripped) < 90:
                compact = _despaced(stripped).upper()
                if AREA_HEADING_COMPACT_RE.match(compact):
                    heading_area = area_slug_from_heading(compact)
                    if heading_area:
                        current_area = heading_area
                elif index + 1 < len(lines):
                    # A letter-spaced heading can also wrap: "CI Ê N CI AS H U M" /
                    # "AN AS E S U AS T ECN O LO G I AS". Joined, it must spell
                    # an area name exactly.
                    joined = compact + _despaced(lines[index + 1].text).upper()
                    heading_area = area_slug_from_heading(joined) if AREA_HEADING_COMPACT_RE.match(joined) else None
                    if heading_area:
                        current_area = heading_area
                        consumed.add(index + 1)
                        if alternatives:
                            skipping_trailing = True
                        continue

            question_match = QUESTION_RE.match(stripped)
            # Only the inline marker can carry an area: in the two-line form the
            # match below belongs to a different line, so its offsets do not
            # index into ``stripped``.
            marker_area = area_slug_from_heading(stripped[question_match.end() :]) if question_match else None

            if question_match is None and legacy_numbering:
                lone = NUMBER_ONLY_RE.match(stripped)
                # Strictly consecutive from 1. Both relaxations that were tried
                # made the corpus worse, because the running page number is also
                # a lone small number and captures the sequence as soon as any
                # slack exists: tolerating a gap of two cost questions in six of
                # the eight editions, and letting the first marker be seeded
                # freely cost them in five. Editions whose first marker is not
                # printed alone (2004) are therefore left unextracted rather
                # than extracted with the wrong numbers.
                if lone and int(lone.group(1)) == expected_number:
                    question_match = lone
                    expected_number += 1

            if question_match is None and QUESTION_WORD_RE.match(stripped):
                # "Questão" alone: the number is on the following line.
                for offset in (1, 2):
                    if index + offset >= len(lines):
                        break
                    number_match = NUMBER_ONLY_RE.match(lines[index + offset].text.strip())
                    if number_match:
                        question_match = number_match
                        consumed.add(index + offset)
                        break
            block_range = language_block_gaps.get(index)
            if (
                question_match
                and block_range is not None
                and not block_range[0] <= int(question_match.group(1)) <= block_range[1]
                and _split_marker_number(lines, index, int(question_match.group(1)), block_range) is None
                and current is not None
                and len(alternatives) < 5
            ):
                # The 2022 yellow booklet hides a leftover "QUESTÃO 06" under the
                # comic strip of English question 05. Taken at face value it cut
                # the question in two and gave the second half the key of the
                # real question 6. "Fewer than five" rather than "none": the
                # strip's "A TERRIBLE BLOODLUST!" reads as an alternative A.
                continue
            if question_match:
                flush(line)
                skipping_trailing = False
                number = int(question_match.group(1))
                whole_number = _split_marker_number(lines, index, number, language_range or plain_range)
                if whole_number is not None:
                    number = whole_number
                    consumed.add(index + 1)
                if language_range and not (language_range[0] <= number <= language_range[1]):
                    language = "pt-BR"
                    language_range = None
                question_language = language
                if (
                    language == "pt-BR"
                    and last_foreign is not None
                    and last_foreign[1][0] <= number <= last_foreign[1][1]
                    and plain_range is not None
                    and not plain_range[0] <= number <= plain_range[1]
                ):
                    # Read out of order after the heading that closed its block.
                    question_language = last_foreign[0]
                # The ENEM Digital booklets name the area on the marker line
                # itself - "Questão 01 - Linguagens, Códigos e suas Tecnologias"
                # - and never print the all-caps section heading the printed
                # booklets use. Reading it here keeps those editions classified.
                current = {
                    "number": number,
                    "language": question_language,
                    "page": line.page,
                    "column": line.column,
                    "x": line.x,
                    "y": line.y,
                    "section": section,
                    "area_slug": marker_area or current_area,
                }
                continue

            if current is None:
                continue

            raw_lines.append(text)
            if line.recovered:
                current["recovered"] = True

            alt_match = ALTERNATIVE_RE.match(text) or PAREN_ALTERNATIVE_RE.match(stripped)
            if alt_match:
                skipping_trailing = False
                alternatives.append(
                    ExtractedAlternative(
                        letter=alt_match.group(1),
                        text=alt_match.group(2),
                        label_page=line.page,
                        label_column=line.column,
                        label_x=line.x,
                        label_y=line.y,
                        source_lines=[stripped],
                    )
                )
                continue

            tab_alternative = TAB_ALTERNATIVE_RE.match(text) if letterless_alternatives else None
            if tab_alternative:
                skipping_trailing = False
                if len(alternatives) >= len(LETTERS):
                    current["letterless_overflow"] = True
                    alternatives[-1].text += " " + tab_alternative.group(1)
                    alternatives[-1].source_lines.append(stripped)
                    continue
                alternatives.append(
                    ExtractedAlternative(
                        letter=LETTERS[len(alternatives)],
                        text=tab_alternative.group(1),
                        label_page=line.page,
                        label_column=line.column,
                        label_x=line.x,
                        label_y=line.y,
                        source_lines=[stripped],
                    )
                )
                continue

            # A booklet that prints no letters has none to match: there, "A
            # maioria das pessoas..." is always prose, and reading it as
            # alternative A would shift every letter inferred after it.
            loose = None if letterless_alternatives else ALTERNATIVE_LOOSE_RE.match(stripped)
            collected = [a.letter for a in alternatives]
            in_sequence = (
                loose is not None and len(alternatives) < len(LETTERS) and loose.group(1) == LETTERS[len(alternatives)]
            )
            # A genuine alternative A is never followed by a second A before B
            # appears, so a repeated A means the first one was statement text
            # ("A partir da relação...") and the real block starts here.
            restarts = loose is not None and loose.group(1) == "A" and bool(collected) and "B" not in collected
            if restarts:
                for entry in alternatives:
                    statement_lines.extend(_demoted_lines(entry))
                alternatives = []
            if in_sequence or restarts:
                skipping_trailing = False
                alternatives.append(
                    ExtractedAlternative(
                        letter=loose.group(1),
                        text=loose.group(2),
                        label_page=line.page,
                        label_column=line.column,
                        label_x=line.x,
                        label_y=line.y,
                        source_lines=[stripped],
                    )
                )
                continue

            # A letter printed on its own line introduces a figure-based
            # alternative. Accepted only when it is the next letter in the
            # sequence, which rules out stray capitals in the statement.
            bare = None if letterless_alternatives else BARE_LETTER_RE.match(stripped)
            expects_next = len(alternatives) < len(LETTERS) and (
                bare is not None and bare.group(1) == LETTERS[len(alternatives)]
            )
            if expects_next:
                skipping_trailing = False
                alternatives.append(
                    ExtractedAlternative(
                        letter=bare.group(1),
                        text="",
                        label_page=line.page,
                        label_column=line.column,
                        label_x=line.x,
                        label_y=line.y,
                        source_lines=[stripped],
                    )
                )
                continue

            if alternatives:
                # Continuation of the alternative currently open - unless the
                # line is trailing furniture that merely follows it in reading
                # order. A source credit or an area heading printed after the
                # last alternative would otherwise be glued onto E, which makes
                # the same question hash differently in each booklet colour and
                # breaks occurrence matching.
                if (
                    CITATION_RE.match(stripped)
                    or _is_area_heading(stripped)
                    or SOURCE_LINE_RE.match(stripped)
                    or PUBLICATION_RE.match(stripped)
                    or SHARED_TEXT_HEADER_RE.match(stripped)
                ):
                    # Credits wrap too ("... jul.-dez. 2014." /
                    # "Rio de Janeiro: Unirio, 2019."), so once trailing content
                    # starts, everything up to the next question or alternative
                    # belongs to it as well.
                    skipping_trailing = True
                    alternatives[-1].trailing.append(stripped)
                    if SHARED_TEXT_HEADER_RE.match(stripped):
                        # A figure below this heading belongs to the text that
                        # the next questions share.
                        section_breaks.append((line.page, line.column, line.x, line.y))
                    continue
                if skipping_trailing:
                    alternatives[-1].trailing.append(stripped)
                    continue
                if stripped == alternatives[-1].letter:
                    alternatives[-1].bare_label = line
                alternatives[-1].text += " " + stripped
                alternatives[-1].source_lines.append(stripped)
            else:
                statement_lines.append(stripped)

        flush(None)

        if self.attach_images:
            # What follows the last page with text is the back cover, and the
            # logo printed on it is not a figure of the last question.
            section_breaks.append((max((line.page for line in lines), default=0) + 1, 0, 0.0, 0.0))
            layout = {page.number: page for page in parsed.pages}
            self._attach_images(questions, parsed.images, section_breaks=section_breaks, layout=layout)
        return questions

    def _attach_images(
        self,
        questions: list[ExtractedQuestion],
        images: list[ExtractedImage],
        *,
        section_breaks: list[tuple[int, int, float, float]] | None = None,
        layout: dict[int, PageInfo] | None = None,
    ) -> None:
        """Assign each image to the question whose span contains it.

        A question spans from its marker to the start of the next question in
        reading order, so an image is matched when it sits inside that span on
        the same page and column.

        ``section_breaks`` marks where a non-question block (the essay prompt)
        interrupts that flow. An image separated from its candidate question by
        such a break belongs to the interrupting section, not to the question -
        without this, the essay figures are attributed to the question that
        happens to precede them.

        The columns are those of the page, given in ``layout``: a page printed
        in a single column has no second one, whatever its figures' places.
        """
        if not images or not questions:
            return
        layout = layout or {}

        def place(page: int, column: int, x: float | None, y: float) -> tuple[int, int, float]:
            """Where something is in reading order."""
            info = layout.get(page)
            if info is None or x is None:
                return (page, column, y)
            return (page, int(not info.single_column and x >= info.width / 2 - GUTTER), y)

        breaks = sorted(place(*brk) for brk in section_breaks or [])

        def span_key(q: ExtractedQuestion) -> tuple[int, int, float]:
            return place(q.page_start, q.column, q.x_start, q.y_start)

        ordered = sorted(questions, key=span_key)
        for image in images:
            position = place(image.page, image.column, image.x0, image.y0)
            image.column = position[1]
            target: ExtractedQuestion | None = None
            for question in ordered:
                if position < span_key(question):
                    break
                target = question
            if target is None:
                continue

            if any(span_key(target) < brk <= position for brk in breaks):
                continue
            target.images.append(image)

        # The logo of the exam opens every area in 2009. No two questions of a
        # booklet are about the same picture.
        owners: dict[tuple, set[int]] = {}
        for question in questions:
            for image in question.images:
                owners.setdefault(image.identity, set()).add(question.number)
        for question in questions:
            question.images = [image for image in question.images if len(owners[image.identity]) == 1]

        for question in questions:
            question.images = _in_reading_order(question.images)
        self._pair_figure_alternatives(questions)

    @staticmethod
    def _pair_figure_alternatives(questions: list[ExtractedQuestion]) -> None:
        """Match each empty (figure) alternative to the diagram beside its label.

        The booklet prints the letter immediately to the left of its figure, so
        a figure belongs to the letter printed right before it. An alternative
        that no figure belongs to keeps a null image rather than borrowing its
        neighbour's.
        """
        for question in questions:
            for image in question.images:
                owner = _letter_beside(image, question.alternatives)
                if owner is None or owner.text.strip():
                    continue
                if owner.image is None or image.x0 < owner.image.x0:
                    owner.image = image


def _letter_beside(image: ExtractedImage, alternatives: list[ExtractedAlternative]) -> ExtractedAlternative | None:
    """The alternative whose letter is printed right before a figure.

    Letters with a text of their own count too: a figure beside one of them is
    not the figure of the next letter down.
    """
    beside: list[tuple[ExtractedAlternative, float]] = []
    for alternative in alternatives:
        if alternative.label_page != image.page or alternative.label_x is None or alternative.label_y is None:
            continue
        distance = max(image.y0 - alternative.label_y, alternative.label_y - image.y1, 0)
        if alternative.label_x <= image.x0 + LABEL_OVERLAP and distance <= LABEL_REACH:
            beside.append((alternative, distance))
    if not beside:
        return None
    # Alternatives can be printed in two or more columns: the nearest one counts.
    nearest = max(alternative.label_x for alternative, _ in beside)
    beside = [(a, distance) for a, distance in beside if nearest - a.label_x <= LABEL_COLUMN_WIDTH]
    inside = [a for a, distance in beside if distance == 0]
    if len(inside) > 1:
        return None  # one picture that shows several alternatives belongs to none
    return inside[0] if inside else min(beside, key=lambda pair: pair[1])[0]


def _in_reading_order(images: list[ExtractedImage]) -> list[ExtractedImage]:
    """Down each column, and from left to right among figures printed side by side."""
    rows: list[list[ExtractedImage]] = []
    for image in sorted(images, key=lambda i: (i.page, i.column, i.y0)):
        first = rows[-1][0] if rows else None
        same_column = first is not None and (first.page, first.column) == (image.page, image.column)
        if same_column and image.y0 < (first.y0 + first.y1) / 2:
            rows[-1].append(image)
        else:
            rows.append([image])
    return [image for row in rows for image in sorted(row, key=lambda i: i.x0)]
