"""API key issuing and verification.

Keys look like ``enem_live_<random>``. Only a hash is ever stored, so a database
leak does not expose usable credentials.

The hash is a peppered SHA-256 rather than bcrypt/argon2 because keys must be
verified on every request by direct lookup, and a 32-byte random secret already
has far more entropy than any password. The pepper lives in configuration, not
in the database, so stolen rows alone cannot be brute-forced offline.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.entities import ApiKey

LIVE_PREFIX = "enem_live"
TEST_PREFIX = "enem_test"
PREFIX_VISIBLE_CHARS = 8
USE_INTERVAL_SECONDS = 300

logger = logging.getLogger(__name__)

# When this process last tried to write ``last_used_at``, by key id.
_use_recorded_at: dict[str, float] = {}


@dataclass(slots=True)
class IssuedKey:
    """Returned once, at creation time. The plaintext is never stored."""

    plaintext: str
    prefix: str
    record: ApiKey


def hash_key(plaintext: str, pepper: str) -> str:
    return hmac.new(pepper.encode("utf-8"), plaintext.encode("utf-8"), hashlib.sha256).hexdigest()


def generate_key(*, live: bool = True) -> str:
    prefix = LIVE_PREFIX if live else TEST_PREFIX
    return f"{prefix}_{secrets.token_urlsafe(32)}"


def issue_api_key(
    session: Session,
    *,
    name: str,
    pepper: str,
    user_id: str | None = None,
    scopes: str = "read",
    rate_limit: int | None = None,
    expires_at: datetime | None = None,
    live: bool = True,
) -> IssuedKey:
    plaintext = generate_key(live=live)
    record = ApiKey(
        user_id=user_id,
        name=name,
        prefix=plaintext[: len(LIVE_PREFIX) + 1 + PREFIX_VISIBLE_CHARS],
        key_hash=hash_key(plaintext, pepper),
        scopes=scopes,
        rate_limit=rate_limit,
        expires_at=expires_at,
    )
    session.add(record)
    session.flush()
    return IssuedKey(plaintext=plaintext, prefix=record.prefix, record=record)


def verify_api_key(session: Session, plaintext: str, pepper: str) -> ApiKey | None:
    """Return the active key record matching ``plaintext``, or None."""
    if not plaintext:
        return None
    digest = hash_key(plaintext, pepper)
    record = session.scalar(select(ApiKey).where(ApiKey.key_hash == digest))
    if record is None:
        return None

    now = datetime.now(timezone.utc)
    if record.revoked_at is not None:
        return None
    if record.expires_at is not None:
        expires = record.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= now:
            return None

    return record


def record_use(session: Session, record: ApiKey) -> None:
    """Update ``last_used_at`` at most once per interval, without ever failing the request.

    The attempt counts even when it fails: while an import holds the SQLite
    write lock each attempt waits for seconds, and only one request should.
    """
    now = time.monotonic()
    last_attempt = _use_recorded_at.get(record.id)
    if last_attempt is not None and now - last_attempt < USE_INTERVAL_SECONDS:
        return
    _use_recorded_at[record.id] = now
    try:
        record.last_used_at = datetime.now(timezone.utc)
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        logger.warning("could not record the use of an API key: %s", exc)
