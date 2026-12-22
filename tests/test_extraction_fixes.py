"""Extraction fixes: lost lines, letterless alternatives, languages, areas.

Every case reproduces a layout found in an official booklet; the comment on each
test names where.
"""

from __future__ import annotations

from pathlib import Path

from importer.extractors.question_extractor import QuestionExtractor
from importer.parsers.pdf_document import ParsedPdf, TextBlock, _is_furniture
from importer.validators.question_validator import QuestionCandidate, QuestionValidator


def block(text: str, *, y: float, page: int = 1, column: int = 0, recovered: bool = False) -> TextBlock:
    return TextBlock(page=page, column=column, x0=30, y0=y, x1=280, y1=y + 4, text=text, recovered=recovered)


def extract(blocks: list[TextBlock]):
    parsed = ParsedPdf(path=Path("memory"), page_count=1, blocks=blocks)
    return QuestionExtractor(attach_images=False).extract(parsed)


def by_number(questions) -> dict:
    return {(q.number, q.language): q for q in questions}


# -- lines lost when a misread alternative was put back ----------------------


def test_credit_and_command_survive_a_statement_line_read_as_alternative_a():
    """2017 superampliada, question 99.

    "A figura mostra..." opens alternative A; the credit after the figure then
    looked like furniture printed after the last alternative, so it and the
    command of the question were skipped - and stayed lost once the real block
    demoted the false A.
    """
    question = extract(
        [
            block("QUESTÃO 99", y=0),
            block("Texto de apoio suficientemente longo para o enunciado da questão.", y=5),
            block("A figura mostra como é a emissão de radiação eletromagnética.", y=10),
            block("Comprimento de onda (nm)", y=15),
            block("Disponível em: http://zeiss-campus.magnet.fsu.edu. Acesso em: 8 maio 2017 (adaptado).", y=20),
            block("Qual tipo de lâmpada melhor atende ao desejo do arquiteto?", y=25),
            block("A Haleto metálico.", y=30),
            block("B Tungstênio.", y=35),
            block("C Mercúrio.", y=40),
            block("D Xênon.", y=45),
            block("E LED.", y=50),
        ]
    )[0]

    assert [a.text for a in question.alternatives] == ["Haleto metálico.", "Tungstênio.", "Mercúrio.", "Xênon.", "LED."]
    assert "A figura mostra como é a emissão" in question.statement
    assert "Disponível em: http://zeiss-campus.magnet.fsu.edu" in question.statement
    assert question.statement.endswith("Qual tipo de lâmpada melhor atende ao desejo do arquiteto?")
    assert not question.parse_warnings


def test_figure_labels_go_back_to_the_statement():
    """2015 PPL, question 158: strips labelled A..E inside a figure."""
    question = extract(
        [
            block("QUESTÃO 158", y=0),
            block("Uma bandeira tem cinco faixas, dispostas conforme a figura.", y=5),
            block("A", y=10),
            block("B", y=12),
            block("C", y=14),
            block("D", y=16),
            block("E", y=18),
            block("Deseja-se pintar cada faixa com uma cor diferente.", y=20),
            block("A\t120\nB\t60\nC\t24\nD\t12\nE\t5", y=30),
        ]
    )[0]

    assert [a.text for a in question.alternatives] == ["120", "60", "24", "12", "5"]
    assert "a figura. A B C D E Deseja-se pintar" in question.statement


def test_parenthesised_label_in_a_table_is_restored_verbatim():
    """2009, question 18: "(A)" is the unit (ampere) of a table column."""
    question = extract(
        [
            block("QUESTÃO 18", y=0),
            block("Especificações de um aparelho de ar-condicionado.", y=5),
            block("Corrente", y=8),
            block("(A)", y=10),
            block("3,52/(12.000) 1.193 5,8", y=12),
            block("Qual é o consumo mensal do aparelho?", y=14),
            block("A\tum.\nB\tdois.\nC\ttrês.\nD\tquatro.\nE\tcinco.", y=20),
        ]
    )[0]

    assert "Corrente (A) 3,52/(12.000)" in question.statement
    assert "Qual é o consumo mensal" in question.statement
    assert question.alternatives[0].text == "um."


# -- 2010: the letter is a graphic, only the tab after it is text -----------


