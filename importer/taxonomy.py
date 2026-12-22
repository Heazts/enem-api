"""Import source-backed, human-reviewed ENEM taxonomy assignments."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.models.entities import (
    Area,
    AuditLog,
    Competency,
    Discipline,
    Question,
    QuestionOccurrence,
    QuestionSkill,
    QuestionTopic,
    Skill,
    SourceDocument,
    Topic,
)
from app.services.questions import current_id

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _required_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()


def _required_page(value: Any, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"{label} must be a positive page number")
    return value


def _official_document(session: Session, document_id: Any, label: str) -> SourceDocument:
    identifier = _required_text(document_id, f"{label}.source_document_id")
    document = session.scalar(
        select(SourceDocument).options(selectinload(SourceDocument.source)).where(SourceDocument.id == identifier)
    )
    if (
        document is None
        or document.source is None
        or not document.source.is_official
        or not SHA256_RE.fullmatch(document.sha256 or "")
    ):
        raise ValueError(f"{label} must reference an official document with a valid SHA-256")
    return document


def _validate_document_page(document: SourceDocument, page: int, label: str) -> None:
    if document.page_count is not None and page > document.page_count:
        raise ValueError(f"{label} page {page} exceeds document page count {document.page_count}")


def _manifest_list(manifest: dict, key: str) -> list[dict]:
    value = manifest.get(key, [])
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError(f"{key} must be a list of objects")
    return value


def import_taxonomy_manifest(
    session: Session,
    manifest: dict,
    *,
    reviewed_by: str,
) -> dict[str, int]:
    """Upsert reference data and explicit manual mappings in one transaction.

    The assignments are marked verified/manual, not official: an official
    competency matrix does not itself prove that INEP assigned that skill to a
    particular question.
    """
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ValueError("taxonomy manifest schema_version must be 1")
    reviewer = _required_text(reviewed_by, "reviewed_by")
    if len(reviewer) > 120:
        raise ValueError("reviewed_by cannot exceed 120 characters")

    reference_document = _official_document(session, manifest.get("reference_document_id"), "reference_document")
    competencies = _manifest_list(manifest, "competencies")
    skills = _manifest_list(manifest, "skills")
    topics = _manifest_list(manifest, "topics")
    classifications = _manifest_list(manifest, "classifications")
    now = datetime.now(timezone.utc)
    counts = {
        "competencies_created": 0,
        "competencies_updated": 0,
        "skills_created": 0,
        "skills_updated": 0,
        "topics_created": 0,
        "topics_updated": 0,
        "question_skill_links": 0,
        "question_topic_links": 0,
    }

    for row in competencies:
        area_slug = _required_text(row.get("area_slug"), "competency.area_slug")
        code = _required_text(row.get("code"), "competency.code").upper()
        description = _required_text(row.get("description"), "competency.description")
        page = _required_page(row.get("source_page"), "competency.source_page")
        _validate_document_page(reference_document, page, "competency")
        area = session.scalar(select(Area).where(Area.slug == area_slug))
        if area is None:
            raise ValueError(f"unknown area slug: {area_slug}")
        item = session.scalar(select(Competency).where(Competency.area_id == area.id, Competency.code == code))
        if item is None:
            item = Competency(area_id=area.id, code=code)
            session.add(item)
            counts["competencies_created"] += 1
        else:
            counts["competencies_updated"] += 1
        item.description = description
        item.source_document_id = reference_document.id
        item.source_page = page
        session.flush()

    for row in skills:
        area_slug = _required_text(row.get("area_slug"), "skill.area_slug")
        code = _required_text(row.get("code"), "skill.code").upper()
        competency_code = _required_text(row.get("competency_code"), "skill.competency_code").upper()
        description = _required_text(row.get("description"), "skill.description")
        page = _required_page(row.get("source_page"), "skill.source_page")
        _validate_document_page(reference_document, page, "skill")
        area = session.scalar(select(Area).where(Area.slug == area_slug))
        if area is None:
            raise ValueError(f"unknown area slug: {area_slug}")
        competency = session.scalar(
            select(Competency).where(
                Competency.area_id == area.id,
                Competency.code == competency_code,
            )
        )
        if competency is None:
            raise ValueError(f"unknown competency {competency_code} for area {area_slug}")
        item = session.scalar(select(Skill).where(Skill.area_id == area.id, Skill.code == code))
        if item is None:
            item = Skill(area_id=area.id, code=code)
            session.add(item)
            counts["skills_created"] += 1
        else:
            counts["skills_updated"] += 1
        item.competency_id = competency.id
        item.description = description
        item.source_document_id = reference_document.id
        item.source_page = page
        session.flush()

    unresolved_topics = list(topics)
    while unresolved_topics:
        remaining: list[dict] = []
        progressed = False
        for row in unresolved_topics:
            discipline_slug = _required_text(row.get("discipline_slug"), "topic.discipline_slug")
            slug = _required_text(row.get("slug"), "topic.slug").lower()
            name = _required_text(row.get("name"), "topic.name")
            page = _required_page(row.get("source_page"), "topic.source_page")
            _validate_document_page(reference_document, page, "topic")
            depth = row.get("depth", 0)
            if not isinstance(depth, int) or isinstance(depth, bool) or depth < 0:
                raise ValueError("topic.depth must be a non-negative integer")
            discipline = session.scalar(select(Discipline).where(Discipline.slug == discipline_slug))
            if discipline is None:
                raise ValueError(f"unknown discipline slug: {discipline_slug}")
            parent_slug = row.get("parent_slug")
            parent = None
            if parent_slug is not None:
                parent_slug = _required_text(parent_slug, "topic.parent_slug").lower()
                if parent_slug == slug:
                    raise ValueError(f"topic {slug} cannot be its own parent")
                parent = session.scalar(
                    select(Topic).where(
                        Topic.discipline_id == discipline.id,
                        Topic.slug == parent_slug,
                    )
                )
                if parent is None:
                    remaining.append(row)
                    continue
            item = session.scalar(
                select(Topic).where(
                    Topic.discipline_id == discipline.id,
                    Topic.slug == slug,
                )
            )
            if item is None:
                item = Topic(discipline_id=discipline.id, slug=slug)
                session.add(item)
                counts["topics_created"] += 1
            else:
                counts["topics_updated"] += 1
            item.parent_id = parent.id if parent else None
            item.name = name
            item.depth = depth
            item.source_document_id = reference_document.id
            item.source_page = page
            session.flush()
            progressed = True
        if remaining and not progressed:
            unresolved = ", ".join(str(item.get("slug", "<missing-slug>")) for item in remaining)
            raise ValueError(f"unknown or cyclic topic parents: {unresolved}")
        unresolved_topics = remaining

    for row in classifications:
        question_id = current_id(session, _required_text(row.get("question_id"), "classification.question_id"))
        question = session.get(Question, question_id)
        if question is None:
            raise ValueError(f"unknown question id: {question_id}")
        if question.area_id is None:
            raise ValueError(f"question {question_id} has no area; classify its area first")

        evidence = _official_document(session, row.get("source_document_id"), f"classification {question_id}")
        evidence_page = _required_page(row.get("source_page"), f"classification {question_id}.source_page")
        _validate_document_page(evidence, evidence_page, f"classification {question_id}")
        has_occurrence = session.scalar(
            select(QuestionOccurrence.id).where(
                QuestionOccurrence.question_id == question_id,
                QuestionOccurrence.source_document_id == evidence.id,
                QuestionOccurrence.page == evidence_page,
            )
        )
        if has_occurrence is None:
            raise ValueError(
                f"classification evidence page {evidence_page} is not an occurrence for question {question_id}"
            )

        skill_codes = row.get("skill_codes", [])
        topic_slugs = row.get("topic_slugs", [])
        if (
            not isinstance(skill_codes, list)
            or not isinstance(topic_slugs, list)
            or (not skill_codes and not topic_slugs)
        ):
            raise ValueError("each classification must contain skill_codes and/or topic_slugs")
        skill_codes = [_required_text(code, "classification.skill_codes[]").upper() for code in skill_codes]
        topic_slugs = [_required_text(slug, "classification.topic_slugs[]").lower() for slug in topic_slugs]
        if len(set(skill_codes)) != len(skill_codes) or len(set(topic_slugs)) != len(topic_slugs):
            raise ValueError("classification cannot repeat a skill code or topic slug")

        resolved_skills: list[Skill] = []
        for raw_code in skill_codes:
            matches = session.execute(
                select(Skill, Competency)
                .join(Competency, Competency.id == Skill.competency_id)
                .where(
                    Skill.area_id == question.area_id,
                    func.upper(Skill.code + Competency.code) == raw_code,
                )
            ).all()
            if len(matches) != 1:
                raise ValueError(f"skill code {raw_code} must resolve to exactly one skill")
            resolved_skills.append(matches[0][0])

        resolved_topics: list[Topic] = []
        for raw_slug in topic_slugs:
            topic = session.scalar(
                select(Topic)
                .join(Discipline, Discipline.id == Topic.discipline_id)
                .where(
                    Topic.slug == raw_slug,
                    Discipline.area_id == question.area_id,
                )
            )
            if topic is None:
                raise ValueError(f"topic {raw_slug} is not available in the question's area")
            resolved_topics.append(topic)

        for skill in resolved_skills:
            link = session.scalar(
                select(QuestionSkill).where(
                    QuestionSkill.question_id == question_id,
                    QuestionSkill.skill_id == skill.id,
                )
            )
            old_value = (
                {
                    "classification_method": link.classification_method,
                    "verified": link.verified,
                    "source_document_id": link.source_document_id,
                    "source_page": link.source_page,
                    "verified_by": link.verified_by,
                }
                if link
                else None
            )
            if link is None:
                link = QuestionSkill(question_id=question_id, skill_id=skill.id)
                session.add(link)
            elif link.is_official:
                raise ValueError(f"refusing to replace official classification for question {question_id}")
            link.classification_method = "manual"
            link.confidence_score = 1.0
            link.verified = True
            link.is_official = False
            link.source_document_id = evidence.id
            link.source_page = evidence_page
            link.verified_by = reviewer
            link.verified_at = now
            session.flush()
            new_value = {
                "classification_method": link.classification_method,
                "verified": link.verified,
                "is_official": link.is_official,
                "source_document_id": link.source_document_id,
                "source_page": link.source_page,
                "verified_by": link.verified_by,
            }
            session.add(
                AuditLog(
                    actor=reviewer,
                    action="taxonomy.classify_skill",
                    entity_type="question_skill",
                    entity_id=link.id,
                    old_value=old_value,
                    new_value=new_value,
                )
            )
            counts["question_skill_links"] += 1

        for topic in resolved_topics:
            link = session.scalar(
                select(QuestionTopic).where(
                    QuestionTopic.question_id == question_id,
                    QuestionTopic.topic_id == topic.id,
                )
            )
            old_value = (
                {
                    "classification_method": link.classification_method,
                    "verified": link.verified,
                    "source_document_id": link.source_document_id,
                    "source_page": link.source_page,
                    "verified_by": link.verified_by,
                }
                if link
                else None
            )
            if link is None:
                link = QuestionTopic(question_id=question_id, topic_id=topic.id)
                session.add(link)
            link.classification_method = "manual"
            link.confidence_score = 1.0
            link.relevance = 1.0
            link.verified = True
            link.source_document_id = evidence.id
            link.source_page = evidence_page
            link.verified_by = reviewer
            link.verified_at = now
            session.flush()
            new_value = {
                "classification_method": link.classification_method,
                "verified": link.verified,
                "source_document_id": link.source_document_id,
                "source_page": link.source_page,
                "verified_by": link.verified_by,
            }
            session.add(
                AuditLog(
                    actor=reviewer,
                    action="taxonomy.classify_topic",
                    entity_type="question_topic",
                    entity_id=link.id,
                    old_value=old_value,
                    new_value=new_value,
                )
            )
            counts["question_topic_links"] += 1

    return counts
