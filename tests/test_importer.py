"""Importer tests: extraction, answer keys, validation, dedup and security.

The unit tests build synthetic inputs so they run anywhere. The integration
tests run against the real INEP booklet when it has already been downloaded and
skip otherwise, so CI stays green without network access while a local run still
verifies the genuine document.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pymupdf
import pytest

from importer import text_quality
from importer.catalog import targets_from_year_payload
from importer.deduplication.deduplicator import DedupCandidate, QuestionDeduplicator
from importer.extractors.question_extractor import (
    ExtractedAlternative,
    ExtractedQuestion,
    QuestionExtractor,
    build_line_stream,
)
from importer.parsers.pdf_document import (
    ParsedPdf,
    PdfDocumentParser,
    TextBlock,
    _is_furniture,
)
from importer.pipeline import ImportStats
from importer.validators.question_validator import QuestionCandidate, QuestionValidator

PROVA = Path("data/raw/2024/regular/enem-2024-regular-d1-cd1-azul/prova/2024_PV_impresso_D1_CD1.pdf")
GABARITO = Path("data/raw/2024/regular/enem-2024-regular-d1-cd1-azul/gabarito/2024_GB_impresso_D1_CD1.pdf")
MARKED_GABARITO_2010 = Path(
    "data/raw/2010/regular/enem-2010-regular-d1-cd1-azul/gabarito/dia1_caderno1_azul_com_gab.pdf"
)


def block(text: str, *, page: int = 1, column: int = 0, y: float = 0.0) -> TextBlock:
    return TextBlock(page=page, column=column, x0=30, y0=y, x1=280, y1=y + 10, text=text)


# -- furniture filtering --------------------------------------------------


def test_watermark_band_is_discarded():
    assert _is_furniture("ENEM2024" * 20)


def test_watermark_with_corrupted_glyph_is_discarded():
    """The text layer mangles glyphs, so counting beats pattern-stripping."""
    assert _is_furniture("ENEM2024ENEM2024ENEM20E4ENEM2024ENEM2024ENEM2024")


def test_page_barcode_is_discarded():
    assert _is_furniture("*010175AZ3*")


def test_running_footer_is_discarded():
    assert _is_furniture("• LINGUAGENS, CÓDIGOS E SUAS TECNOLOGIAS E REDAÇÃO • 1º DIA • CADERNO 1 • AZUL\n3")


def test_cover_instructions_are_kept():
    """Mentions CADERNO but is real content, so it must survive."""
    assert not _is_furniture("1. Este CADERNO DE QUESTÕES contém 90 questões numeradas de 01 a 90.")


def test_real_content_is_kept():
    assert not _is_furniture("A relação entre as citações reside na crença de que é necessário")


# -- extraction -----------------------------------------------------------


def _extract(blocks: list[TextBlock]):
    parsed = ParsedPdf(path=Path("memory"), page_count=1, blocks=blocks)
    return QuestionExtractor(attach_images=False).extract(parsed)


def test_alternative_wrapping_across_blocks_is_reassembled():
    """B wraps into the following block; it must not be truncated."""
    questions = _extract(
        [
            block("QUESTÃO 07", y=0),
            block("Enunciado suficientemente longo para passar na validação.", y=10),
            block("A\tprimeira alternativa.\nB\tsegunda alternativa que continua", y=20),
            block("na linha seguinte.\nC\tterceira.", y=30),
            block("D\tquarta.\nE\tquinta.", y=40),
        ]
    )
    assert len(questions) == 1
    question = questions[0]
    assert [a.letter for a in question.alternatives] == ["A", "B", "C", "D", "E"]
    assert question.alternatives[1].text == "segunda alternativa que continua na linha seguinte."
    assert question.has_full_alternatives


def test_language_sections_split_questions_sharing_a_number():
    questions = _extract(
        [
            block("Questões de 01 a 05 (opção inglês)", y=0),
            block("QUESTÃO 01", y=10),
            block("English statement long enough to validate correctly.", y=20),
            block("A\tone.\nB\ttwo.\nC\tthree.\nD\tfour.\nE\tfive.", y=30),
            block("Questões de 01 a 05 (opção espanhol)", y=40),
            block("QUESTÃO 01", y=50),
            block("Enunciado en español suficientemente largo para validar.", y=60),
            block("A\tuno.\nB\tdos.\nC\ttres.\nD\tcuatro.\nE\tcinco.", y=70),
        ]
    )
    assert len(questions) == 2
    assert {q.language for q in questions} == {"en", "es"}
    assert all(q.number == 1 for q in questions)
    # Same number, different content: they are distinct questions.
    assert questions[0].content_hash(2024) != questions[1].content_hash(2024)


def test_essay_section_terminates_the_last_question():
    questions = _extract(
        [
            block("QUESTÃO 90", y=0),
            block("Enunciado final suficientemente longo para validar.", y=10),
            block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", y=20),
            block("PROPOSTA DE REDAÇÃO", y=30),
            block("Texto da proposta que não pertence à questão.", y=40),
        ]
    )
    assert len(questions) == 1
    assert questions[0].alternatives[4].text == "cinco."


def test_essay_images_are_not_attributed_to_the_last_question():
    """Figures after the essay marker belong to the essay, not to question 45."""
    from importer.parsers.pdf_document import ExtractedImage

    def image(page: int, y: float) -> ExtractedImage:
        return ExtractedImage(
            page=page,
            xref=1,
            column=0,
            x0=0,
            y0=y,
            x1=100,
            y1=y + 50,
            width=200,
            height=200,
            ext="jpeg",
            data=b"x",
            sha256=f"hash-{page}-{y}",
        )

    blocks = [
        block("QUESTÃO 45", page=18, y=0),
        block("Enunciado da última questão, longo o suficiente.", page=18, y=10),
        block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", page=18, y=20),
        block("INSTRUÇÕES PARA A REDAÇÃO", page=19, y=0),
    ]
    parsed = ParsedPdf(
        path=Path("memory"),
        page_count=19,
        blocks=blocks,
        images=[image(18, 15), image(19, 331)],
    )
    questions = QuestionExtractor().extract(parsed)

    assert len(questions) == 1
    pages = [img.page for img in questions[0].images]
    assert pages == [18], f"essay image leaked into the question: {pages}"


def test_same_question_in_two_booklets_shares_identity():
    """Booklet colours renumber questions; identity must ignore the number.

    Verified against the real 2024 day-1 booklets, where the "Amazones"
    question is number 6 in Azul and number 9 in Amarelo.
    """
    body = [
        block("Enunciado identico nos dois cadernos, longo o suficiente.", y=10),
        block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", y=20),
    ]
    azul = _extract([block("QUESTÃO 06", y=0), *body])[0]
    amarelo = _extract([block("QUESTÃO 09", y=0), *body])[0]

    assert azul.number != amarelo.number
    assert azul.content_hash(2024) == amarelo.content_hash(2024)


def test_trailing_credit_is_not_glued_to_the_last_alternative():
    """A source credit after E belongs to the page, not to the alternative."""
    question = _extract(
        [
            block("QUESTÃO 79", y=0),
            block("Enunciado sobre acolhimento de refugiados pelos Estados.", y=10),
            block(
                "A\tplanejamento familiar.\nB\tsegregação territorial.\n"
                "C\thomogeneização cultural.\nD\tdiferenciação étnico-racial.\n"
                "E\tintegração socioeconômica.",
                y=20,
            ),
            block("MOREIRA, J. B. Refugiados no Brasil. REMHU, n. 43, jul.-dez. 2014.", y=30),
            block("Rio de Janeiro: Unirio, 2019.", y=40),
        ]
    )[0]

    assert question.alternatives[4].text == "integração socioeconômica."


def test_trailing_area_heading_is_not_glued_to_the_last_alternative():
    question = _extract(
        [
            block("QUESTÃO 05", y=0),
            block("Enunciado suficientemente longo para validar corretamente.", y=10),
            block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", y=20),
            block("LINGUAGENS, CÓDIGOS E SUAS TECNOLOGIAS", y=30),
        ]
    )[0]

    assert question.alternatives[4].text == "cinco."


def test_genuine_alternative_wrap_survives_the_credit_filter():
    """The filter must not swallow real continuations."""
    question = _extract(
        [
            block("QUESTÃO 07", y=0),
            block("Enunciado suficientemente longo para validar corretamente.", y=10),
            block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tuma alternativa que continua", y=20),
            block("na linha seguinte.", y=30),
        ]
    )[0]

    assert question.alternatives[4].text == "uma alternativa que continua na linha seguinte."


def test_statement_line_starting_with_a_is_not_read_as_an_alternative():
    """Portuguese statements routinely start a line with "A ".

    Older booklets separate the letter with a space, so "A partir da relação..."
    matches the alternative pattern. The real block is the run nearest the end
    of the question, and the misread text must return to the statement.
    """
    question = _extract(
        [
            block("Questão", y=0),
            block("1", y=5),
            block("Desde épocas remotas, a interação da sociedade com a natureza.", y=10),
            block("A partir da relação apresentada, é possível identificar:", y=20),
            block("A A extração de matérias-primas para o setor siderúrgico.", y=30),
            block("B A redução dos níveis de investimento do agronegócio.", y=40),
            block("C A extração de recursos naturais.", y=50),
            block("D A interrupção dos incentivos públicos ao turismo.", y=60),
            block("E O aumento da produtividade agrícola.", y=70),
        ]
    )[0]

    assert question.number == 1
    assert question.has_full_alternatives
    assert question.alternatives[0].text.startswith("A extração de matérias-primas")
    assert question.alternatives[4].text.startswith("O aumento")
    # Nothing was lost: the misread line is back in the statement.
    assert "A partir da relação apresentada" in question.statement
    assert not question.parse_warnings


def test_two_line_question_marker_is_recognised():
    """2009-era booklets print "Questão" and the number on separate lines."""
    questions = _extract(
        [
            block("Questão", y=0),
            block("8", y=5),
            block("A economia moderna depende da disponibilidade de energia.", y=10),
            block("A a poluição da água por metais da usina.", y=20),
            block("B a destruição do habitat de animais terrestres.", y=30),
            block("C o aumento na liberação de CO2.", y=40),
            block("D o consumo não renovável da água.", y=50),
            block("E o aprofundamento no leito do rio.", y=60),
        ]
    )
    assert len(questions) == 1
    assert questions[0].number == 8
    assert questions[0].has_full_alternatives


def _numbered(number: int, y: float) -> list:
    return [
        block(f"QUESTÃO {number:02d}", y=y),
        block("Enunciado suficientemente longo para validar corretamente.", y=y + 5),
        block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", y=y + 10),
    ]


def test_area_comes_from_the_booklet_heading_not_the_number():
    """Which area occupies which range changed between editions.

    2011 opens day 1 with Ciências Humanas, 2024 with Linguagens, so the same
    question number maps to different areas. The heading is authoritative.
    """
    questions = _extract(
        [
            block("CIÊNCIAS HUMANAS E SUAS TECNOLOGIAS", y=0),
            *_numbered(1, 20),
            block("CIÊNCIAS DA NATUREZA E SUAS TECNOLOGIAS", y=60),
            *_numbered(46, 80),
        ]
    )
    assert [q.area_slug for q in questions] == ["ciencias-humanas", "ciencias-natureza"]


def test_area_is_unknown_rather_than_guessed_without_a_heading():
    """No heading means no area - never a number-based guess."""
    questions = _extract(_numbered(120, 0))
    assert questions[0].area_slug is None


def test_content_hash_is_stable_and_accent_insensitive():
    first = _extract(
        [
            block("QUESTÃO 10", y=0),
            block("Enunciado com acentuação para verificar hash estável.", y=10),
            block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", y=20),
        ]
    )[0]
    second = _extract(
        [
            block("QUESTÃO 10", y=0),
            block("Enunciado  com   acentuacao para verificar hash estavel.", y=10),
            block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", y=20),
        ]
    )[0]
    assert first.content_hash(2024) == second.content_hash(2024)


def test_line_stream_preserves_reading_order():
    lines = build_line_stream([block("first\nsecond", y=0), block("third", column=1, y=0)])
    assert [line.text for line in lines] == ["first", "second", "third"]


# -- validation -----------------------------------------------------------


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


def test_valid_question_is_publishable():
    result = QuestionValidator().validate(_candidate())
    assert result.is_valid
    assert result.status == "published"
    assert result.quality_score >= 0.9


def test_missing_alternative_blocks_publication():
    result = QuestionValidator().validate(
        _candidate(alternative_letters=list("ABCD"), alternative_texts=["a", "b", "c", "d"])
    )
    assert not result.is_valid
    assert result.status == "needs_review"
    codes = {i.code for i in result.issues}
    assert "MISSING_ALTERNATIVE_E" in codes


def test_answer_outside_alternatives_is_rejected():
    result = QuestionValidator().validate(_candidate(official_answer="Z"))
    assert "ANSWER_NOT_IN_ALTERNATIVES" in {i.code for i in result.issues}


def test_cancelled_question_must_not_carry_an_answer():
    assert QuestionValidator().validate(_candidate(cancelled=True, official_answer="C")).is_valid is False
    result = QuestionValidator().validate(_candidate(cancelled=True, official_answer=None))
    assert result.status == "needs_review"
    assert "CANCELLED_QUESTION" in {issue.code for issue in result.issues}


def test_question_without_identified_area_needs_review():
    result = QuestionValidator().validate(_candidate(area_present=False))
    assert result.status == "needs_review"
    assert "MISSING_AREA" in {issue.code for issue in result.issues}


def test_missing_answer_key_blocks_publication():
    result = QuestionValidator().validate(_candidate(official_answer=None))
    assert "MISSING_ANSWER_KEY" in {i.code for i in result.issues}


# -- deduplication --------------------------------------------------------


def _dedup(key: str, statement: str, alts: list[str], language: str = "pt-BR") -> DedupCandidate:
    return DedupCandidate(
        key=key,
        year=2024,
        application="regular",
        language=language,
        statement=statement,
        alternatives=alts,
    )


def test_identical_content_is_auto_linkable():
    alts = ["um", "dois", "tres", "quatro", "cinco"]
    match = QuestionDeduplicator().compare(
        _dedup("a", "Mesmo enunciado exatamente igual.", alts),
        _dedup("b", "Mesmo  enunciado exatamente igual.", alts),
    )
    assert match is not None
    assert match.auto_linkable


def test_different_languages_are_never_duplicates():
    alts = ["um", "dois", "tres", "quatro", "cinco"]
    assert (
        QuestionDeduplicator().compare(
            _dedup("a", "Same words here entirely.", alts, language="en"),
            _dedup("b", "Same words here entirely.", alts, language="es"),
        )
        is None
    )


def test_unrelated_questions_are_not_duplicates():
    assert (
        QuestionDeduplicator().compare(
            _dedup("a", "Uma questão sobre ecologia e cadeias alimentares.", ["a", "b", "c", "d", "e"]),
            _dedup("b", "Outra questão sobre geometria espacial de cilindros.", ["f", "g", "h", "i", "j"]),
        )
        is None
    )


# -- api keys -------------------------------------------------------------


def test_api_key_is_stored_only_as_a_hash(session):
    from app.security.api_keys import issue_api_key, verify_api_key

    issued = issue_api_key(session, name="test", pepper="pepper-1")
    session.commit()

    assert issued.plaintext.startswith("enem_live_")
    assert issued.record.key_hash != issued.plaintext
    assert issued.plaintext not in issued.record.key_hash
    assert verify_api_key(session, issued.plaintext, "pepper-1") is not None
    # A different pepper must not validate the same plaintext.
    assert verify_api_key(session, issued.plaintext, "pepper-2") is None
    assert verify_api_key(session, "enem_live_wrong", "pepper-1") is None


def test_revoked_key_is_rejected(session):
    from datetime import datetime, timezone

    from app.security.api_keys import issue_api_key, verify_api_key

    issued = issue_api_key(session, name="revoked", pepper="pepper-1")
    issued.record.revoked_at = datetime.now(timezone.utc)
    session.commit()
    assert verify_api_key(session, issued.plaintext, "pepper-1") is None


# -- integration against the real official documents ----------------------


@pytest.mark.skipif(not PROVA.exists(), reason="official exam PDF not downloaded")
def test_real_booklet_extracts_every_question_completely():
    from importer.parsers.pdf_document import PdfDocumentParser

    parsed = PdfDocumentParser().parse(PROVA)
    questions = QuestionExtractor().extract(parsed)

    # 90 numbered questions, with 1-5 present twice (English and Spanish).
    assert len(questions) == 95
    assert all(q.has_full_alternatives for q in questions)
    assert {q.language for q in questions} == {"pt-BR", "en", "es"}
    assert len([q for q in questions if q.language == "en"]) == 5
    assert len([q for q in questions if q.language == "es"]) == 5
    assert parsed.pages_needing_ocr == []


@pytest.mark.skipif(not GABARITO.exists(), reason="official answer key PDF not downloaded")
def test_real_answer_key_separates_the_language_block():
    from importer.parsers.answer_key import AnswerKeyParser

    key = AnswerKeyParser().parse(GABARITO)

    assert len(key.entries) == 95
    assert key.dual_language_numbers == {1, 2, 3, 4, 5}
    # Published key: questions 2-5 differ between English and Spanish.
    assert [key.letter_for(n, "en") for n in range(1, 6)] == ["C", "A", "A", "A", "E"]
    assert [key.letter_for(n, "es") for n in range(1, 6)] == ["C", "D", "D", "D", "A"]
    assert key.letter_for(90) == "C"


@pytest.mark.skipif(not MARKED_GABARITO_2010.exists(), reason="marked official booklet not downloaded")
def test_2010_marked_official_booklet_yields_all_answers():
    from importer.parsers.answer_key import AnswerKeyParser

    key = AnswerKeyParser().parse(MARKED_GABARITO_2010)

    assert len(key.entries) == 90
    assert key.numbers == set(range(1, 91))
    assert [key.letter_for(number) for number in range(1, 5)] == ["A", "B", "A", "B"]


# -- undecodable text layers ----------------------------------------------


def test_intact_text_is_not_flagged_as_undecodable():
    """Accents, maths symbols and foreign languages must all pass untouched."""
    for text in (
        "A ação do coração é medida em BPM, segundo a razão √3 ≅ 1,7 e x² ≥ 0.",
        "What is the author's main point? ¿Cómo está el niño? α + β = ∞",
    ):
        assert not text_quality.is_undecodable(text), text[:40]


def test_glyph_ids_from_a_font_without_a_character_map_are_detected():
    """Identity-H subsets with no ToUnicode surface glyph ids as codepoints."""
    assert text_quality.is_undecodable("(Use √3 ൌ1,7\x03݁1,7\x03ඥ1,3 )")
    assert text_quality.is_undecodable("\x0f\x10\x0b\x0c\x04\x0b\x17 \x03 \x10\x0b\x03 no porto.")
    # Poppler reports the same failure as U+FFFD instead of bogus codepoints.
    assert text_quality.is_undecodable("� � � 1,7 � � 1,3 abcdefghij")


def test_one_lost_symbol_is_enough_to_hold_a_question():
    """2021, day 2: nobody can tell what is worth 3, or which frequency is greater."""
    long = "Nas condições apresentadas, qual é a capacidade volumétrica do reservatório, em litro? " * 4
    assert text_quality.is_undecodable(f"{long} Use 3 como aproximação para \x19.")
    assert text_quality.is_undecodable("f1 \x06 f2 e v1 = v2.")


def test_undecodable_statement_blocks_publication():
    """Unreadable text must never be published as though it were a statement."""
    result = QuestionValidator().validate(
        _candidate(statement="\x0f\x10\x0b\x0c\x04\x0b\x17 \x03 \x10\x0b\x03 \x16\x0cB\x16\x0c\x08")
    )
    assert not result.is_valid
    assert result.status == "needs_review"
    assert any(issue.code == "UNDECODABLE_STATEMENT" for issue in result.issues)


def test_undecodable_alternative_blocks_publication():
    result = QuestionValidator().validate(
        _candidate(alternative_texts=["a", "b", "\x0f\x10\x0b\x0c\x04\x0b\x17\x03\x10\x0b", "d", "e"])
    )
    assert not result.is_valid
    assert any(issue.code == "UNDECODABLE_ALTERNATIVE" for issue in result.issues)


def test_extractor_warns_when_the_text_layer_is_undecodable():
    question = _extract(
        [
            block("QUESTÃO 21", y=0),
            block("\x0f\x10\x0b\x0c\x04\x0b\x17\x03\x10\x0b\x03\x16\x0cB\x16\x0c\x08\x0b\x03", y=10),
            block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", y=20),
        ]
    )[0]
    assert any("undecodable" in w for w in question.parse_warnings)


def test_shared_text_header_is_not_glued_to_the_last_alternative():
    """ "Texto para as questões 117 e 118" introduces the *next* block.

    Printed after the previous question's alternatives, it was being appended to
    that question's E - which also made the same question hash differently per
    booklet colour, since the numbers it names change with the colour.
    """
    question = _extract(
        [
            block("QUESTÃO 116", y=0),
            block("Enunciado suficientemente longo para validar corretamente.", y=10),
            block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", y=20),
            block("Texto para as questões 117 e 118", y=30),
            block("Canção do exílio, de Gonçalves Dias.", y=40),
        ]
    )[0]

    assert question.alternatives[4].text == "cinco."


# -- image rendering ------------------------------------------------------


def _pdf_with_cmyk_image(path: Path) -> None:
    """A page carrying one CMYK image, the case that renders with wrong colours."""
    pixmap = pymupdf.Pixmap(pymupdf.csCMYK, pymupdf.IRect(0, 0, 80, 60), False)
    pixmap.set_rect(pixmap.irect, (0, 255, 255, 0))
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_image(pymupdf.Rect(50, 50, 250, 200), pixmap=pixmap)
    doc.save(path)
    doc.close()


def test_cmyk_image_is_rendered_to_rgb_and_marked_as_derived(tmp_path):
    """Served verbatim, a CMYK JPEG shows the wrong colours in every browser."""
    pdf = tmp_path / "cmyk.pdf"
    _pdf_with_cmyk_image(pdf)

    parsed = PdfDocumentParser().parse(pdf)
    assert len(parsed.images) == 1
    image = parsed.images[0]

    assert image.ext == "png"
    assert image.data.startswith(b"\x89PNG")
    # The reason is recorded so a derived image is never taken for the original.
    assert image.rendered_reason is not None
    assert "colorspace" in image.rendered_reason


def test_image_identity_is_stable_across_runs(tmp_path):
    """The hash is taken from the embedded stream, before any re-rendering.

    Asset identity drives deduplication, the template-furniture filter and the
    stale-asset cleanup on re-import, so it must not depend on how the image is
    later encoded for delivery.
    """
    pdf = tmp_path / "cmyk.pdf"
    _pdf_with_cmyk_image(pdf)

    first = PdfDocumentParser().parse(pdf).images[0]
    second = PdfDocumentParser().parse(pdf).images[0]

    assert first.sha256 == second.sha256
    assert len(first.sha256) == 64


def test_untouched_image_keeps_its_original_bytes(tmp_path):
    """An RGB PNG needs no interpretation, so it is stored byte-for-byte."""
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 80, 60), False)
    pixmap.set_rect(pixmap.irect, (10, 120, 200))
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_image(pymupdf.Rect(50, 50, 250, 200), pixmap=pixmap)
    pdf = tmp_path / "rgb.pdf"
    doc.save(pdf)
    doc.close()

    image = PdfDocumentParser().parse(pdf).images[0]
    assert image.rendered_reason is None
    assert hashlib.sha256(image.data).hexdigest() == image.sha256


# -- accessibility booklets -----------------------------------------------


def _year_payload(booklets: list[dict]) -> dict:
    return {
        "year": 2017,
        "source_page_url": "https://example.invalid/2017",
        "applications": [{"slug": "regular", "label": "Regular", "booklets": booklets}],
    }


def _booklet(stable_key: str, prova: str, *, day: int = 1) -> dict:
    return {
        "stable_key": stable_key,
        "day": day,
        "files": [
            {"kind": "prova", "url": f"https://download.inep.gov.br/{prova}"},
            {"kind": "gabarito", "url": "https://download.inep.gov.br/gab.pdf"},
        ],
    }


def test_accessibility_booklet_is_skipped_when_a_standard_one_covers_the_day():
    """A ledor booklet restates the same questions in a different layout.

    The layout shifts the extracted text enough that the content hash changes,
    so importing both stores every question twice instead of recording a second
    occurrence.
    """
    targets = targets_from_year_payload(
        _year_payload(
            [
                _booklet("ENEM-2017-REGULAR-D1-CD1", "cad1.pdf"),
                _booklet("ENEM-2017-REGULAR-D1-CD1", "cad1_ledor.pdf"),
            ]
        )
    )

    assert [t.stable_key for t in targets] == ["ENEM-2017-REGULAR-D1-CD1"]


def test_accessibility_booklet_is_kept_when_nothing_else_covers_the_day():
    """Dropping redundancy must never cost coverage."""
    targets = targets_from_year_payload(
        _year_payload([_booklet("ENEM-2017-REGULAR-D2-CD5", "cad5_ampliada.pdf", day=2)])
    )

    assert len(targets) == 1
    assert targets[0].is_accessible


def test_malformed_catalogue_url_is_repaired():
    """INEP publishes one link as "http//download..." - no colon.

    Resolved against the page base that becomes "http://http//download...",
    whose host is the literal string "http", so the booklet never downloads.
    """
    targets = targets_from_year_payload(
        {
            "year": 2017,
            "applications": [
                {
                    "slug": "reaplicacao_ppl",
                    "booklets": [
                        {
                            "stable_key": "ENEM-2017-PPL-D1-CD3",
                            "day": 1,
                            "files": [
                                {
                                    "kind": "prova",
                                    "url": "http://http//download.inep.gov.br/prova.pdf",
                                }
                            ],
                        }
                    ],
                }
            ],
        }
    )

    assert targets[0].prova_url == "https://download.inep.gov.br/prova.pdf"


def test_a_correct_url_is_left_alone():
    targets = targets_from_year_payload(_year_payload([_booklet("ENEM-2017-REGULAR-D1-CD1", "cad1.pdf")]))
    assert targets[0].prova_url == "https://download.inep.gov.br/cad1.pdf"


@pytest.mark.parametrize(
    "url",
    [
        "https://mirror.example/x.pdf",
        "https://download.inep.gov.br.mirror.example/x.pdf",
        "https://download.inep.gov.br@mirror.example/x.pdf",
        # urllib reads the official host in this one; requests would go to the other.
        "https://mirror.example\\@download.inep.gov.br/x.pdf",
        "http://download.inep.gov.br:8080/x.pdf",
    ],
)
def test_a_link_outside_the_official_site_is_refused(url):
    """What a changed catalogue points to would be stored as an official document."""
    for file in (0, 1):  # the exam, then its answer key
        booklet = _booklet("ENEM-2017-REGULAR-D1-CD1", "cad1.pdf")
        booklet["files"][file]["url"] = url

        with pytest.raises(ValueError, match="official INEP host"):
            targets_from_year_payload(_year_payload([booklet]))


def test_area_is_read_from_the_question_marker_in_digital_booklets():
    """ENEM Digital names the area on the marker line, not in a heading.

    "Questão 01 - Linguagens, Códigos e suas Tecnologias" is mixed case and is
    the marker itself, so the all-caps heading rule never fires and the whole
    2020/2021 digital editions came out unclassified.
    """
    questions = _extract(
        [
            block("Questão 01 - Linguagens, Códigos e suas Tecnologias", y=0),
            block("Enunciado suficientemente longo para validar corretamente.", y=10),
            block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", y=20),
            block("Questão 46 - Ciências Humanas e suas Tecnologias", y=30),
            block("Outro enunciado suficientemente longo para validar.", y=40),
            block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", y=50),
        ]
    )

    assert [q.area_slug for q in questions] == ["linguagens", "ciencias-humanas"]


def test_printed_booklet_heading_still_wins_when_the_marker_is_bare():
    questions = _extract(
        [
            block("CIÊNCIAS DA NATUREZA E SUAS TECNOLOGIAS", y=0),
            block("QUESTÃO 46", y=10),
            block("Enunciado suficientemente longo para validar corretamente.", y=20),
            block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", y=30),
        ]
    )

    assert questions[0].area_slug == "ciencias-natureza"


# -- 1998-2008: single-day editions with a different layout ----------------


def test_legacy_parenthesised_alternatives_are_read():
    """1998-2005 write "(A) texto", not "A<tab>texto"."""
    question = _extract(
        [
            block("QUESTÃO 07", y=0),
            block("Enunciado suficientemente longo para validar corretamente.", y=10),
            block(
                "(A) 0,32 minuto.\n(B) 0,67 minuto.\n(C) 1,60 minuto.\n(D) 2,68 minutos.\n(E) 3,35 minutos.",
                y=20,
            ),
        ]
    )[0]

    assert [a.letter for a in question.alternatives] == ["A", "B", "C", "D", "E"]
    assert question.alternatives[0].text == "0,32 minuto."


def test_bare_number_is_a_marker_only_when_the_booklet_prints_no_other():
    """Those editions number questions with a lone digit and no "QUESTÃO"."""
    questions = _extract(
        [
            block("1", y=0),
            block("Primeiro enunciado, suficientemente longo para validar.", y=10),
            block("(A) um.\n(B) dois.\n(C) tres.\n(D) quatro.\n(E) cinco.", y=20),
            block("2", y=30),
            block("Segundo enunciado, suficientemente longo para validar.", y=40),
            block("(A) um.\n(B) dois.\n(C) tres.\n(D) quatro.\n(E) cinco.", y=50),
        ]
    )

    assert [q.number for q in questions] == [1, 2]


def test_page_numbers_cannot_hijack_the_legacy_sequence():
    """A lone number out of sequence is furniture, not a question.

    The running page number is also a lone small number, so only a strictly
    consecutive value is accepted. Relaxing this measurably lost questions.
    """
    questions = _extract(
        [
            block("1", y=0),
            block("Primeiro enunciado, suficientemente longo para validar.", y=10),
            block("14", y=15),  # page number in the footer
            block("(A) um.\n(B) dois.\n(C) tres.\n(D) quatro.\n(E) cinco.", y=20),
            block("2", y=30),
            block("Segundo enunciado, suficientemente longo para validar.", y=40),
            block("(A) um.\n(B) dois.\n(C) tres.\n(D) quatro.\n(E) cinco.", y=50),
        ]
    )

    assert [q.number for q in questions] == [1, 2]


def test_modern_booklets_ignore_bare_numbers_entirely():
    """A booklet that prints "QUESTÃO N" must never fall back to lone digits."""
    questions = _extract(
        [
            block("QUESTÃO 01", y=0),
            block("Enunciado suficientemente longo para validar corretamente.", y=10),
            block("2", y=15),  # page number, mid-question
            block("A\tum.\nB\tdois.\nC\ttres.\nD\tquatro.\nE\tcinco.", y=20),
        ]
    )

    assert [q.number for q in questions] == [1]


def test_doubled_alternative_labels_keep_the_text_not_the_empty_twin():
    """2022/2023 draw each label twice: "A" alone, then "A <texto>".

    Taking the first occurrence kept the empty one, and the figure pairing then
    filled all five with diagrams - turning 679 ordinary text questions into
    questions whose alternatives were all images.
    """
    question = _extract(
        [
            block("QUESTÃO 02", y=0),
            block("Enunciado suficientemente longo para validar corretamente.", y=10),
            block(
                "A\t\nA\t primeira opção.\nB\t\nB\t segunda opção.\nC\t\nC\t terceira opção.\n"
                "D\t\nD\t quarta opção.\nE\t\nE\t quinta opção.",
                y=20,
            ),
        ]
    )[0]

    assert [a.letter for a in question.alternatives] == list("ABCDE")
    assert question.alternatives[0].text == "primeira opção."
    assert question.alternatives[4].text == "quinta opção."
    # A systematic rendering quirk is not an ambiguity, so nothing is flagged
    # for human review over it.
    assert question.parse_warnings == []


def test_prose_opening_with_a_loses_to_the_real_alternative_block():
    """Comic-strip text such as "A HIGH WALL WITH NO" is not alternative A."""
    question = _extract(
        [
            block("QUESTÃO 03", y=0),
            block("Enunciado suficientemente longo para validar corretamente.", y=10),
            block("A HIGH WALL WITH NO", y=15),
            block(
                "A\t\nA\t revolta com a falta de sorte.\nB\t\nB\t gosto pela leitura.\n"
                "C\t\nC\t receio pelo futuro.\nD\t\nD\t entusiasmo com livros.\n"
                "E\t\nE\t rejeição ao novo tipo.",
                y=20,
            ),
        ]
    )[0]

    assert question.alternatives[0].text == "revolta com a falta de sorte."
    # The prose is returned to the statement rather than discarded.
    assert "HIGH WALL" in question.statement


def test_superseded_question_rows_are_removed_on_reimport(clean_db):
    """Improving the extractor must not leave the previous question behind.

    Identity is the content hash, so a better extraction inserts a *new* row
    rather than updating the old one. Without cleanup both survive: after the
    doubled-label fix the 2022 booklets held four questions on the same number,
    two correct and two ghosts whose alternatives were all empty.
    """
    from app.core.storage import LocalStorage
    from app.models.entities import Exam, ExamBooklet, Question, QuestionOccurrence
    from importer.pipeline import ImportPipeline

    db = clean_db
    exam = Exam(year=2024, application="regular")
    db.add(exam)
    db.flush()
    booklet = ExamBooklet(exam_id=exam.id, day=1, stable_key="ENEM-2024-T-D1-CD1-AZUL")
    db.add(booklet)
    db.flush()

    kept = ExtractedQuestion(
        number=1,
        language="pt-BR",
        statement="Enunciado correto, suficientemente longo para validar.",
        alternatives=[ExtractedAlternative(letter=letter, text=letter) for letter in "ABCDE"],
        raw_text="",
        page_start=1,
        page_end=1,
        column=0,
        y_start=0.0,
        y_end=10.0,
    )
    for content_hash, in_booklet in ((kept.content_hash(2024), True), ("stale-hash", True)):
        question = Question(year=2024, application="regular", content_hash=content_hash, language="pt-BR")
        db.add(question)
        db.flush()
        if in_booklet:
            db.add(QuestionOccurrence(question_id=question.id, booklet_id=booklet.id, number=1))
    db.flush()

    pipeline = ImportPipeline(db, storage=LocalStorage(Path("data/assets"), "/assets"))
    stats = ImportStats(booklet=booklet.stable_key)
    pipeline._drop_superseded_questions(booklet=booklet, extracted=[kept], year=2024, stats=stats)
    db.flush()

    remaining = {q.content_hash for q in db.query(Question).all()}
    assert remaining == {kept.content_hash(2024)}
    assert stats.questions_superseded == 1


def test_a_question_shared_with_another_booklet_only_loses_the_occurrence(clean_db):
    """The same question appears in every colour; cleanup must not delete it."""
    from app.core.storage import LocalStorage
    from app.models.entities import Exam, ExamBooklet, Question, QuestionOccurrence
    from importer.pipeline import ImportPipeline

    db = clean_db
    exam = Exam(year=2024, application="regular")
    db.add(exam)
    db.flush()
    azul = ExamBooklet(exam_id=exam.id, day=1, stable_key="ENEM-2024-T-D1-CD1-AZUL")
    amarelo = ExamBooklet(exam_id=exam.id, day=1, stable_key="ENEM-2024-T-D1-CD2-AMARELO")
    db.add_all([azul, amarelo])
    db.flush()

    shared = Question(year=2024, application="regular", content_hash="shared-hash", language="pt-BR")
    db.add(shared)
    db.flush()
    db.add(QuestionOccurrence(question_id=shared.id, booklet_id=azul.id, number=1))
    db.add(QuestionOccurrence(question_id=shared.id, booklet_id=amarelo.id, number=9))
    db.flush()

    pipeline = ImportPipeline(db, storage=LocalStorage(Path("data/assets"), "/assets"))
    pipeline._drop_superseded_questions(
        booklet=azul, extracted=[], year=2024, stats=ImportStats(booklet=azul.stable_key)
    )
    db.flush()

    assert db.query(Question).count() == 1
    assert db.query(QuestionOccurrence).count() == 1
