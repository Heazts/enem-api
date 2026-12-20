from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models.entities import (
    Competency,
    Discipline,
    QuestionSkill,
    QuestionTopic,
    Skill,
    Topic,
)
from importer.taxonomy import import_taxonomy_manifest


def _manifest(question, document):
    return {
        "schema_version": 1,
        "reference_document_id": document.id,
        "competencies": [
            {
                "area_slug": "linguagens",
                "code": "C1",
                "description": "Competência de teste, baseada na matriz indicada.",
                "source_page": 1,
            }
        ],
        "skills": [
            {
                "area_slug": "linguagens",
                "code": "H1",
                "competency_code": "C1",
                "description": "Habilidade de teste, baseada na matriz indicada.",
                "source_page": 1,
            }
        ],
        "topics": [
            {
                "discipline_slug": "linguagens",
                "slug": "leitura-textual",
                "name": "Leitura textual",
                "depth": 0,
                "source_page": 1,
            }
        ],
        "classifications": [
            {
                "question_id": question.id,
                "skill_codes": ["H1C1"],
                "topic_slugs": ["leitura-textual"],
                "source_document_id": document.id,
                "source_page": 1,
            }
        ],
    }


def test_import_records_evidence_without_claiming_official_question_mapping(client, seeded, clean_db):
    question = seeded["questions"][0]
    document = seeded["document"]
    clean_db.add(
        Discipline(
            area_id=question.area_id,
            slug="linguagens",
            name="Linguagens",
        )
    )
    result = import_taxonomy_manifest(
        clean_db,
        _manifest(question, document),
        reviewed_by="curadora",
    )
    clean_db.commit()

    skill = clean_db.scalar(select(Skill).where(Skill.code == "H1"))
    topic = clean_db.scalar(select(Topic).where(Topic.slug == "leitura-textual"))
    skill_link = clean_db.scalar(select(QuestionSkill).where(QuestionSkill.question_id == question.id))
    topic_link = clean_db.scalar(select(QuestionTopic).where(QuestionTopic.question_id == question.id))
    competency = clean_db.scalar(select(Competency).where(Competency.code == "C1"))

    assert result["question_skill_links"] == 1
    assert result["question_topic_links"] == 1
    assert skill.source_document_id == document.id
    assert topic.source_page == 1
    assert competency.source_document_id == document.id
    assert skill_link.verified is True
    assert skill_link.is_official is False
    assert skill_link.verified_by == "curadora"
    assert skill_link.source_page == 1
    assert topic_link.source_document_id == document.id

    response = client.get(f"/api/v1/questions/{question.id}").json()["data"]
    assert response["skills"][0]["verified_by"] == "curadora"
    assert response["skills"][0]["is_official"] is False
    assert response["topics"][0]["source_page"] == 1


def test_import_rejects_non_official_or_unhashed_reference_document(seeded, clean_db):
    document = seeded["document"]
    document.sha256 = None

    with pytest.raises(ValueError, match="official document with a valid SHA-256"):
        import_taxonomy_manifest(
            clean_db,
            _manifest(seeded["questions"][0], document),
            reviewed_by="curadora",
        )


def test_import_rejects_classification_not_backed_by_question_occurrence(seeded, clean_db):
    question = seeded["questions"][0]
    document = seeded["document"]
    clean_db.add(
        Discipline(
            area_id=question.area_id,
            slug="linguagens",
            name="Linguagens",
        )
    )
    manifest = _manifest(question, document)
    manifest["classifications"][0]["source_page"] = 2

    with pytest.raises(ValueError, match="is not an occurrence"):
        import_taxonomy_manifest(clean_db, manifest, reviewed_by="curadora")
