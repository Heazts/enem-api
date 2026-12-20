from __future__ import annotations

from importer.integrity import run_integrity_checks
from importer.question_health import verify_published_questions


def test_integrity_check_reports_published_area_gap_and_malformed_source_hash(seeded, clean_db):
    question = seeded["questions"][0]
    question.area_id = None
    seeded["document"].sha256 = "not-a-sha256"
    clean_db.flush()

    report = run_integrity_checks(clean_db)

    assert report["failures"]["published_without_area"] == 1
    assert report["failures"]["source_documents_with_invalid_hash"] == 1


def test_answer_key_integrity_ignores_non_official_suggestions(seeded, clean_db):
    from sqlalchemy import select

    from app.models.entities import AnswerKey, QuestionAlternative

    question = seeded["questions"][0]
    clean_db.delete(
        clean_db.scalar(
            select(QuestionAlternative).where(
                QuestionAlternative.question_id == question.id,
                QuestionAlternative.letter == "E",
            )
        )
    )
    key = clean_db.scalar(
        select(AnswerKey).where(
            AnswerKey.question_id == question.id,
            AnswerKey.language == question.language,
        )
    )
    key.is_official = False
    key.letter = "E"
    clean_db.flush()

    report = run_integrity_checks(clean_db)

    assert report["failures"].get("invalid_answer_keys", 0) == 0


def test_cancelled_question_may_retain_key_but_must_not_be_published(seeded, clean_db):
    question = seeded["questions"][0]
    question.cancelled = True
    question.status = "needs_review"
    clean_db.flush()

    report = run_integrity_checks(clean_db)
    assert report["failures"].get("published_cancelled_questions", 0) == 0

    question.status = "published"
    clean_db.flush()
    report = run_integrity_checks(clean_db)
    assert report["failures"]["published_cancelled_questions"] == 1


def test_all_published_questions_are_checked_through_api_serialization(seeded, clean_db, tmp_path):
    from app.models.entities import Question

    report = verify_published_questions(clean_db, assets_dir=tmp_path, batch_size=2)
    assert report["ok"]
    assert report["published_checked"] == 4
    assert report["published_passing"] == 4

    question = clean_db.get(Question, seeded["questions"][0].id)
    question.area_id = None
    clean_db.commit()
    assert clean_db.get(Question, question.id).area_id is None
    report = verify_published_questions(clean_db, assets_dir=tmp_path, batch_size=2)
    assert report["published_checked"] == 4
    assert report["published_with_issues"] == 1
    assert report["issue_counts"]["published_without_area"] == 1


def test_quarantine_preserves_an_audit_trail(seeded, clean_db):
    from sqlalchemy import select

    from app.models.entities import AuditLog, Question, QuestionVersion
    from importer.question_health import quarantine_invalid_published

    question = clean_db.get(Question, seeded["questions"][0].id)
    question.area_id = None
    clean_db.commit()

    preview = quarantine_invalid_published(clean_db)
    assert preview["matched"] == 1
    assert question.status == "published"

    applied = quarantine_invalid_published(clean_db, apply=True)
    clean_db.commit()
    assert applied["matched"] == 1
    assert question.status == "needs_review"
    assert (
        clean_db.scalar(select(QuestionVersion).where(QuestionVersion.question_id == question.id)).snapshot["status"]
        == "published"
    )
    assert (
        clean_db.scalar(select(AuditLog).where(AuditLog.entity_id == question.id)).new_value["status"] == "needs_review"
    )


def test_visual_reference_without_asset_is_marked_for_manual_review(seeded, clean_db, tmp_path):
    from app.models.entities import Question

    question = clean_db.get(Question, seeded["questions"][0].id)
    question.statement_plain_text = "A figura ilustra um diagrama que deve ser inspecionado no PDF."
    clean_db.commit()

    report = verify_published_questions(clean_db, assets_dir=tmp_path)
    assert report["ok"]
    assert question.id in report["visual_review_candidates"]["examples"]
