"""End-to-end ingestion pipeline for one ENEM booklet.

    discover -> download -> hash -> register document -> parse pages
    -> extract text/images -> detect questions -> parse answer key
    -> associate answers (per language) -> validate -> deduplicate -> persist

Idempotency is achieved through content hashes and stable keys: importing the
same booklet twice updates the existing rows instead of duplicating them.
"""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import and_, func, select, update
from sqlalchemy.orm import Session

from app.core.storage import Storage
from app.models.entities import (
    AnswerKey,
    Area,
    Exam,
    ExamBooklet,
    ImportIssue,
    ImportJob,
    Question,
    QuestionAlternative,
    QuestionAsset,
    QuestionOccurrence,
    Source,
    SourceDocument,
)
from importer.deduplication.deduplicator import DedupCandidate, QuestionDeduplicator
from importer.deduplication.merger import DECIDED_BY_REVIEW, replace_question
from importer.extractors.question_extractor import ExtractedQuestion, QuestionExtractor
from importer.http_client import OfficialHttpClient
from importer.parsers.answer_key import AnswerKeyDocument, AnswerKeyParser
from importer.parsers.pdf_document import ExtractedImage, PdfDocumentParser
from importer.question_history import questions_with_history
from importer.validators.question_validator import QuestionCandidate, QuestionValidator

logger = logging.getLogger(__name__)

INEP_SLUG = "inep"
PDF_MAGIC = b"%PDF-"

AREA_SEED = [
    ("linguagens", "Linguagens, Códigos e suas Tecnologias"),
    ("ciencias-humanas", "Ciências Humanas e suas Tecnologias"),
    ("ciencias-natureza", "Ciências da Natureza e suas Tecnologias"),
    ("matematica", "Matemática e suas Tecnologias"),
]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def area_slug_for(day: int | None, number: int) -> str | None:
    """Fallback area for a question whose booklet heading was not captured.

    Deliberately returns ``None`` rather than guessing. Question numbers run
    1..180 continuously across both days, and which area occupies which range
    changed between editions: 2011 opens day 1 with Ciencias Humanas, 2024 with
    Linguagens. Any number-based rule therefore mislabels whole editions, so the
    area is taken from the heading printed in the booklet
    (``ExtractedQuestion.area_slug``) and left unknown when that is absent.
    """
    return None


@dataclass(slots=True)
class DocumentFile:
    """A file of the exam on disk, and what its bytes say."""

    path: Path
    sha256: str
    byte_size: int


@dataclass
class BookletTarget:
    """One booklet to import, as described by the official catalogue."""

    year: int
    application: str
    application_label: str | None
    day: int | None
    booklet_number: int | None
    color: str | None
    label: str | None
    stable_key: str
    prova_url: str | None = None
    gabarito_url: str | None = None
    source_page_url: str | None = None
    is_accessible: bool = False
    prova_path: Path | None = None
    gabarito_path: Path | None = None
    # Set only by a catalogue erratum: the pinned hash of the corrected key and
    # the record of why the page's own link was replaced.
    gabarito_sha256: str | None = None
    gabarito_erratum: dict | None = None


class DocumentHashMismatch(RuntimeError):
    """A pinned document no longer has the hash it was verified with."""


@dataclass
class ImportStats:
    booklet: str
    questions_extracted: int = 0
    questions_created: int = 0
    questions_updated: int = 0
    published: int = 0
    needs_review: int = 0
    answer_entries: int = 0
    answers_linked: int = 0
    assets_stored: int = 0
    questions_superseded: int = 0
    duplicates_detected: int = 0
    pages_needing_ocr: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "booklet": self.booklet,
            "questions_extracted": self.questions_extracted,
            "questions_created": self.questions_created,
            "questions_updated": self.questions_updated,
            "published": self.published,
            "needs_review": self.needs_review,
            "answer_entries": self.answer_entries,
            "answers_linked": self.answers_linked,
            "assets_stored": self.assets_stored,
            "questions_superseded": self.questions_superseded,
            "duplicates_detected": self.duplicates_detected,
            "pages_needing_ocr": self.pages_needing_ocr,
            "errors": self.errors,
        }