def _letterless_booklet(questions: int = 20, extra_tab_in: int | None = None) -> list[TextBlock]:
    blocks: list[TextBlock] = []
    y = 0.0
    for number in range(1, questions + 1):
        blocks.append(block(f"Questão {number}", y=y))
        # Prose opening with "A " must not be taken for alternative A here.
        blocks.append(block(f"A maioria das pessoas daqui era do campo, diz o texto {number}.", y=y + 1))
        if number == extra_tab_in:
            blocks.append(block("\t linha recuada que não é alternativa", y=y + 2))
        for index, word in enumerate(("primeira", "segunda", "terceira", "quarta", "quinta")):
            blocks.append(block(f"\t {word} alternativa da questão {number}.", y=y + 3 + index))
        y += 10
    return blocks


def test_letterless_alternatives_take_their_letter_from_the_order():
    questions = extract(_letterless_booklet())

    assert len(questions) == 20
    for question in questions:
        assert question.has_full_alternatives
        assert question.alternatives[0].text.startswith("primeira")
        assert question.alternatives[4].text.startswith("quinta")
        assert question.statement.startswith("A maioria das pessoas")
        assert not question.parse_warnings


def test_a_sixth_letterless_line_blocks_the_question_instead_of_shifting_letters():
    questions = by_number(extract(_letterless_booklet(extra_tab_in=7)))

    assert questions[(7, "pt-BR")].parse_warnings
    assert not questions[(8, "pt-BR")].parse_warnings


def test_tab_lines_are_not_alternatives_in_a_booklet_that_prints_letters():
    blocks = _letterless_booklet()
    blocks.append(block("Questão 21", y=500))
    blocks.append(block("Enunciado com alternativas impressas com letra.", y=501))
    blocks.append(block("A\tum.\nB\tdois.\nC\ttrês.\nD\tquatro.\nE\tcinco.", y=502))

    questions = by_number(extract(blocks))

    assert questions[(21, "pt-BR")].has_full_alternatives
    # The tab-led lines were not promoted to alternatives B..E.
    assert [a.letter for a in questions[(1, "pt-BR")].alternatives] in ([], ["A"])
    assert not questions[(1, "pt-BR")].has_full_alternatives


# -- language blocks --------------------------------------------------------


def _five_alternatives(y: float) -> TextBlock:
    return block("A\tum.\nB\tdois.\nC\ttrês.\nD\tquatro.\nE\tcinco.", y=y)


def test_language_heading_with_a_colon_is_understood():
    """2022 prints "(opção: inglês)"; without the colon rule all ten were pt-BR."""
    questions = extract(
        [
            block("Questões de 01 a 05 (opção: inglês)", y=0),
            block("QUESTÃO 01", y=5),
            block("English statement long enough to be validated correctly.", y=10),
            _five_alternatives(15),
            block("Questões de 01 a 05 (opção: espanhol)", y=20),
            block("QUESTÃO 01", y=25),
            block("Enunciado en español suficientemente largo para validar.", y=30),
            _five_alternatives(35),
        ]
    )
    assert sorted(q.language for q in questions) == ["en", "es"]


def test_digital_booklet_states_its_language_once_on_the_cover():
    questions = by_number(
        extract(
            [
                block("ATENÇÃO: as questões de 01 a 05 são relativas à língua estrangeira (espanhol).", y=0),
                block("QUESTÃO 01", y=5),
                block("Enunciado en español suficientemente largo para validar.", y=10),
                _five_alternatives(15),
                block("QUESTÃO 06", y=20),
                block("Enunciado em português suficientemente longo para validar.", y=25),
                _five_alternatives(30),
            ]
        )
    )
    assert (1, "es") in questions
    assert (6, "pt-BR") in questions


def test_letter_spaced_markers_and_headings_of_2026_are_read():
    questions = by_number(
        extract(
            [
                block("Q uestõ es de 01 a 05 ( opç ã o espanh ol)", y=0),
                block("Q U ES T Ã O 05", y=5),
                block("Enunciado en español suficientemente largo para validar.", y=10),
                _five_alternatives(15),
                block("CI Ê N CI AS H U M", y=20),
                block("AN AS E S U AS T ECN O LO G I AS", y=22),
                block("Q U ES T Ã O 46", y=25),
                block("Enunciado de humanas suficientemente longo para validar.", y=30),
                _five_alternatives(35),
            ]
        )
    )

    assert (5, "es") in questions
    humanas = questions[(46, "pt-BR")]
    assert humanas.area_slug == "ciencias-humanas"
    assert "T ECN O LO G I AS" not in humanas.statement


