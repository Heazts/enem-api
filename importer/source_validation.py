"""Verify that cached source PDFs still match their recorded SHA-256 hashes."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.entities import SourceDocument

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
CHUNK_SIZE = 1024 * 1024


def verify_source_file(
    path: Path,
    *,
    expected_sha256: str | None,
    expected_size: int | None,
) -> list[str]:
    """Return all integrity problems found while streaming a single file."""
    findings: list[str] = []
    if not SHA256_RE.fullmatch(expected_sha256 or ""):
        findings.append("invalid_recorded_sha256")
    if not path.is_file():
        return [*findings, "local_file_missing"]

    digest = hashlib.sha256()
    actual_size = 0
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(CHUNK_SIZE), b""):
            digest.update(chunk)
            actual_size += len(chunk)

    if SHA256_RE.fullmatch(expected_sha256 or "") and digest.hexdigest() != expected_sha256:
        findings.append("sha256_mismatch")
    if expected_size is not None and actual_size != expected_size:
        findings.append("byte_size_mismatch")
    return findings


def verify_local_source_documents(
    session: Session,
    *,
    project_root: Path,
    limit: int | None = None,
) -> dict:
    """Check local source files without following paths outside ``data/raw``."""
    project_root = project_root.resolve()
    raw_root = (project_root / "data" / "raw").resolve()
    statement = (
        select(SourceDocument)
        .where(SourceDocument.local_path.is_not(None))
        .order_by(SourceDocument.year, SourceDocument.id)
    )
    documents = list(session.scalars(statement))
    selected = documents[:limit] if limit is not None else documents
    findings: list[dict] = []

    for document in selected:
        candidate = Path(document.local_path)
        if not candidate.is_absolute():
            candidate = project_root / candidate
        path = candidate.resolve()
        try:
            path.relative_to(raw_root)
        except ValueError:
            problems = ["local_path_outside_data_raw"]
        else:
            try:
                problems = verify_source_file(
                    path,
                    expected_sha256=document.sha256,
                    expected_size=document.byte_size,
                )
            except OSError as exc:
                problems = [f"file_read_error:{type(exc).__name__}"]
        if problems:
            findings.append(
                {
                    "document_id": document.id,
                    "year": document.year,
                    "filename": document.original_filename,
                    "problems": problems,
                }
            )

    return {
        "documents_with_local_path": len(documents),
        "checked": len(selected),
        "limited": limit is not None and limit < len(documents),
        "ok": not findings and len(selected) == len(documents),
        "findings": findings[:100],
        "finding_count": len(findings),
    }
