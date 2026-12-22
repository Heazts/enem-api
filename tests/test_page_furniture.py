"""Page furniture that used to end up in the text of a question.

The running header and footer, the back cover and the label of the scratch area
are read right after whatever the previous column or page ended with, which is
nearly always alternative E. The comment on each test names an official booklet
with that layout.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest

from importer.extractors.question_extractor import QuestionExtractor
from importer.parsers.pdf_document import ParsedPdf, PdfDocumentParser, TextBlock, _is_furniture

LEFT, RIGHT = 37, 297
YEAR_SPOT = (296, 40)

Item = tuple[float, float, str]


def _question(number: int, x: float, *, extra: tuple[Item, ...] = ()) -> list[Item]:
    """A question whose last alternative ends the column."""
    options = zip("ABCDE", ("primeira", "segunda", "terceira", "quarta", "quinta"), strict=True)
    return [
        (x, 80, f"QUESTÃO {number}"),
        (x, 110, f"Enunciado da questão {number}, longo o bastante para validar."),
        *extra,
        *(
            (x, 600 + 20 * row, f"{letter} {word} opção da questão {number}.")
            for row, (letter, word) in enumerate(options)
        ),
    ]


def _furniture(page: int, *, barcode: str = "AZUL75SAB", year: str | None = "2013") -> list[Item]:
    items = [
        (LEFT, 40, f"*{barcode}{page}*"),
        (LEFT, 760, f"CN - 1º dia | Caderno 1 - AZUL - Página {page}"),
    ]
    return items if year is None else [*items, (*YEAR_SPOT, year)]


def _write(path: Path, pages: list[list[Item]]) -> Path:
    doc = pymupdf.open()
    for items in pages:
        page = doc.new_page(width=580, height=780)
        for x, y, text in items:
            page.insert_text((x, y), text, fontsize=8)
    doc.save(path)
    doc.close()
    return path


def _with_logo(path: Path, page: int) -> Path:
    """The same booklet with the ENEM logo printed on one of its pages."""
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 90, 60), False)
    pixmap.clear_with(120)
    target = path.with_name("with_logo.pdf")
    with pymupdf.open(path) as doc:
        doc[page - 1].insert_image(pymupdf.Rect(200, 90, 290, 130), pixmap=pixmap)
        doc.save(target)
    return target


def _questions(path: Path, *, images: bool = False) -> dict:
    parsed = PdfDocumentParser(glyph_recovery=False).parse(path, extract_images=images)
    return {q.number: q for q in QuestionExtractor(attach_images=images).extract(parsed)}


def _booklet_pages(count: int, **furniture) -> list[list[Item]]:
    """``count`` pages with one question per column, numbered from 1."""
    return [
        [*_furniture(page, **furniture), *_question(2 * page - 1, LEFT), *_question(2 * page, RIGHT)]
        for page in range(1, count + 1)
    ]


def _last_alternatives(questions: dict) -> set[str]:
    return {q.alternatives[-1].text.rsplit(" ", 1)[0] for q in questions.values()}


@pytest.mark.parametrize(
    "text",
    [
        "2015 *AZUL75SAB17*",  # 2010 PPL, 2014 PPL, 2015
        "*amar25dom2*\n2010",  # 2010 PPL, day 2, pages 2 and 3
        "01 \n*010175AZ32*",  # 2020, last page
        "*DO1725AM1* \n*DO1725AM1*",  # 2018 PPL, cover
    ],
)
def test_barcode_with_the_numbers_printed_beside_it_is_furniture(text):
    assert _is_furniture(text)


def test_text_with_asterisks_is_not_a_barcode():
    """2016, second application: a text on netiquette marks *bold* this way."""
    assert not _is_furniture("Regra 2 – Para dar ênfase, use *asteriscos* ou _sublinhado_.")


def test_header_year_does_not_join_the_previous_column(tmp_path):
    """2013: "ENEM" is a drawing, so the header leaves a lone "2013" in the text layer."""
    questions = _questions(_write(tmp_path / "exam.pdf", _booklet_pages(8)))

    assert sorted(questions) == list(range(1, 17))
    assert _last_alternatives(questions) == {"quinta opção da questão"}


def test_year_on_a_chart_axis_is_kept(tmp_path):
    """2014, day 2, p. 22-25: the chart of a question labels a bar with the year of the exam."""
    pages = _booklet_pages(8)
    labels = ((340, 300, "2012"), (420, 300, "2013"))
    pages[2] = [*_furniture(3), *_question(5, LEFT), *_question(6, RIGHT, extra=labels)]

    questions = _questions(_write(tmp_path / "exam.pdf", pages))

    assert "2012" in questions[6].statement
    assert "2013" in questions[6].statement
    assert _last_alternatives(questions) == {"quinta opção da questão"}


def test_header_year_is_recognised_where_the_barcode_block_absorbed_it(tmp_path):
    """2010 PPL: the year shares the barcode's block on every page but one."""
    pages = []
    for number in range(1, 9):
        items = [*_question(2 * number - 1, LEFT), *_question(2 * number, RIGHT)]
        header = [(RIGHT, 40, "2010"), (RIGHT, 49, f"*azul75sab{number}*")]
        if number == 8:
            header = [(RIGHT, 40, "2010"), (LEFT, 22, f"*azul75sab{number}*")]
        pages.append([*items, *header])
    path = _write(tmp_path / "exam.pdf", pages)
    with pymupdf.open(path) as doc:
        blocks = [[b[4].split() for b in page.get_text("blocks") if "2010" in b[4]] for page in doc]
    assert blocks[0] == [["2010", "*azul75sab1*"]] and blocks[7] == [["2010"]], "the layout under test"

    questions = _questions(path)

    assert _last_alternatives(questions) == {"quinta opção da questão"}


