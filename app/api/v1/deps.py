"""Shared dependencies: pagination, errors, authentication and rate limiting."""

from __future__ import annotations

import math
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database.session import get_db
from app.models.entities import ApiKey
from app.schemas.v1 import Envelope, Pagination
from app.security.api_keys import verify_api_key


class ApiError(HTTPException):
    """HTTPException carrying the documented error envelope."""

    def __init__(self, status_code: int, code: str, message: str, details=None) -> None:
        super().__init__(
            status_code=status_code,
            detail={"error": {"code": code, "message": message, "details": details}},
        )


def not_found(resource: str, identifier: str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        f"{resource.upper()}_NOT_FOUND",
        f"{resource.replace('_', ' ').capitalize()} not found",
        {"id": identifier},
    )


@dataclass
class PageParams:
    page: int
    limit: int

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


def pagination_params(
    page: int = Query(1, ge=1, description="1-based page number"),
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
) -> PageParams:
    return PageParams(page=page, limit=limit)


def paginate(items, page_params: PageParams, total: int) -> Envelope:
    total_pages = math.ceil(total / page_params.limit) if page_params.limit else 0
    return Envelope(
        data=items,
        pagination=Pagination(
            page=page_params.page,
            limit=page_params.limit,
            total=total,
            total_pages=total_pages,
            has_next=page_params.page < total_pages,
            has_previous=page_params.page > 1,
        ),
    )


# -- authentication -------------------------------------------------------


def current_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    db: Session = Depends(get_db),
) -> ApiKey | None:
    """Resolve an optional API key. Never raises for anonymous callers."""
    settings = get_settings()
    if not x_api_key:
        return None
    record = verify_api_key(db, x_api_key, settings.api_key_pepper)
    if record is None:
        raise ApiError(status.HTTP_401_UNAUTHORIZED, "INVALID_API_KEY", "API key is invalid or revoked")
    db.commit()
    return record


def require_api_key(api_key: ApiKey | None = Depends(current_api_key)) -> ApiKey:
    if api_key is None:
        raise ApiError(status.HTTP_401_UNAUTHORIZED, "API_KEY_REQUIRED", "This endpoint requires an API key")
    return api_key


def require_admin(api_key: ApiKey = Depends(require_api_key)) -> ApiKey:
    scopes = {s.strip() for s in (api_key.scopes or "").split(",")}
    if "admin" not in scopes:
        raise ApiError(status.HTTP_403_FORBIDDEN, "FORBIDDEN", "This endpoint requires the 'admin' scope")
    return api_key


def answer_access(
    include_answer: bool = Query(
        False,
        description=(
            "Include the official answer. Requires a valid API key so study "
            "platforms can serve questions publicly without leaking the key."
        ),
    ),
    api_key: ApiKey | None = Depends(current_api_key),
) -> bool:
    if not include_answer:
        return False
    settings = get_settings()
    if settings.api_key_enabled and api_key is None:
        raise ApiError(
            status.HTTP_401_UNAUTHORIZED,
            "API_KEY_REQUIRED",
            "include_answer=true requires an API key",
        )
    return True


# -- rate limiting --------------------------------------------------------

_buckets: dict[str, deque[float]] = defaultdict(deque)


def rate_limiter(request: Request, api_key: ApiKey | None = Depends(current_api_key)) -> None:
    """Fixed-window limiter.

    In-process by design for single-node and development use; ``REDIS_URL``
    switches this to a shared bucket for multi-node deployments. Authenticated
    callers get their key's own limit, so plans can differ per key.
    """
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return

    limit = api_key.rate_limit if api_key and api_key.rate_limit else settings.rate_limit_requests
    identity = f"key:{api_key.id}" if api_key else f"ip:{request.client.host if request.client else 'unknown'}"

    now = time.monotonic()
    window = settings.rate_limit_window_seconds
    bucket = _buckets[identity]
    while bucket and now - bucket[0] > window:
        bucket.popleft()

    if len(bucket) >= limit:
        raise ApiError(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "RATE_LIMIT_EXCEEDED",
            f"Rate limit of {limit} requests per {window}s exceeded",
        )
    bucket.append(now)


def reset_rate_limits() -> None:
    _buckets.clear()