class ImportPipeline:
    def __init__(
        self,
        session: Session,
        *,
        storage: Storage,
        http_client: OfficialHttpClient | None = None,
        download_dir: Path = Path("data/raw"),
        pdf_parser: PdfDocumentParser | None = None,
        extractor: QuestionExtractor | None = None,
        answer_parser: AnswerKeyParser | None = None,
        validator: QuestionValidator | None = None,
        deduplicator: QuestionDeduplicator | None = None,
    ) -> None:
        self.session = session
        self.storage = storage
        self.http = http_client
        self.download_dir = Path(download_dir)
        self.pdf_parser = pdf_parser or PdfDocumentParser()
        self.extractor = extractor or QuestionExtractor()
        self.answer_parser = answer_parser or AnswerKeyParser()
        self.validator = validator or QuestionValidator()
        self.deduplicator = deduplicator or QuestionDeduplicator()

    # -- reference data ---------------------------------------------------

    def ensure_source(self) -> Source:
        source = self.session.scalar(select(Source).where(Source.slug == INEP_SLUG))
        if source is None:
            source = Source(
                organization="INEP - Instituto Nacional de Estudos e Pesquisas Educacionais Anísio Teixeira",
                slug=INEP_SLUG,
                homepage_url="https://www.gov.br/inep/pt-br",
                is_official=True,
            )
            self.session.add(source)
            self.session.flush()
        return source

    def ensure_areas(self) -> dict[str, Area]:
        areas: dict[str, Area] = {}
        for slug, name in AREA_SEED:
            area = self.session.scalar(select(Area).where(Area.slug == slug))
            if area is None:
                area = Area(slug=slug, name=name)
                self.session.add(area)
                self.session.flush()
            areas[slug] = area
        return areas

    def ensure_exam(self, target: BookletTarget) -> Exam:
        exam = self.session.scalar(select(Exam).where(Exam.year == target.year, Exam.application == target.application))
        if exam is None:
            exam = Exam(
                year=target.year,
                application=target.application,
                application_label=target.application_label,
                source_page_url=target.source_page_url,
            )
            self.session.add(exam)
            self.session.flush()
        return exam

    def ensure_booklet(self, exam: Exam, target: BookletTarget) -> ExamBooklet:
        booklet = self.session.scalar(select(ExamBooklet).where(ExamBooklet.stable_key == target.stable_key))
        if booklet is None:
            booklet = ExamBooklet(
                exam_id=exam.id,
                day=target.day,
                booklet_number=target.booklet_number,
                color=target.color,
                label=target.label,
                stable_key=target.stable_key,
                is_accessible=target.is_accessible,
            )
            self.session.add(booklet)
            self.session.flush()
        return booklet

    # -- documents --------------------------------------------------------

    def read_document(
        self,
        *,
        url: str | None,
        local_path: Path | None,
        kind: str,
        target: BookletTarget,
        expected_sha256: str | None = None,
    ) -> DocumentFile | None:
        """Fetch (or reuse) a file, without touching the database.

        With ``expected_sha256`` the bytes must match it, or the document is
        refused: a file named by an erratum was verified once, by content, and a
        different file at the same address has not been.
        """
        path = Path(local_path) if local_path else None
        if path and path.exists():
            data = path.read_bytes()
        elif url and self.http:
            path = (
                self.download_dir
                / str(target.year)
                / target.application
                / target.stable_key.lower()
                / kind
                / Path(url).name
            )
            # The names come from the catalogue, and ".." is a name too.
            if not Path(os.path.abspath(path)).is_relative_to(os.path.abspath(self.download_dir)):
                raise ValueError(f"{path} is outside {self.download_dir}; refused")
            data = path.read_bytes() if path.exists() else b""
            if not data.startswith(PDF_MAGIC):
                logger.info("downloading %s", url)
                data = self.http.download_to(url, path, referer=target.source_page_url).content
        else:
            return None

        sha256 = hashlib.sha256(data).hexdigest()
        if expected_sha256 and sha256 != expected_sha256:
            raise DocumentHashMismatch(
                f"{kind} {url or path} has sha256 {sha256}, but the erratum pinned {expected_sha256}; refused"
            )
        return DocumentFile(path=path, sha256=sha256, byte_size=len(data))

    def register_document(
        self,
        file: DocumentFile,
        *,
        source: Source,
        url: str | None,
        kind: str,
        target: BookletTarget,
        erratum: dict | None = None,
    ) -> SourceDocument:
        """Record a file and its hash, or find the record it already has."""
        path, sha256 = file.path, file.sha256
        existing = self.session.scalar(
            select(SourceDocument).where(
                SourceDocument.url == (url or path.as_posix()), SourceDocument.sha256 == sha256
            )
        )
        if existing:
            existing.local_path = path.as_posix()  # where it was read just now
            if erratum and existing.erratum != erratum:
                existing.erratum = erratum
            return existing

        page_count = None
        try:
            import pymupdf

            with pymupdf.open(path) as doc:
                page_count = doc.page_count
        except Exception:  # pragma: no cover - non-PDF or unreadable
            pass

        document = SourceDocument(
            source_id=source.id,
            url=url or path.as_posix(),
            source_page_url=target.source_page_url,
            original_filename=path.name,
            media_type="application/pdf",
            kind=kind,
            year=target.year,
            sha256=sha256,
            byte_size=file.byte_size,
            page_count=page_count,
            local_path=path.as_posix(),
            retrieved_at=utcnow(),
            erratum=erratum,
            # INEP publishes these openly, but third-party works quoted inside a
            # question keep their own rights, so redistribution stays off by
            # default and only the reference is guaranteed to be shareable.
            redistributable=False,
            display_allowed=True,
            download_allowed=False,
            source_only=False,
            license_note=(
                "Documento público publicado pelo INEP. Obras de terceiros citadas nas questões "
                "permanecem sob os direitos de seus autores."
            ),
        )
        self.session.add(document)
        self.session.flush()
        return document

    # -- persistence ------------------------------------------------------

    def _upsert_question(
        self,
        *,
        extracted: ExtractedQuestion,
        target: BookletTarget,
        booklet: ExamBooklet,
        prova_doc: SourceDocument,
        areas: dict[str, Area],
        stats: ImportStats,
    ) -> Question:
        content_hash = extracted.content_hash(target.year)
        # More than one stored question can hold this text: refresh-text corrects
        # each copy in place instead of merging them. The one already printed in
        # this booklet is the one to update; taking another would leave the
        # booklet with two questions under the same number.
        question = self.session.scalar(
            select(Question)
            .outerjoin(
                QuestionOccurrence,
                and_(QuestionOccurrence.question_id == Question.id, QuestionOccurrence.booklet_id == booklet.id),
            )
            .where(
                Question.year == target.year,
                Question.application == target.application,
                Question.content_hash == content_hash,
            )
            .order_by(QuestionOccurrence.id.is_(None), Question.created_at, Question.id)
            .limit(1)
        )
        if question is None:
            question = self._decided_question_at(booklet, extracted)
        created = question is None
        if question is None:
            question = Question(
                year=target.year,
                application=target.application,
                content_hash=content_hash,
            )
            self.session.add(question)

        if question.review_status in DECIDED_BY_REVIEW:
            self._place(question, booklet=booklet, extracted=extracted, prova_doc=prova_doc)
            stats.questions_updated += 1
            return question

        # The heading printed in the booklet is authoritative; the numeric
        # fallback only applies when no heading was captured.
        slug = extracted.area_slug or area_slug_for(target.day, extracted.number)
        area = areas.get(slug) if slug else None

        question.language = extracted.language
        question.area_id = area.id if area else None
        # PostgreSQL stores no NUL, which 1998 has for a lost character.
        question.statement_plain_text = extracted.statement.replace("\0", "\ufffd")
        question.raw_text = extracted.raw_text.replace("\0", "\ufffd")
        question.extraction_confidence = extracted.extraction_confidence
        question.has_image = bool(extracted.images)
        question.has_source_text = "Disponível em" in extracted.raw_text
        self.session.flush()

        # Alternatives are replaced wholesale so a re-import reflects parser
        # improvements without leaving stale rows behind.
        for existing in list(question.alternatives):
            self.session.delete(existing)
        self.session.flush()
        for position, alternative in enumerate(extracted.alternatives):
            self.session.add(
                QuestionAlternative(
                    question_id=question.id,
                    letter=alternative.letter,
                    # A figure-based alternative has no text. Storing an empty
                    # string would claim the exam printed one.
                    text_plain=alternative.text.replace("\0", "\ufffd") or None,
                    position=position,
                )
            )

        self._place(question, booklet=booklet, extracted=extracted, prova_doc=prova_doc)
        if created:
            stats.questions_created += 1
        else:
            stats.questions_updated += 1
        return question

    def _decided_question_at(self, booklet: ExamBooklet, extracted: ExtractedQuestion) -> Question | None:
        """The question a reviewer settled at this place of the booklet, if any.

        What the reviewer corrected no longer reads like the PDF, and reading it
        again must not bring back what was wrong.
        """
        return self.session.scalar(
            select(Question)
            .join(QuestionOccurrence, QuestionOccurrence.question_id == Question.id)
            .where(
                QuestionOccurrence.booklet_id == booklet.id,
                QuestionOccurrence.number == extracted.number,
                Question.language == extracted.language,
                Question.review_status.in_(DECIDED_BY_REVIEW),
            )
            .limit(1)
        )

    def _place(
        self, question: Question, *, booklet: ExamBooklet, extracted: ExtractedQuestion, prova_doc: SourceDocument
    ) -> None:
        """Record where this booklet prints the question."""
        occurrence = self.session.scalar(
            select(QuestionOccurrence).where(
                QuestionOccurrence.booklet_id == booklet.id,
                QuestionOccurrence.question_id == question.id,
            )
        )
        if occurrence is None:
            occurrence = QuestionOccurrence(question_id=question.id, booklet_id=booklet.id)
            self.session.add(occurrence)
        occurrence.number = extracted.number
        occurrence.page = extracted.page_start
        occurrence.source_document_id = prova_doc.id
        occurrence.bbox_y = extracted.y_start

    def _drop_superseded_questions(
        self, *, booklet: ExamBooklet, extracted: list, year: int, stats: ImportStats
    ) -> None:
        """Remove rows this booklet used to produce but no longer does.

        Identity is the content hash, so improving the extractor changes it and
        the run inserts a *new* question instead of updating the old one. Left
        alone the superseded row keeps its occurrence and stays in the API: after
        the doubled-label fix the 2022 booklets held four questions on the same
        number - two correct and two ghosts whose alternatives were all empty.

        Only rows that no longer belong to this booklet are touched, and a
        question goes only once no booklet prints it, so a question shared with
        another booklet colour merely loses this occurrence. Its history and its
        id go over to the question now printed in its place. One that a reviewer
        settled stays, whatever the extractor reads.
        """
        self.session.flush()
        current = {q.content_hash(year) for q in extracted}
        occurrences = self.session.scalars(
            select(QuestionOccurrence).where(QuestionOccurrence.booklet_id == booklet.id)
        ).all()

        removed = 0
        for occurrence in occurrences:
            question = self.session.get(Question, occurrence.question_id)
            if question is None or question.content_hash in current or question.review_status in DECIDED_BY_REVIEW:
                continue
            number = occurrence.number
            self.session.delete(occurrence)
            removed += 1
            self.session.flush()
            remaining = self.session.scalar(
                select(func.count(QuestionOccurrence.id)).where(QuestionOccurrence.question_id == question.id)
            )
            if remaining:
                continue
            successor = self.session.scalar(
                select(Question)
                .join(QuestionOccurrence, QuestionOccurrence.question_id == Question.id)
                .where(
                    QuestionOccurrence.booklet_id == booklet.id,
                    QuestionOccurrence.number == number,
                    Question.language == question.language,
                    Question.content_hash.in_(current),
                )
                .limit(1)
            )
            if successor is not None:
                replace_question(self.session, question, successor)
            elif questions_with_history(self.session, {question.id}):
                question.status = "needs_review"
                question.review_reasons = ["NOT_FOUND_IN_BOOKLET"]
            else:
                self.session.delete(question)

        if removed:
            stats.questions_superseded = removed
            logger.info("removed %s superseded question row(s) from %s", removed, booklet.stable_key)

    def _store_assets(
        self,
        *,
        question: Question,
        extracted: ExtractedQuestion,
        prova_doc: SourceDocument,
        target: BookletTarget,
        stats: ImportStats,
    ) -> None:
        # Drop assets a previous run attached that the current extraction no
        # longer produces, so a parser fix actually repairs stored data instead
        # of leaving the old association behind. The same stream rendered some
        # other way - cut to what the page shows of it, say - is another picture.
        current: dict[tuple, ExtractedImage] = {}
        for image in extracted.images:
            current.setdefault(image.identity, image)
        for stale in [a for a in question.assets if (a.hash, a.render_note) not in current]:
            self.session.delete(stale)
        self.session.flush()

        existing = {(a.hash, a.render_note): a for a in question.assets}
        for position, (identity, image) in enumerate(current.items()):
            if identity in existing:
                stored_before = existing[identity]
                stored_before.position = position
                if stored_before.storage_key and not self.storage.exists(stored_before.storage_key):
                    self.storage.put(stored_before.storage_key, image.data, content_type=f"image/{image.ext}")
                continue
            key = (
                f"questions/{target.year}/{target.stable_key.lower()}/"
                f"q{extracted.number:03d}-{extracted.language}-{image.name}.{image.ext}"
            )
            stored = self.storage.put(key, image.data, content_type=f"image/{image.ext}")
            self.session.add(
                QuestionAsset(
                    question_id=question.id,
                    source_document_id=prova_doc.id,
                    asset_type="image",
                    file_url=stored.url,
                    storage_key=stored.key,
                    original_file_name=Path(key).name,
                    mime_type=f"image/{image.ext}",
                    width=image.width,
                    height=image.height,
                    byte_size=stored.byte_size,
                    position=position,
                    source_page=image.page,
                    bbox_x=image.x0,
                    bbox_y=image.y0,
                    bbox_width=image.x1 - image.x0,
                    bbox_height=image.y1 - image.y0,
                    hash=image.sha256,
                    # No alt text is invented. It stays null until a human or a
                    # clearly-labelled model supplies one.
                    alt_text=None,
                    alt_text_generated_by_ai=False,
                    render_note=image.rendered_reason,
                )
            )
            stats.assets_stored += 1

        self.session.flush()
        self._link_figure_alternatives(question=question, extracted=extracted)

    def _link_figure_alternatives(self, *, question: Question, extracted: ExtractedQuestion) -> None:
        """Point each figure-based alternative at its stored image."""
        wanted = {
            alternative.letter: alternative.image.identity
            for alternative in extracted.alternatives
            if alternative.image is not None
        }
        if not wanted:
            return

        # Query rather than reading question.assets: rows added in this flush
        # are not guaranteed to be present in the cached relationship yet.
        assets = {
            (asset.hash, asset.render_note): asset
            for asset in self.session.scalars(select(QuestionAsset).where(QuestionAsset.question_id == question.id))
        }
        for row in self.session.scalars(
            select(QuestionAlternative).where(QuestionAlternative.question_id == question.id)
        ):
            asset = assets.get(wanted.get(row.letter))
            if asset is not None:
                row.asset_id = asset.id

    @staticmethod
    def _key_entry(extracted: ExtractedQuestion, key_document: AnswerKeyDocument | None):
        if key_document is None:
            return None
        entry = next(
            (e for e in key_document.entries if e.number == extracted.number and e.language == extracted.language),
            None,
        )
        if entry is None and extracted.language == "pt-BR":
            # A Portuguese question matched by number alone. When the key gives
            # that number per language (the foreign-language block), the
            # question was tagged wrongly and the English and Spanish letters
            # are two different answers: only take one if they coincide.
            candidates = [e for e in key_document.entries if e.number == extracted.number]
            if len({(e.letter, e.cancelled) for e in candidates}) == 1:
                entry = candidates[0]
        return entry

    def _link_answer(
        self,
        *,
        question: Question,
        booklet: ExamBooklet,
        extracted: ExtractedQuestion,
        key_document: AnswerKeyDocument | None,
        gabarito_doc: SourceDocument | None,
        stats: ImportStats,
    ) -> tuple[str | None, bool]:
        """Link the official answer and return ``(letter, conflict)``.

        The same logical question is printed in every booklet colour under a
        different number, and each colour's key is recorded on its occurrence.
        The answer is only trusted while all of them agree: a disagreement means
        the booklets really differ or a prova was paired with the wrong
        gabarito, and either way a human must look. Comparing the stored
        occurrences - rather than the key imported first - gives the same
        verdict whatever order the booklets are imported in.
        """
        entry = self._key_entry(extracted, key_document) if gabarito_doc is not None else None

        occurrence = self.session.scalar(
            select(QuestionOccurrence).where(
                QuestionOccurrence.booklet_id == booklet.id,
                QuestionOccurrence.question_id == question.id,
            )
        )
        if occurrence is not None:
            occurrence.official_letter = entry.letter if entry is not None and not entry.cancelled else None
            self.session.flush()

        letters = set(
            self.session.scalars(
                select(QuestionOccurrence.official_letter).where(
                    QuestionOccurrence.question_id == question.id,
                    QuestionOccurrence.official_letter.is_not(None),
                )
            )
        )
        answer = self.session.scalar(
            select(AnswerKey).where(AnswerKey.question_id == question.id, AnswerKey.language == extracted.language)
        )

        if len(letters) > 1:
            # Never overwrite silently: keep what is stored and block the
            # question until someone settles which key is right.
            stats.errors.append(
                f"answer conflict on Q{extracted.number} [{extracted.language}]: "
                f"booklet keys give {', '.join(sorted(letters))}"
            )
            return (answer.letter if answer is not None else None), True

        if entry is None:
            # This booklet's key says nothing about the question, but another
            # colour may already have supplied the official answer.
            if answer is not None and answer.is_official:
                return answer.letter, False
            return None, False

        if answer is None:
            answer = AnswerKey(question_id=question.id, language=extracted.language)
            self.session.add(answer)

        answer.letter = entry.letter
        answer.is_official = True
        answer.source_document_id = gabarito_doc.id
        answer.source_page = entry.page
        if entry.cancelled:
            question.cancelled = True
            question.cancelled_source_document_id = gabarito_doc.id
            answer.letter = None
        elif question.cancelled and self._valid_everywhere(question):
            question.cancelled = False
            question.cancelled_source_document_id = None

        stats.answers_linked += 1
        return answer.letter, False

    def _valid_everywhere(self, question: Question) -> bool:
        """True when the key of every booklet that prints the question gives it a letter."""
        without_letter = self.session.scalar(
            select(func.count(QuestionOccurrence.id)).where(
                QuestionOccurrence.question_id == question.id, QuestionOccurrence.official_letter.is_(None)
            )
        )
        return not without_letter

    def _persist_question(
        self,
        *,
        extracted: ExtractedQuestion,
        target: BookletTarget,
        booklet: ExamBooklet,
        prova_doc: SourceDocument,
        gabarito_doc: SourceDocument | None,
        key_document: AnswerKeyDocument | None,
        areas: dict[str, Area],
        job: ImportJob,
        stats: ImportStats,
    ) -> None:
        """Persist and validate one question. Raises on an unusable record."""
        question = self._upsert_question(
            extracted=extracted,
            target=target,
            booklet=booklet,
            prova_doc=prova_doc,
            areas=areas,
            stats=stats,
        )
        if question.review_status in DECIDED_BY_REVIEW:
            entry = self._key_entry(extracted, key_document) if gabarito_doc is not None else None
            self.session.execute(
                update(QuestionOccurrence)
                .where(QuestionOccurrence.booklet_id == booklet.id, QuestionOccurrence.question_id == question.id)
                .values(official_letter=entry.letter if entry is not None and not entry.cancelled else None)
            )
            if question.status == "published":
                stats.published += 1
            return
        self._store_assets(
            question=question,
            extracted=extracted,
            prova_doc=prova_doc,
            target=target,
            stats=stats,
        )
        official, answer_conflict = self._link_answer(
            question=question,
            booklet=booklet,
            extracted=extracted,
            key_document=key_document,
            gabarito_doc=gabarito_doc,
            stats=stats,
        )
        self.session.flush()

        candidate = QuestionCandidate(
            number=extracted.number,
            year=target.year,
            language=extracted.language,
            statement=extracted.statement,
            alternative_letters=[a.letter for a in extracted.alternatives],
            alternative_texts=[a.text for a in extracted.alternatives],
            alternative_has_image=[a.image is not None for a in extracted.alternatives],
            official_answer=official,
            answer_conflict=answer_conflict,
            cancelled=question.cancelled,
            source_document_id=prova_doc.id,
            source_page=extracted.page_start,
            exam_present=True,
            area_present=question.area_id is not None,
            image_count=len(extracted.images),
            is_official_source=True,
            parse_warnings=list(extracted.parse_warnings),
        )
        result = self.validator.validate(candidate)
        question.status = result.status
        question.data_quality_score = result.quality_score
        # Kept on the row so the review queue can explain itself without
        # re-running the validator.
        question.review_reasons = [issue.code for issue in result.blocking_issues] or None
        question.text_recovery = "glyph-names" if extracted.text_recovered else None
        if result.status == "published":
            stats.published += 1
        else:
            stats.needs_review += 1
            for issue in result.blocking_issues:
                self.session.add(
                    ImportIssue(
                        job_id=job.id,
                        stage="validation",
                        message=f"Q{extracted.number} [{extracted.language}]: {issue.message}",
                        context={"code": issue.code, "number": extracted.number},
                    )
                )

    # -- orchestration ----------------------------------------------------

    def import_booklet(self, target: BookletTarget) -> ImportStats:
        stats = ImportStats(booklet=target.stable_key)
        job = ImportJob(kind="import_booklet", target=target.stable_key, status="processing", started_at=utcnow())
        self.session.add(job)
        # The job outlives a failure, and SQLite's only write lock is not held
        # while files are downloaded and read.
        self.session.commit()
        job_id = job.id

        try:
            prova = self.read_document(
                url=target.prova_url,
                local_path=target.prova_path,
                kind="prova",
                target=target,
            )
            if prova is None:
                raise RuntimeError(f"exam PDF unavailable for {target.stable_key}")

            try:
                gabarito = self.read_document(
                    url=target.gabarito_url,
                    local_path=target.gabarito_path,
                    kind="gabarito",
                    target=target,
                    expected_sha256=target.gabarito_sha256,
                )
            except DocumentHashMismatch as exc:
                logger.error("%s", exc)
                stats.errors.append(str(exc))
                gabarito = None

            parsed = self.pdf_parser.parse(prova.path)
            stats.pages_needing_ocr = parsed.pages_needing_ocr
            questions = self.extractor.extract(parsed)
            stats.questions_extracted = len(questions)

            key_document: AnswerKeyDocument | None = None
            if gabarito is not None:
                key_document = self.answer_parser.parse(gabarito.path, colour=target.color)
                stats.answer_entries = len(key_document.entries)
            else:
                stats.errors.append("gabarito unavailable: answers not linked")

            source = self.ensure_source()
            areas = self.ensure_areas()
            exam = self.ensure_exam(target)
            booklet = self.ensure_booklet(exam, target)
            if not questions:
                stats.errors.append("no question could be read")
                if self.session.scalar(
                    select(QuestionOccurrence.id).where(QuestionOccurrence.booklet_id == booklet.id).limit(1)
                ):
                    raise RuntimeError(f"{prova.path} has no readable question; the stored ones were kept")
            prova_doc = self.register_document(prova, source=source, url=target.prova_url, kind="prova", target=target)
            gabarito_doc = None
            if gabarito is not None:
                gabarito_doc = self.register_document(
                    gabarito,
                    source=source,
                    url=target.gabarito_url,
                    kind="gabarito",
                    target=target,
                    erratum=target.gabarito_erratum,
                )

            for extracted in questions:
                # Each question is isolated in a savepoint: a single malformed
                # item (an unparseable formula grid, a constraint violation)
                # must not discard the whole booklet during a mass import.
                try:
                    with self.session.begin_nested():
                        self._persist_question(
                            extracted=extracted,
                            target=target,
                            booklet=booklet,
                            prova_doc=prova_doc,
                            gabarito_doc=gabarito_doc,
                            key_document=key_document,
                            areas=areas,
                            job=job,
                            stats=stats,
                        )
                except Exception as exc:  # noqa: BLE001 - recorded, import continues
                    stats.needs_review += 1
                    message = f"Q{extracted.number} [{extracted.language}]: {exc}"
                    stats.errors.append(message[:300])
                    logger.warning("skipping question: %s", message[:200])
                    self.session.add(
                        ImportIssue(
                            job_id=job.id,
                            stage="persist",
                            message=message[:1000],
                            context={"number": extracted.number},
                        )
                    )

            self._drop_superseded_questions(booklet=booklet, extracted=questions, year=target.year, stats=stats)

            matches = self.deduplicator.find_duplicates(
                [
                    DedupCandidate(
                        key=f"{q.number}-{q.language}",
                        year=target.year,
                        application=target.application,
                        language=q.language,
                        statement=q.statement,
                        alternatives=[a.text for a in q.alternatives],
                        image_hashes=[i.sha256 for i in q.images],
                    )
                    for q in questions
                ]
            )
            stats.duplicates_detected = len(matches)

            job.status = "completed"
            job.finished_at = utcnow()
            job.stats = stats.as_dict()
            self.session.commit()
        except Exception as exc:  # noqa: BLE001 - recorded and re-raised
            self.session.rollback()
            job = self.session.get(ImportJob, job_id)
            job.status = "failed"
            job.finished_at = utcnow()
            self.session.add(ImportIssue(job_id=job.id, stage="pipeline", message=str(exc), context=None))
            self.session.commit()
            stats.errors.append(str(exc))
            raise
        return stats