def test_whatever_shares_the_header_or_footer_line_is_furniture(tmp_path):
    """2020 PPL prints "2ª aplicação" beside the footer and 2021 the number of the page."""
    pages = _booklet_pages(4, year=None)
    for number, items in enumerate(pages, start=1):
        items += [(467, 40, "03"), (300, 760, "2ª aplicação"), (518, 760, str(number))]

    questions = _questions(_write(tmp_path / "exam.pdf", pages))

    assert _last_alternatives(questions) == {"quinta opção da questão"}


def test_a_figure_label_near_the_footer_is_kept(tmp_path):
    pages = _booklet_pages(4, year=None)
    pages[1].append((RIGHT, 735, "rótulo da figura"))

    questions = _questions(_write(tmp_path / "exam.pdf", pages))

    assert questions[4].alternatives[-1].text == "quinta opção da questão 4. rótulo da figura"


@pytest.mark.parametrize("numbers", [["2013"], ["03", "02"]])
def test_numbers_on_the_back_cover_do_not_join_the_last_question(tmp_path, numbers):
    """The back cover has nothing but the year (2013-2017) or the number of the booklet (2024)."""
    back = [*_furniture(5, year=None), *((317 + 40 * i, 480 + 60 * i, text) for i, text in enumerate(numbers))]
    questions = _questions(_write(tmp_path / "exam.pdf", [*_booklet_pages(4, year=None), back]))

    assert questions[8].alternatives[-1].text == "quinta opção da questão 8."


def test_nothing_on_the_essay_draft_sheet_joins_the_last_question(tmp_path):
    """2017, day 1: the year of the logo is printed above the heading of the sheet."""
    sheet = [
        *_furniture(5, year=None),
        (266, 140, "2017"),
        (167, 170, "Transcreva a sua Redação para a Folha de Redação."),
        *((18, 190 + 18 * line, str(line)) for line in range(1, 31)),
    ]
    path = _write(tmp_path / "exam.pdf", [*_booklet_pages(4, year=None), sheet])

    questions = _questions(_with_logo(path, page=5), images=True)

    assert questions[8].alternatives[-1].text == "quinta opção da questão 8."
    assert questions[8].images == [], "the logo is not a figure of the question"


def test_logo_on_the_back_cover_is_not_a_figure_of_the_last_question(tmp_path):
    """2009, day 1, pink booklet: the last page has the logo and no text."""
    path = _write(tmp_path / "exam.pdf", [*_booklet_pages(4, year=None), []])

    questions = _questions(_with_logo(path, page=5), images=True)

    assert questions[8].images == []


def test_figure_on_the_last_page_with_text_is_kept(tmp_path):
    path = _write(tmp_path / "exam.pdf", _booklet_pages(4, year=None))

    questions = _questions(_with_logo(path, page=4), images=True)

    assert [len(questions[number].images) for number in (7, 8)] == [1, 0]


def test_scratch_area_label_is_not_part_of_the_question():
    """2010: "Rascunho" heads the blank space under the last alternative."""

    def block(text: str, y: float) -> TextBlock:
        return TextBlock(page=1, column=0, x0=30, y0=y, x1=280, y1=y + 4, text=text)

    blocks = [
        block("Questão 90", 0),
        block("O técnico rascunhou cinco propostas. O rascunho que atende ao pedido é o", 5),
        block("A\tum.\nB\tdois.\nC\ttrês.\nD\tquatro.\nE\tcinco.\nRascunho", 10),
        block("Rascunho\nRascunho", 20),
    ]
    parsed = ParsedPdf(path=Path("memory"), page_count=1, blocks=blocks)

    (question,) = QuestionExtractor(attach_images=False).extract(parsed)

    assert question.alternatives[-1].text == "cinco."
    assert "rascunho que atende" in question.statement
