"""Validation and data-quality scoring for extracted questions.

A question is only promoted to ``published`` when it passes every blocking
check. Anything doubtful goes to ``needs_review`` instead of being silently
published or silently dropped: the reviewer needs to see it, and the API must
not present it as trustworthy in the meantime.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from importer import text_quality

LETTERS = ("A", "B", "C", "D", "E")

# The ENEM was a single interdisciplinary test of 63 questions until 2008; the
# four knowledge areas only exist from the 2009 reform on. A 1998-2008 question
# has no area because the exam had none, so its absence is not a defect.
FIRST_YEAR_WITH_AREAS = 2009


@dataclass
class ValidationIssue:
    code: str
    message: str
    blocking: bool = True


@dataclass
class ValidationResult:
    issues: list[ValidationIssue] = field(default_factory=list)
    quality_score: float = 0.0

    @property
    def blocking_issues(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.blocking]

    @property
    def is_valid(self) -> bool:
        return not self.blocking_issues

    @property
    def status(self) -> str:
        if self.blocking_issues:
            return "needs_review"
        if self.issues:
            return "validated"
        return "published"

    def as_dict(self) -> dict:
        return {
            "valid": self.is_valid,
            "status": self.status,
            "quality_score": self.quality_score,
            "issues": [{"code": i.code, "message": i.message, "blocking": i.blocking} for i in self.issues],
        }


@dataclass
class QuestionCandidate:
    """Everything the validator needs, independent of ORM or extractor types."""

    number: int | None
    year: int | None
    language: str | None
    statement: str | None
    alternative_letters: list[str]
    alternative_texts: list[str]
    official_answer: str | None
    cancelled: bool
    source_document_id: str | None
    source_page: int | None
    exam_present: bool
    area_present: bool = True
    image_count: int = 0
    human_reviewed: bool = False
    is_official_source: bool = True
    parse_warnings: list[str] = field(default_factory=list)
    # Parallel to ``alternative_texts``. A maths/science alternative is a
    # diagram, so empty text is only a defect when no figure backs it.
    alternative_has_image: list[bool] = field(default_factory=list)
    # Two official answer keys gave this logical question different letters.
    answer_conflict: bool = False

    @property
    def area_required(self) -> bool:
        return self.year is None or self.year >= FIRST_YEAR_WITH_AREAS


class QuestionValidator:
    """Applies the checks listed in the specification, section 17."""

    def __init__(self, *, expected_alternatives: int = 5) -> None:
        self.expected_alternatives = expected_alternatives

    def validate(self, candidate: QuestionCandidate) -> ValidationResult:
        result = ValidationResult()
        add = result.issues.append

        if not candidate.statement or len(candidate.statement.strip()) < 20:
            add(ValidationIssue("MISSING_STATEMENT", "Question has no usable statement"))
        elif text_quality.is_undecodable(candidate.statement):
            # The booklet's fonts carry no character map, so the extracted text
            # is glyph ids rather than words. Blocking: publishing it would put
            # unreadable content in place of the real statement. The same
            # question is imported correctly from a sibling booklet whose text
            # layer is intact.
            add(
                ValidationIssue(
                    "UNDECODABLE_STATEMENT",
                    f"Statement text layer is undecodable — {text_quality.describe(candidate.statement)}",
                    blocking=True,
                )
            )

        # Not strict: a malformed extraction can carry more letters than texts,
        # and that mismatch is already reported by the alternative-count checks.
        for letter, text in zip(candidate.alternative_letters, candidate.alternative_texts, strict=False):
            if text_quality.is_undecodable(text):
                add(
                    ValidationIssue(
                        "UNDECODABLE_ALTERNATIVE",
                        f"Alternative {letter} is undecodable — {text_quality.describe(text)}",
                        blocking=True,
                    )
                )

        with_text = [bool((text or "").strip()) for text in candidate.alternative_texts]
        figures = [image and not text for text, image in zip(with_text, candidate.alternative_has_image, strict=False)]
        if any(with_text) and any(figures):
            # The booklets print five texts or five figures. A mix is a caption or
            # a line of the statement read as an alternative.
            add(ValidationIssue("MIXED_ALTERNATIVES", "Some alternatives are texts and others are figures"))

        if candidate.number is None or candidate.number <= 0:
            add(ValidationIssue("MISSING_NUMBER", "Question has no valid number"))
        elif candidate.number > 250:
            add(ValidationIssue("IMPOSSIBLE_NUMBER", f"Number {candidate.number} out of range"))

        if candidate.year is None:
            add(ValidationIssue("MISSING_YEAR", "Question has no year"))

        if not candidate.exam_present:
            add(ValidationIssue("MISSING_EXAM", "Question is not linked to an exam"))
        if not candidate.area_present and candidate.area_required:
            add(ValidationIssue("MISSING_AREA", "Question area was not identified in the booklet"))

        letters = list(candidate.alternative_letters)
        if len(letters) != self.expected_alternatives:
            add(
                ValidationIssue(
                    "WRONG_ALTERNATIVE_COUNT",
                    f"Expected {self.expected_alternatives} alternatives, found {len(letters)}",
                )
            )
        for letter in LETTERS[: self.expected_alternatives]:
            if letter not in letters:
                add(ValidationIssue(f"MISSING_ALTERNATIVE_{letter}", f"Alternative {letter} missing"))
        if len(set(letters)) != len(letters):
            add(ValidationIssue("DUPLICATE_ALTERNATIVES", "Repeated alternative letters"))
        images = candidate.alternative_has_image or [False] * len(candidate.alternative_texts)
        for index, text in enumerate(candidate.alternative_texts):
            has_image = images[index] if index < len(images) else False
            if not (text or "").strip() and not has_image:
                add(
                    ValidationIssue(
                        "EMPTY_ALTERNATIVE",
                        f"Alternative {index + 1} has neither text nor a figure",
                    )
                )

        if candidate.cancelled:
            add(ValidationIssue("CANCELLED_QUESTION", "Cancelled question cannot be published"))
            if candidate.official_answer is not None:
                add(ValidationIssue("CANCELLED_WITH_ANSWER", "Cancelled question must not carry an answer"))
        elif candidate.official_answer is None:
            add(ValidationIssue("MISSING_ANSWER_KEY", "No official answer key found", blocking=True))
        elif candidate.official_answer not in letters:
            add(
                ValidationIssue(
                    "ANSWER_NOT_IN_ALTERNATIVES",
                    f"Answer {candidate.official_answer} is not among the alternatives",
                )
            )
        if candidate.answer_conflict:
            # Either the booklets really differ or the matching is wrong; in
            # both cases no single letter can be published as the official one.
            add(
                ValidationIssue(
                    "ANSWER_CONFLICT",
                    "Official answer keys disagree about this question",
                )
            )

        for warning in candidate.parse_warnings:
            add(ValidationIssue("AMBIGUOUS_PARSE", warning))

        if not candidate.source_document_id:
            add(ValidationIssue("MISSING_SOURCE_DOCUMENT", "No source document recorded"))
        if candidate.source_page is None:
            add(ValidationIssue("MISSING_SOURCE_PAGE", "No source page recorded", blocking=False))

        result.quality_score = self.quality_score(candidate)
        return result

    def quality_score(self, candidate: QuestionCandidate) -> float:
        """Weighted 0.00-1.00 score (specification section 71)."""
        checks: list[tuple[float, bool]] = [
            (0.20, bool(candidate.statement and len(candidate.statement.strip()) >= 20)),
            (
                0.20,
                len(candidate.alternative_letters) == self.expected_alternatives
                and all(
                    (text or "").strip()
                    or (
                        candidate.alternative_has_image[index]
                        if index < len(candidate.alternative_has_image)
                        else False
                    )
                    for index, text in enumerate(candidate.alternative_texts)
                ),
            ),
            (0.20, candidate.cancelled or candidate.official_answer is not None),
            (0.10, candidate.source_page is not None),
            (0.10, bool(candidate.source_document_id)),
            (0.10, candidate.is_official_source),
            (0.10, candidate.human_reviewed),
        ]
        return round(sum(weight for weight, passed in checks if passed), 2)
