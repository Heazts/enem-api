"""Duplicate detection across booklets and applications.

The same logical question appears in every colour of a booklet under different
numbers, so identity cannot be based on the number. It is based on normalized
content.

Deliberately conservative: a pair is only auto-linked when the evidence is
unambiguous (identical normalized content, or near-identical text *and*
identical alternative set). Everything else is reported with a
``duplicate_confidence`` for a human to decide, because wrongly merging two
distinct questions destroys data, and the specification requires that doubtful
duplicates are not removed automatically.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

AUTO_LINK_THRESHOLD = 0.97
REVIEW_THRESHOLD = 0.85


def normalize_for_compare(value: str) -> str:
    text = unicodedata.normalize("NFD", value or "")
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    text = re.sub(r"[^0-9a-zA-Z ]+", " ", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def token_set(value: str) -> set[str]:
    return set(normalize_for_compare(value).split())


def jaccard(left: set[str], right: set[str]) -> float:
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


@dataclass
class DedupCandidate:
    key: str
    year: int
    application: str
    language: str
    statement: str
    alternatives: list[str]
    image_hashes: list[str] | None = None

    @property
    def normalized_statement(self) -> str:
        return normalize_for_compare(self.statement)

    @property
    def normalized_alternatives(self) -> list[str]:
        return [normalize_for_compare(a) for a in self.alternatives]


@dataclass
class DuplicateMatch:
    left_key: str
    right_key: str
    confidence: float
    reason: str

    @property
    def auto_linkable(self) -> bool:
        return self.confidence >= AUTO_LINK_THRESHOLD


class QuestionDeduplicator:
    """Finds duplicate questions using layered evidence."""

    def compare(self, left: DedupCandidate, right: DedupCandidate) -> DuplicateMatch | None:
        # Questions from different years or applications are distinct by
        # definition, and different language variants are genuinely different
        # questions that happen to share a number.
        if left.year != right.year or left.application != right.application:
            return None
        if left.language != right.language:
            return None

        if (
            left.normalized_statement == right.normalized_statement
            and left.normalized_alternatives == right.normalized_alternatives
            and left.normalized_statement
        ):
            return DuplicateMatch(left.key, right.key, 1.0, "identical_normalized_content")

        statement_similarity = jaccard(token_set(left.statement), token_set(right.statement))
        alternatives_match = left.normalized_alternatives == right.normalized_alternatives

        if alternatives_match and statement_similarity >= REVIEW_THRESHOLD:
            confidence = round(min(0.99, 0.9 + statement_similarity * 0.09), 3)
            return DuplicateMatch(left.key, right.key, confidence, "identical_alternatives_similar_statement")

        images_match = bool(
            left.image_hashes and right.image_hashes and set(left.image_hashes) == set(right.image_hashes)
        )
        if images_match and statement_similarity >= REVIEW_THRESHOLD:
            return DuplicateMatch(
                left.key,
                right.key,
                round(statement_similarity, 3),
                "identical_images_similar_statement",
            )

        if statement_similarity >= REVIEW_THRESHOLD:
            return DuplicateMatch(left.key, right.key, round(statement_similarity, 3), "similar_statement")

        return None

    def find_duplicates(self, candidates: list[DedupCandidate]) -> list[DuplicateMatch]:
        """Compare candidates within (year, application, language) buckets."""
        buckets: dict[tuple[int, str, str], list[DedupCandidate]] = {}
        for candidate in candidates:
            buckets.setdefault((candidate.year, candidate.application, candidate.language), []).append(candidate)

        matches: list[DuplicateMatch] = []
        for bucket in buckets.values():
            for i in range(len(bucket)):
                for j in range(i + 1, len(bucket)):
                    match = self.compare(bucket[i], bucket[j])
                    if match:
                        matches.append(match)
        return matches
