"""What people and curators did with a question, which must outlive any clean-up."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.entities import (
    QuestionAttempt,
    QuestionDiscipline,
    QuestionReport,
    QuestionSkill,
    QuestionSolution,
    QuestionStatistic,
    QuestionTopic,
    QuestionVersion,
)

# Rows that record something about a question beyond what the importer derives
# from the PDF. Deleting the question would orphan or destroy them.
HISTORY_MODELS = (
    QuestionVersion,
    QuestionReport,
    QuestionAttempt,
    QuestionSolution,
    QuestionStatistic,
    QuestionDiscipline,
    QuestionTopic,
    QuestionSkill,
)


def questions_with_history(session: Session, question_ids: set[str]) -> set[str]:
    found: set[str] = set()
    if not question_ids:
        return found
    for model in HISTORY_MODELS:
        found.update(session.scalars(select(model.question_id).where(model.question_id.in_(question_ids)).distinct()))
    return found
