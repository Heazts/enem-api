"""Which question, and which alternative, a figure belongs to."""

from __future__ import annotations

from pathlib import Path

import pytest

from importer.extractors.question_extractor import ExtractedAlternative, QuestionExtractor, _letter_beside
from importer.parsers.pdf_document import ExtractedImage, PageInfo, ParsedPdf, TextBlock, _is_single_column


def _image(x0: float, y0: float, x1: float, y1: float, name: str = "figure", page: int = 1) -> ExtractedImage:
    return ExtractedImage(
        page=page,
        xref=1,
        column=0 if x0 < 290 else 1,
        x0=x0,
        y0=y0,
        x1=x1,
        y1=y1,
        width=100,
        height=100,
        ext="png",
        data=b"",
        sha256=name,
    )


def _letters(places: dict[str, tuple[float, float]], texts: dict[str, str] | None = None) -> list[ExtractedAlternative]:
    return [
        ExtractedAlternative(letter=letter, text=(texts or {}).get(letter, ""), label_page=1, label_x=x, label_y=y)
        for letter, (x, y) in places.items()
    ]


def _owner(image: ExtractedImage, letters: list[ExtractedAlternative]) -> str | None:
    found = _letter_beside(image, letters)
    return found.letter if found else None


def test_figures_side_by_side_go_to_the_letter_before_each():
    """2024, question 100: A and D are printed at the same height."""
    letters = _letters({"A": (40, 100), "B": (40, 200), "C": (40, 300), "D": (170, 100), "E": (170, 200)})

    assert _owner(_image(55, 98, 150, 180), letters) == "A"
    assert _owner(_image(185, 90, 280, 170), letters) == "D"
    assert _owner(_image(185, 195, 280, 270), letters) == "E"


def test_a_picture_that_shows_every_alternative_belongs_to_none():
    letters = _letters({letter: (40, 100 + 50 * n) for n, letter in enumerate("ABCDE")})

    assert _owner(_image(55, 95, 250, 330), letters) is None


def test_a_letter_with_text_keeps_its_figure_from_the_next_one():
    letters = _letters({"A": (40, 100), "B": (40, 125)}, {"A": "um texto"})

    assert _owner(_image(55, 90, 150, 115), letters) == "A"


@pytest.mark.parametrize("box", [(55, 400, 150, 450), (10, 100, 30, 120)])
def test_a_figure_away_from_the_letters_belongs_to_the_statement(box):
    assert _owner(_image(*box), _letters({"A": (40, 100)})) is None


# -- questions ---------------------------------------------------------------


def _question(number: int, x: float, y: float, page: int = 1) -> list[TextBlock]:
    column = 0 if x < 290 else 1
    lines = [f"QUESTÃO {number}", f"Enunciado da questão {number}, longo o bastante."]
    lines += [f"{letter}\topção {letter} da questão {number}." for letter in "ABCDE"]
    return [
        TextBlock(page=page, column=column, x0=x, y0=y + 10 * n, x1=x + 230, y1=y + 10 * n + 9, text=line)
        for n, line in enumerate(lines)
    ]


def _figures(blocks: list[TextBlock], images: list[ExtractedImage], *, single_column: bool = False) -> dict[int, list]:
    pages = [PageInfo(1, 580, 780, 1000, True, single_column)]
    parsed = ParsedPdf(path=Path("memory"), page_count=1, blocks=blocks, images=images, pages=pages)
    return {q.number: [i.sha256 for i in q.images] for q in QuestionExtractor().extract(parsed)}


def test_a_figure_of_a_shared_text_is_not_the_previous_question_s():
    """2009, day 2: the chart for 137 and 138 was served with question 136."""
    header = TextBlock(page=1, column=0, x0=30, y0=200, x1=280, y1=210, text="Texto para as questões 137 e 138")
    blocks = [*_question(136, 30, 60), header, *_question(137, 30, 500)]
    images = [_image(40, 70, 200, 78, "own"), _image(40, 230, 200, 400, "chart"), _image(40, 512, 200, 518, "next")]

    assert _figures(blocks, images) == {136: ["own"], 137: ["next"]}


def test_a_page_with_a_single_column_has_no_second_one():
    """2021, day 2: pieces of the diagram of question 101, on the right, went to 102."""
    blocks = [*_question(101, 30, 60), *_question(102, 30, 400)]
    images = [_image(350, 100, 500, 200, "right")]

    assert _figures(blocks, images, single_column=True) == {101: ["right"], 102: []}
    assert _figures(blocks, images) == {101: [], 102: ["right"]}


def test_a_heading_just_left_of_the_middle_is_in_the_second_column():
    blocks = [*_question(13, 30, 60), *_question(14, 285, 60)]

    assert _figures(blocks, [_image(300, 75, 500, 78)]) == {13: [], 14: ["figure"]}


def test_a_logo_on_two_questions_is_a_figure_of_neither():
    blocks = [*_question(1, 30, 60), *_question(47, 30, 400)]
    images = [_image(40, 70, 90, 78, "logo"), _image(40, 410, 90, 418, "logo"), _image(40, 420, 90, 428, "map")]

    assert _figures(blocks, images) == {1: [], 47: ["map"]}


def test_single_column_pages_are_told_by_their_long_lines():
    line = "uma linha de texto corrido com bem mais de quarenta e cinco letras\n"
    across = (40, 0, 540, 60, line * 5, 0, 0)
    left, right = (40, 0, 280, 60, line * 5, 0, 0), (300, 0, 540, 60, line * 5, 1, 0)

    assert _is_single_column([across], 290)
    assert not _is_single_column([left, right], 290)
    assert not _is_single_column([(40, 0, 540, 60, "um título\n", 0, 0)], 290)