def test_wrapped_area_heading_is_not_glued_to_the_previous_question():
    questions = by_number(
        extract(
            [
                block("QUESTÃO 45", y=0),
                block("Enunciado suficientemente longo para ser validado.", y=5),
                _five_alternatives(10),
                block("M AT EM Á T I CA E S U AS", y=20),
                block("T ECN O LO G I AS", y=22),
                block("QUESTÃO 136", y=25),
                block("Enunciado de matemática suficientemente longo.", y=30),
                _five_alternatives(35),
            ]
        )
    )

    assert questions[(45, "pt-BR")].alternatives[4].text == "cinco."
    assert questions[(136, "pt-BR")].area_slug == "matematica"


# -- provenance of the text --------------------------------------------------


def test_question_built_from_recovered_text_is_marked():
    questions = by_number(
        extract(
            [
                block("QUESTÃO 01", y=0),
                block("Enunciado lido pelos nomes dos glifos da fonte.", y=5, recovered=True),
                _five_alternatives(10),
                block("QUESTÃO 02", y=20),
                block("Enunciado lido diretamente da camada de texto.", y=25),
                _five_alternatives(30),
            ]
        )
    )
    assert questions[(1, "pt-BR")].text_recovered
    assert not questions[(2, "pt-BR")].text_recovered


# -- validation ---------------------------------------------------------------


def _candidate(**overrides) -> QuestionCandidate:
    base = {
        "number": 12,
        "year": 2024,
        "language": "pt-BR",
        "statement": "Enunciado suficientemente longo para ser considerado válido.",
        "alternative_letters": list("ABCDE"),
        "alternative_texts": ["a", "b", "c", "d", "e"],
        "official_answer": "C",
        "cancelled": False,
        "source_document_id": "doc-1",
        "source_page": 5,
        "exam_present": True,
    }
    base.update(overrides)
    return QuestionCandidate(**base)


def test_disagreeing_official_keys_block_publication():
    result = QuestionValidator().validate(_candidate(answer_conflict=True))
    assert result.status == "needs_review"
    assert "ANSWER_CONFLICT" in {issue.code for issue in result.blocking_issues}


def test_editions_before_2009_need_no_area():
    """The four knowledge areas only exist from 2009 on."""
    legacy = QuestionValidator().validate(_candidate(year=2005, area_present=False))
    assert "MISSING_AREA" not in {issue.code for issue in legacy.issues}
    assert legacy.status == "published"

    modern = QuestionValidator().validate(_candidate(year=2009, area_present=False))
    assert "MISSING_AREA" in {issue.code for issue in modern.blocking_issues}


def _alternatives_at(y: float, *, page: int, column: int) -> TextBlock:
    return TextBlock(
        page=page,
        column=column,
        x0=30,
        y0=y,
        x1=280,
        y1=y + 4,
        text="A\tum.\nB\tdois.\nC\ttrês.\nD\tquatro.\nE\tcinco.",
    )


def test_last_question_of_a_language_block_read_after_the_next_heading_keeps_its_language():
    """2013: the left column holds Q94, the "96 a 135" heading and Q96; Q95 tops the right one."""

    def at(text: str, y: float, column: int = 0) -> TextBlock:
        return TextBlock(page=1, column=column, x0=30, y0=y, x1=280, y1=y + 4, text=text)

    questions = extract(
        [
            at("Questões de 91 a 95 (opção espanhol)", 0),
            at("QUESTÃO 94", 5),
            at("Enunciado en español suficientemente largo para validar.", 10),
            _alternatives_at(15, page=1, column=0),
            at("Questões de 96 a 135", 20),
            at("QUESTÃO 96", 25),
            at("Enunciado em português suficientemente longo para validar.", 30),
            _alternatives_at(35, page=1, column=0),
            at("QUESTÃO 95", 0, column=1),
            at("Duerme negrito, enunciado en español largo para validar.", 5, column=1),
            _alternatives_at(10, page=1, column=1),
        ]
    )

    languages = {q.number: q.language for q in questions}
    assert languages == {94: "es", 95: "es", 96: "pt-BR"}


