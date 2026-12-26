"""An import must not lose what is stored, whatever the site or a new extractor gives."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pymupdf
import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlalchemy import func, select

from app.core.storage import LocalStorage
from app.models.entities import (
    AnswerKey,
    ImportIssue,
    ImportJob,
    Question,
    QuestionAlias,
    QuestionAsset,
    QuestionOccurrence,
    QuestionVersion,
    SourceDocument,
)
from importer.http_client import (
    DownloadError,
    FetchResult,
    OfficialHttpClient,
    _signed_by_known_root,
    build_trust_bundle,
)
from importer.pipeline import BookletTarget, ImportPipeline

LINES = ["LINGUAGENS, CÓDIGOS E SUAS TECNOLOGIAS"]


def _booklet(path: Path, texts: list[str], *, figure: bool = False) -> None:
    doc = pymupdf.open()
    for number, text in enumerate(texts, start=1):
        page = doc.new_page(width=595, height=842)
        lines = [*(LINES if number == 1 else []), f"QUESTÃO {number:02d}", text]
        lines += [f"{letter}    alternativa {letter} da questão {number}." for letter in "ABCDE"]
        for row, line in enumerate(lines):
            page.insert_text((40, 80 + 22 * row), line, fontsize=9)
        if figure and number == 1:
            pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
            pixmap.clear_with(120)
            page.insert_image(pymupdf.Rect(40, 400, 140, 500), pixmap=pixmap)
    doc.save(path)
    doc.close()


def _key(path: Path, letters: list[str]) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    for row, letter in enumerate(letters):
        page.insert_text((40, 80 + 14 * row), f"{row + 1} {letter}")
    doc.save(path)
    doc.close()


TEXTS = [f"Enunciado sintético de número {n}, com texto suficiente para ser lido." for n in (1, 2, 3)]


class Site:
    """One synthetic booklet and its key, and an import of them."""

    def __init__(self, db, folder: Path) -> None:
        self.db, self.folder = db, folder
        self.exam, self.key = folder / "prova.pdf", folder / "gabarito.pdf"
        _booklet(self.exam, TEXTS)
        _key(self.key, ["A", "B", "C"])

    def run(self):
        target = BookletTarget(
            year=2015,
            application="regular",
            application_label=None,
            day=1,
            booklet_number=1,
            color="azul",
            label=None,
            stable_key="ENEM-2015-REGULAR-D1-CD1-AZUL",
            prova_url="https://download.inep.gov.br/prova.pdf",
            prova_path=self.exam,
            gabarito_url="https://download.inep.gov.br/gabarito.pdf",
            gabarito_path=self.key,
        )
        storage = LocalStorage(self.folder / "assets", "/assets")
        try:
            return ImportPipeline(self.db, storage=storage).import_booklet(target)
        finally:
            self.db.expire_all()

    def question(self, number: int) -> Question:
        return self.db.scalar(
            select(Question).join(QuestionOccurrence).where(QuestionOccurrence.number == number).limit(1)
        )

    def count(self, model) -> int:
        return self.db.scalar(select(func.count()).select_from(model))


@pytest.fixture
def site(clean_db, tmp_path) -> Site:
    site = Site(clean_db, tmp_path)
    stats = site.run()
    assert (stats.questions_created, stats.answers_linked, stats.published) == (3, 3, 3), stats.errors
    return site


def test_a_file_without_questions_does_not_empty_the_booklet(site):
    pymupdf_doc = pymupdf.open()
    pymupdf_doc.new_page()
    pymupdf_doc.save(site.folder / "blank.pdf")
    site.exam = site.folder / "blank.pdf"

    with pytest.raises(RuntimeError, match="no readable question"):
        site.run()

    assert site.count(Question) == 3
    assert site.count(QuestionOccurrence) == 3


def test_a_failed_import_leaves_its_job_and_reason(site):
    site.exam = site.folder / "missing.pdf"

    with pytest.raises(RuntimeError, match="unavailable"):
        site.run()

    failed = select(ImportJob.id).where(ImportJob.status == "failed")
    issues = site.db.scalars(select(ImportIssue.message).where(ImportIssue.job_id.in_(failed)))
    assert any("unavailable" in message for message in issues)


def test_a_question_that_reads_better_keeps_its_id_and_history(site):
    old = site.question(2)
    old_id = old.id
    site.db.add(QuestionVersion(question_id=old.id, version=1, snapshot={}, change_reason="x", changed_by="y"))
    site.db.commit()
    _booklet(site.exam, [TEXTS[0], TEXTS[1] + " Agora completo.", TEXTS[2]])

    assert site.run().questions_superseded == 1

    new = site.question(2)
    assert new.id != old_id
    assert site.count(Question) == 3
    assert site.db.get(QuestionAlias, old_id).question_id == new.id
    assert site.db.scalar(select(QuestionVersion.question_id)) == new.id


@pytest.mark.parametrize("reads_differently", [False, True])
@pytest.mark.parametrize(("decision", "status"), [("approved", "published"), ("rejected", "rejected")])
def test_importing_again_keeps_what_a_reviewer_settled(site, decision, status, reads_differently):
    question = site.question(2)
    question.review_status, question.status = decision, status
    question.statement_plain_text = "Enunciado corrigido por uma pessoa."
    site.db.scalar(select(AnswerKey).where(AnswerKey.question_id == question.id)).letter = "D"
    site.db.commit()
    question_id = question.id
    if reads_differently:
        _booklet(site.exam, [TEXTS[0], TEXTS[1] + " Outra leitura.", TEXTS[2]])

    site.run()

    question = site.question(2)
    assert question.id == question_id
    assert question.statement_plain_text == "Enunciado corrigido por uma pessoa."
    assert (question.review_status, question.status) == (decision, status)
    assert site.db.scalar(select(AnswerKey.letter).where(AnswerKey.question_id == question_id)) == "D"
    assert site.count(Question) == 3


def test_a_question_the_key_no_longer_annuls_is_valid_again(site):
    """2009, question 102: its key was once read as if it annulled it."""
    question = site.question(2)
    question.cancelled, question.status = True, "needs_review"
    question.cancelled_source_document_id = site.db.scalar(select(SourceDocument.id))
    site.db.commit()

    site.run()

    question = site.question(2)
    assert (question.cancelled, question.cancelled_source_document_id, question.status) == (False, None, "published")


def test_a_lost_picture_is_stored_again(site):
    _booklet(site.exam, TEXTS, figure=True)
    site.run()
    asset = site.db.scalar(select(QuestionAsset))
    path = site.folder / "assets" / asset.storage_key
    path.unlink()

    site.run()

    assert path.is_file()


def test_paths_are_stored_the_same_way_on_every_system(site):
    assert all("\\" not in path for path in site.db.scalars(select(SourceDocument.local_path)))
    moved = site.folder / "moved.pdf"
    site.exam.rename(moved)
    site.exam = moved
    site.run()

    assert moved.as_posix() in set(site.db.scalars(select(SourceDocument.local_path)))


# -- downloads ---------------------------------------------------------------


def _client(tmp_path, monkeypatch, content: bytes) -> OfficialHttpClient:
    client = OfficialHttpClient(cache_dir=tmp_path, max_retries=2, backoff=0, delay_between_requests=0)
    result = FetchResult("https://x/p.pdf", content, 200, "text/html", "0" * 64, len(content))
    monkeypatch.setattr(client, "fetch", lambda url, referer=None: result)
    return client


def test_a_page_is_not_saved_as_an_exam(tmp_path, monkeypatch):
    destination = tmp_path / "raw" / "prova.pdf"

    with pytest.raises(DownloadError, match="not a PDF"):
        _client(tmp_path, monkeypatch, b"<html>em manutencao</html>").download_to("https://x/p.pdf", destination)
    assert not destination.exists()

    _client(tmp_path, monkeypatch, b"%PDF-1.4 x").download_to("https://x/p.pdf", destination)
    assert [path.name for path in destination.parent.iterdir()] == ["prova.pdf"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("stable_key", "../../../../../elsewhere"),
        ("application", "../../../../elsewhere"),
        ("application", "ABSOLUTE"),
        ("year", "../../../elsewhere"),
    ],
)
def test_a_catalogued_name_cannot_lead_out_of_the_download_folder(tmp_path, monkeypatch, field, value):
    names = {"year": 2017, "application": "regular", "stable_key": "ENEM-2017-REGULAR-D1-CD1"}
    names[field] = value.replace("ABSOLUTE", str(tmp_path / "elsewhere"))
    target = BookletTarget(application_label=None, day=1, booklet_number=1, color=None, label=None, **names)
    pipeline = ImportPipeline(
        None,
        storage=None,
        http_client=_client(tmp_path, monkeypatch, b"%PDF-1.4 x"),
        download_dir=tmp_path / "project" / "data" / "raw",
    )

    with pytest.raises(ValueError, match="outside"):
        pipeline.read_document(url="https://download.inep.gov.br/p.pdf", local_path=None, kind="prova", target=target)
    assert not list(tmp_path.rglob("*.pdf"))


def _certificate(name: str, key, issuer: str, issuer_key, *, ca: bool) -> x509.Certificate:
    now = dt.datetime.now(dt.timezone.utc)
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .sign(issuer_key, hashes.SHA256())
    )


def test_only_a_certificate_that_a_known_root_issued_is_trusted():
    root_key, other_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
    root = _certificate("Root", root_key, "Root", root_key, ca=True)

    assert _signed_by_known_root(_certificate("Middle", other_key, "Root", root_key, ca=True), [root])
    assert not _signed_by_known_root(_certificate("Impostor", other_key, "Impostor", other_key, ca=True), [root])
    assert not _signed_by_known_root(_certificate("Forged", other_key, "Root", other_key, ca=True), [root])
    assert not _signed_by_known_root(_certificate("Leaf", other_key, "Root", root_key, ca=False), [root])


def test_a_stale_bundle_is_built_again(tmp_path, monkeypatch):
    client = OfficialHttpClient(cache_dir=tmp_path, max_retries=2, backoff=0, delay_between_requests=0)
    built = []

    def build(host, path):
        built.append(host)
        path.write_text("bundle")
        return path

    def refuse(*args, **kwargs):
        raise requests.exceptions.SSLError("unable to get local issuer certificate")

    monkeypatch.setattr("importer.http_client.build_trust_bundle", build)
    monkeypatch.setattr(client._session, "get", refuse)

    with pytest.raises(DownloadError):
        client.fetch("https://download.inep.gov.br/p.pdf")
    assert built == ["download.inep.gov.br"] * 2


def test_a_root_that_certifi_dropped_leaves_the_cached_bundle_too(tmp_path, monkeypatch):
    stock, cached = tmp_path / "certifi.pem", tmp_path / "host.pem"
    monkeypatch.setattr("importer.http_client.certifi.where", lambda: str(stock))

    def offline(host):
        raise OSError("no network in tests")

    monkeypatch.setattr("importer.http_client._leaf_certificate", offline)

    stock.write_text("root A\nroot B\n", encoding="utf-8")
    cached.write_text("root A\nroot B\n\nintermediate\n", encoding="utf-8")
    assert build_trust_bundle("host", cached) == cached

    # certifi no longer trusts root B.
    stock.write_text("root A\nroot C\n", encoding="utf-8")
    assert build_trust_bundle("host", cached) == stock
