"""Text recovery from fonts without a character map, and its safety nets.

Unit tests run on synthetic data. The integration test runs against a real INEP
booklet whose fonts carry no ToUnicode map when it has been downloaded, and is
skipped otherwise.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from importer import text_quality
from importer.glyph_recovery import (
    FontGlyphs,
    glyph_name_to_text,
    load_reference,
    normalize_family,
    plausibility_problem,
)

UNRECOVERABLE_2021 = sorted(Path("data/raw/2021").glob("**/prova/2021_PV_impresso_D1_CD1.pdf"))


# -- font naming ------------------------------------------------------------


def test_family_names_are_normalised_across_pdf_spellings():
    assert normalize_family("ABCDEF+ArialMT,Bold") == "Arial-BoldMT"
    assert normalize_family("ArialMT-Identity-H") == "ArialMT"
    assert normalize_family("Arial") == "ArialMT"
    assert normalize_family("XYZABC+TimesNewRomanPSMT") == "TimesNewRomanPSMT"
    assert normalize_family(None) == ""


def test_standard_glyph_names_map_to_their_characters():
    assert glyph_name_to_text("a") == "a"
    assert glyph_name_to_text("ccedilla") == "ç"
    assert glyph_name_to_text("atilde") == "ã"
    assert glyph_name_to_text("uni00E9") == "é"


def test_ligatures_are_decomposed():
    assert glyph_name_to_text("fi") == "fi"
    assert glyph_name_to_text("uniFB01") == "fi"


def test_names_that_are_not_characters_yield_nothing():
    # Private Use Area values come from symbol encodings, not from text.
    assert glyph_name_to_text("uniF041") is None
    assert glyph_name_to_text(".notdef") is None
    # A numbered name says where the glyph came from, not what it is.
    assert glyph_name_to_text("g68") is None


# -- glyph resolution -------------------------------------------------------

REFERENCE = {"ArialMT": {3: " ", 36: "A", 68: "a", 192: "ﬁ"}}


def test_numbered_glyph_resolves_through_the_reference_table():
    font = FontGlyphs(xref=1, family="ArialMT", names=[".notdef", "g68", "g3", "g192", "eacute"])

    assert font.text_for(1, REFERENCE) == "a"
    assert font.text_for(2, REFERENCE) == " "
    assert font.text_for(3, REFERENCE) == "fi"
    # A standard name needs no table.
    assert font.text_for(4, REFERENCE) == "é"


def test_unknown_original_glyph_stays_unresolved():
    font = FontGlyphs(xref=1, family="ArialMT", names=[".notdef", "g999"])

    assert font.text_for(1, REFERENCE) is None
    assert font.text_for(7, REFERENCE) is None  # outside the font


def test_a_family_without_a_table_is_never_guessed():
    font = FontGlyphs(xref=1, family="SymbolMT", names=[".notdef", "g68"])

    assert font.text_for(1, REFERENCE) is None


def test_cid_keyed_font_accepts_only_cids_it_contains():
    font = FontGlyphs(xref=1, family="ArialMT", names=[], cid_keyed=True, cids=frozenset({36, 68}))

    assert font.text_for(68, REFERENCE) == "a"
    assert font.text_for(3, REFERENCE) is None  # in the table, but not in this font


def test_reference_table_holds_only_printable_characters():
    reference = load_reference()
    assert reference, "importer/data/glyph_reference.json must ship with the code"
    assert reference["ArialMT"][36] == "A"
    assert reference["ArialMT"][68] == "a"
    for family, table in reference.items():
        for gid, text in table.items():
            for ch in text:
                code = ord(ch)
                assert not (code < 0x20 or 0x7F <= code <= 0x9F), (family, gid)
                assert not 0xE000 <= code <= 0xF8FF, (family, gid)


# -- plausibility gate ------------------------------------------------------


def test_portuguese_prose_is_plausible():
    text = (
        "A associação entre o texto verbal e as imagens da garrafa e do cão configura recurso "
        "expressivo que busca sensibilizar o público em relação ao abandono de animais domésticos. "
    ) * 3
    assert plausibility_problem(text) is None


def test_a_wrongly_numbered_font_is_rejected():
    """A subset renumbered after the fact decodes to consonant soup."""
    text = "Bxtrgk mnplw qrstv zxcvb nmlkj hgfds trwqp lkjhg fdsaz xcvbn " * 5
    assert "vowel ratio" in plausibility_problem(text)


def test_short_or_symbolic_runs_are_not_judged():
    assert plausibility_problem("xyz") is None
    assert plausibility_problem("1 + 2 = 3; 4 × 5 = 20; " * 20) is None


# -- shifted text detection -------------------------------------------------


def test_caesar_shifted_text_is_flagged_as_undecodable():
    """Mac standard glyph order read as ASCII shifts every letter by 29."""
    shifted = "DSUHVHQWD DOWRV WHRUHV GH ¿EUDV SURWHLFDV LQVRO~YHLV HP iJXD FHOXORVH " * 2
    assert text_quality.looks_shifted(shifted)
    assert text_quality.is_undecodable(shifted)
    assert "shifted" in text_quality.describe(shifted)


def test_ordinary_text_is_not_flagged_as_shifted():
    text = "A figura mostra como é a emissão de radiação eletromagnética para cinco tipos de lâmpada."
    assert not text_quality.looks_shifted(text)
    assert not text_quality.looks_shifted("MMC MDC")  # too short to judge


# -- real booklet -----------------------------------------------------------


@pytest.mark.skipif(not UNRECOVERABLE_2021, reason="2021 booklet not downloaded")
def test_booklet_without_character_maps_is_read_back_completely():
    from importer.extractors.question_extractor import QuestionExtractor
    from importer.parsers.pdf_document import PdfDocumentParser

    path = UNRECOVERABLE_2021[0]
    extractor = QuestionExtractor(attach_images=False)

    def undecodable(questions) -> int:
        return sum(
            1
            for q in questions
            if text_quality.is_undecodable(q.statement)
            or any(text_quality.is_undecodable(a.text) for a in q.alternatives)
        )

    without = extractor.extract(PdfDocumentParser(glyph_recovery=False).parse(path, extract_images=False))
    parsed = PdfDocumentParser().parse(path, extract_images=False)
    recovered = extractor.extract(parsed)

    assert undecodable(without) > 50  # the file really is unreadable as-is
    assert len(recovered) == 95
    assert undecodable(recovered) == 0
    assert parsed.text_was_recovered
    assert all(q.text_recovered for q in recovered)
    assert all(q.has_full_alternatives for q in recovered)