def test_portuguese_question_is_not_given_the_english_letter_of_a_dual_number():
    from importer.extractors.question_extractor import ExtractedAlternative, ExtractedQuestion
    from importer.parsers.answer_key import AnswerEntry, AnswerKeyDocument
    from importer.pipeline import ImportPipeline

    def question(number: int) -> ExtractedQuestion:
        return ExtractedQuestion(
            number=number,
            language="pt-BR",
            statement="Enunciado sintético.",
            alternatives=[ExtractedAlternative(letter=letter, text=letter) for letter in "ABCDE"],
            raw_text="",
            page_start=1,
            page_end=1,
            column=0,
            y_start=0.0,
            y_end=1.0,
        )

    key = AnswerKeyDocument(
        entries=[
            AnswerEntry(number=95, letter="A", language="en"),
            AnswerEntry(number=95, letter="C", language="es"),
            AnswerEntry(number=94, letter="C", language="en"),
            AnswerEntry(number=94, letter="C", language="es"),
        ]
    )

    assert ImportPipeline._key_entry(question(95), key) is None
    assert ImportPipeline._key_entry(question(94), key).letter == "C"


def _split_marker_booklet(detached: str, *, detached_y: float) -> list[TextBlock]:
    """2010 PPL blue: "Questão 91" is "Questão 9" plus a "1" in its own text run."""

    def at(text: str, y: float, x: float = 30) -> TextBlock:
        return TextBlock(page=1, column=0, x0=x, y0=y, x1=280, y1=y + 4, text=text)

    return [
        at("Questões de 91 a 95 (opção espanhol)", 0),
        at("Questão 9 ", 5),
        at(detached, detached_y, x=85),
        at("La cueca es la danza nacional de Chile, enunciado largo.", 10),
        _alternatives_at(15, page=1, column=0),
        at("Questão 92", 20),
        at("El sistema que se ha estado utilizando, enunciado largo.", 25),
        _alternatives_at(30, page=1, column=0),
    ]


def test_marker_number_split_in_two_runs_is_joined_and_keeps_the_language():
    questions = extract(_split_marker_booklet("1", detached_y=5.1))

    assert [(q.number, q.language) for q in questions] == [(91, "es"), (92, "es")]
    assert questions[0].statement.startswith("La cueca")


def test_a_number_is_not_joined_from_another_line_or_outside_the_printed_range():
    below = extract(_split_marker_booklet("1", detached_y=9))
    outside = extract(_split_marker_booklet("7", detached_y=5.1))

    assert below[0].number == 9
    assert outside[0].number == 9


def _at(text: str, y: float, *, page: int = 1) -> TextBlock:
    return TextBlock(page=page, column=0, x0=30, y0=y, x1=280, y1=y + 4, text=text)


def test_hidden_marker_inside_the_english_block_does_not_cut_the_question():
    """2022 yellow: a "QUESTÃO 06" lies under the comic strip of English question 05."""
    questions = extract(
        [
            _at("Questões de 01 a 05 (opção: inglês)", 0),
            _at("QUESTÃO 05", 5),
            _at("BEYOND THE CASTLE IS A HIGH WALL WITH NO GATE", 10),
            _at("A TERRIBLE BLOODLUST!", 12),
            _at("QUESTÃO 06", 15),
            _at("Nessa tirinha, o comportamento da mulher expressa", 20),
            _alternatives_at(25, page=1, column=0),
            _at("Questões de 01 a 05 (opção: espanhol)", 30),
            _at("QUESTÃO 05", 35),
            _at("Enunciado en español suficientemente largo para validar.", 40),
            _alternatives_at(45, page=1, column=0),
            _at("QUESTÃO 06", 50),
            _at("Enunciado em português suficientemente longo para validar.", 55),
            _alternatives_at(60, page=1, column=0),
        ]
    )

    assert [(q.number, q.language) for q in questions] == [(5, "en"), (5, "es"), (6, "pt-BR")]
    assert "BEYOND THE CASTLE" in questions[0].statement
    assert "Nessa tirinha" in questions[0].statement
    assert "TERRIBLE BLOODLUST" in questions[0].statement
    assert [a.text for a in questions[0].alternatives] == ["um.", "dois.", "três.", "quatro.", "cinco."]


