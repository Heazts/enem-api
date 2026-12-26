"""Curated corrections to answer-key links the INEP page publishes wrongly.

All URLs and files here are synthetic; nothing is downloaded.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.core.storage import LocalStorage
from app.models.entities import Source, SourceDocument
from importer.catalog import load_errata, load_year, targets_from_year_payload
from importer.pipeline import BookletTarget, DocumentHashMismatch, ImportPipeline

WRONG = "https://download.inep.gov.br/educacao_basica/enem/gabaritos/2018/GAB_DIA_2_AMARELO.pdf"
RIGHT = "https://download.inep.gov.br/educacao_basica/enem/gabaritos/2018/GAB_DIA_2_CINZA.pdf"
KEY = "ENEM-2018-REGULAR-D2-CD6-CINZA"


def _payload(gabarito_url: str = WRONG) -> dict:
    return {
        "year": 2018,
        "source_page_url": "https://example.invalid/2018",
        "applications": [
            {
                "slug": "regular",
                "booklets": [
                    {
                        "stable_key": KEY,
                        "day": 2,
                        "files": [
                            {"kind": "prova", "url": "https://download.inep.gov.br/x/2018_D2_CD6.pdf"},
                            {"kind": "gabarito", "url": gabarito_url},
                        ],
                    }
                ],
            }
        ],
    }


def _erratum(**overrides) -> dict:
    entry = {
        "year": 2018,
        "stable_key": KEY,
        "kind": "gabarito",
        "published_url": WRONG,
        "corrected_url": RIGHT,
        "sha256": "a" * 64,
        "reason": "The page links the yellow key under the grey booklet.",
        "evidence": {"method": "cross-colour agreement", "agreements": 10, "disagreements": 0},
    }
    entry.update(overrides)
    return entry


def _write_errata(directory: Path, *entries: dict) -> Path:
    (directory / "errata.json").write_text(json.dumps({"entries": list(entries)}), encoding="utf-8")
    return directory


def test_erratum_replaces_the_wrong_link_and_pins_its_hash():
    (target,) = targets_from_year_payload(_payload(), errata=[_erratum()])

    assert target.gabarito_url == RIGHT
    assert target.gabarito_sha256 == "a" * 64
    assert target.gabarito_erratum["published_url"] == WRONG
    assert target.gabarito_erratum["evidence"]["disagreements"] == 0


def test_erratum_is_ignored_once_the_page_links_something_else():
    fixed_by_inep = "https://download.inep.gov.br/educacao_basica/enem/gabaritos/2018/NEW.pdf"

    (target,) = targets_from_year_payload(_payload(fixed_by_inep), errata=[_erratum()])

    assert target.gabarito_url == fixed_by_inep
    assert target.gabarito_sha256 is None
    assert target.gabarito_erratum is None


def test_load_year_applies_errata_from_the_metadata_directory(tmp_path):
    (tmp_path / "2018.json").write_text(json.dumps(_payload()), encoding="utf-8")
    _write_errata(tmp_path, _erratum(), _erratum(year=2017, stable_key="OTHER"))

    (target,) = load_year(2018, metadata_dir=tmp_path)

    assert target.gabarito_url == RIGHT


def test_errata_file_is_not_mistaken_for_a_year(tmp_path):
    from importer.catalog import available_years

    _write_errata(tmp_path, _erratum())
    (tmp_path / "2018.json").write_text(json.dumps(_payload()), encoding="utf-8")

    assert available_years(tmp_path) == [2018]


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"corrected_url": "https://mirror.example/GAB.pdf"}, "official INEP host"),
        ({"corrected_url": "https://mirror.example\\@download.inep.gov.br/GAB.pdf"}, "official INEP host"),
        ({"sha256": "not-a-hash"}, "sha256"),
        ({"evidence": None}, "evidence"),
        ({"kind": "prova"}, "only gabarito"),
    ],
)
def test_unverifiable_errata_are_rejected(tmp_path, override, message):
    _write_errata(tmp_path, _erratum(**override))

    with pytest.raises(ValueError, match=message):
        load_errata(tmp_path)


def test_the_real_errata_file_is_valid():
    entries = load_errata()

    assert entries, "data/metadata/errata.json should list the known corrections"
    assert all(entry["evidence"]["disagreements"] == 0 for entry in entries)


# -- pipeline ------------------------------------------------------------------


def _target(tmp_path: Path, content: bytes) -> BookletTarget:
    path = tmp_path / "gabarito.pdf"
    path.write_bytes(content)
    return BookletTarget(
        year=2018,
        application="regular",
        application_label=None,
        day=2,
        booklet_number=6,
        color="cinza",
        label=None,
        stable_key=KEY,
        gabarito_url=RIGHT,
        gabarito_path=path,
    )


def _pipeline(db):
    source = Source(organization="INEP", slug="inep-errata-test", is_official=True)
    db.add(source)
    db.flush()
    return ImportPipeline(db, storage=LocalStorage(Path("data/assets"), "/assets")), source


def test_a_pinned_key_with_another_hash_is_refused(clean_db, tmp_path):
    pipeline, _ = _pipeline(clean_db)
    target = _target(tmp_path, b"not the verified file")

    with pytest.raises(DocumentHashMismatch):
        pipeline.read_document(
            url=target.gabarito_url,
            local_path=target.gabarito_path,
            kind="gabarito",
            target=target,
            expected_sha256="a" * 64,
        )


def test_a_pinned_key_is_registered_with_its_erratum(clean_db, tmp_path):
    pipeline, source = _pipeline(clean_db)
    content = b"the verified grey key"
    target = _target(tmp_path, content)
    erratum = {"published_url": WRONG, "corrected_url": RIGHT, "reason": "wrong colour"}

    file = pipeline.read_document(
        url=target.gabarito_url,
        local_path=target.gabarito_path,
        kind="gabarito",
        target=target,
        expected_sha256=hashlib.sha256(content).hexdigest(),
    )
    document = pipeline.register_document(
        file, source=source, url=target.gabarito_url, kind="gabarito", target=target, erratum=erratum
    )

    assert document.erratum == erratum
    assert clean_db.get(SourceDocument, document.id).url == RIGHT


# -- API -------------------------------------------------------------------------


def test_answer_says_when_its_key_came_from_an_erratum(client, seeded, clean_db):
    seeded["document"].erratum = {"published_url": WRONG, "corrected_url": RIGHT, "reason": "wrong colour"}
    clean_db.commit()
    question = seeded["questions"][2]

    body = client.get(f"/api/v1/questions/{question.id}", params={"include_answer": "true"}).json()["data"]

    assert body["correct_answer"] == "B"
    assert body["answer_source_erratum"] == {"published_url": WRONG, "corrected_url": RIGHT, "reason": "wrong colour"}


def test_answer_from_the_page_link_has_no_erratum(client, seeded):
    question = seeded["questions"][2]

    body = client.get(f"/api/v1/questions/{question.id}", params={"include_answer": "true"}).json()["data"]

    assert body["answer_source_erratum"] is None


# -- one key table shared by several colours (2009) ---------------------------------


def _colour_table(tmp_path: Path) -> Path:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    columns = [("Amarelo", 36), ("Cinza", 206), ("Azul", 353), ("Rosa", 482)]
    for name, x in columns:
        page.insert_text((x, 40), name, fontsize=8)
        page.insert_text((x + 55, 40), f"Gab_{name}", fontsize=8)
    letters = {"Amarelo": "EC", "Cinza": "CE", "Azul": "CE", "Rosa": "CC"}
    for row, number in enumerate((177, 178)):
        for name, x in columns:
            page.insert_text((x + 10, 60 + row * 14), str(number), fontsize=8)
            page.insert_text((x + 80, 60 + row * 14), letters[name][row], fontsize=8)
    page.insert_text((36, 88), "179", fontsize=8)
    page.insert_text((116, 88), "Anulada", fontsize=8)
    path = tmp_path / "gabarito_dia2.pdf"
    doc.save(path)
    return path


def test_shared_key_table_is_read_by_the_booklet_colour(tmp_path):
    from importer.parsers.answer_key import AnswerKeyParser

    path = _colour_table(tmp_path)
    parser = AnswerKeyParser()

    assert parser.parse(path, colour="amarelo").letter_for(177) == "E"
    assert parser.parse(path, colour="cinza").letter_for(177) == "C"
    assert parser.parse(path, colour="Rosa").letter_for(178) == "C"
    amarelo = parser.parse(path, colour="amarelo")
    assert [e.number for e in amarelo.entries if e.cancelled] == [179]
    assert parser.parse(path, colour="cinza").letter_for(179) is None


def test_shared_key_table_without_a_known_colour_yields_nothing(tmp_path):
    from importer.parsers.answer_key import AnswerKeyParser

    path = _colour_table(tmp_path)

    assert AnswerKeyParser().parse(path).entries == []
    assert AnswerKeyParser().parse(path, colour="branco").entries == []