def test_second_cover_inside_the_file_does_not_join_the_last_alternative():
    """One 2016 PPL file holds the booklet twice; the second cover follows question 90."""
    cover = [
        _at("EXAME NACIONAL DO ENSINO MÉDIO", 5, page=2),
        _at("LEIA ATENTAMENTE AS INSTRUÇÕES SEGUINTES:", 10, page=2),
        _at("Este CADERNO DE QUESTÕES contém 90 questões.", 15, page=2),
    ]
    question = [
        _at("QUESTÃO 90", 5),
        _at("Enunciado em português suficientemente longo para validar.", 10),
        _alternatives_at(15, page=1, column=0),
    ]
    first_cover = [_at("LEIA ATENTAMENTE AS INSTRUÇÕES SEGUINTES:", 1, page=0)]

    questions = extract(first_cover + question + cover)

    assert [q.number for q in questions] == [90]
    assert questions[0].alternatives[-1].text == "cinco."


# -- alternatives that are figures -------------------------------------------


def test_command_read_as_alternative_a_goes_back_when_the_others_are_figures():
    """2024, day 2, question 162: the grid of figures is read out of order."""
    question = extract(
        [
            block("QUESTÃO 162", y=0),
            block("Uma pessoa percorre as rampas da figura, em planos ortogonais ao da base.", y=5),
            block("A projeção ortogonal, sobre o plano da base, da trajetória descrita é", y=10),
            block("A\t", y=20),
            block("D\t", y=20),
            block("B\t", y=30),
            block("E\t", y=30),
            block("C\t", y=40),
        ]
    )[0]

    assert [(a.letter, a.text) for a in question.alternatives] == [(letter, "") for letter in "ABCDE"]
    assert question.statement.endswith("A projeção ortogonal, sobre o plano da base, da trajetória descrita é")


def test_letter_that_ends_the_command_is_the_label_of_the_first_figure():
    """2021 digital, day 2, question 139."""
    blocks = [
        block("QUESTÃO 139", y=0),
        block("Uma pessoa dispõe de 6 tecidos e de 15 pedras ornamentais para as fantasias.", y=5),
        block("A quantidade de fantasias diferentes é representada pela expressão", y=10),
        *(block(letter, y=20 + 10 * n) for n, letter in enumerate("ABCDE")),
    ]
    question = extract(blocks)[0]

    assert [(a.letter, a.text) for a in question.alternatives] == [(letter, "") for letter in "ABCDE"]
    assert question.alternatives[0].label_y == 20
    assert question.statement.endswith("A quantidade de fantasias diferentes é representada pela expressão")


def test_mark_of_an_anchored_figure_is_not_a_text():
    """2025, day 2, question 129."""
    blocks = [block("QUESTÃO 129", y=0), block("Qual gráfico representa a situação descrita no texto?", y=5)]
    blocks += [block(letter, y=10 + n) for n, letter in enumerate("ABCDE")] + [block("\ufffc", y=16)]

    assert [a.text for a in extract(blocks)[0].alternatives] == [""] * 5


def test_texts_and_figures_mixed_as_alternatives_are_held_for_review():
    """2009, question 93: the credits of five paintings were read as their alternatives."""
    candidate = QuestionCandidate(
        number=93,
        year=2009,
        language="pt-BR",
        statement="Enunciado suficientemente longo para ser considerado válido.",
        alternative_letters=list("ABCDE"),
        alternative_texts=["Acesso em: 9 jul. 2009.", "Athos Bulcão.", "Rubem Valentim.", "", "em: 5 set. 2009."],
        alternative_has_image=[False, False, False, True, False],
        official_answer="B",
        cancelled=False,
        source_document_id="doc",
        source_page=3,
        exam_present=True,
        area_present=True,
    )
    result = QuestionValidator().validate(candidate)

    assert result.status == "needs_review"
    assert [issue.code for issue in result.blocking_issues] == ["MIXED_ALTERNATIVES"]


def test_spaced_watermark_is_not_the_last_alternative():
    """2025, second application: "E N E M 2 0 2 5" across the page."""
    assert _is_furniture("E N E M 2 0 2 5 " * 6)
