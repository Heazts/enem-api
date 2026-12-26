"""Shared dependencies: pagination, errors, authentication and rate limiting."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from ipaddress import IPv6Address, ip_address
from threading import Lock

from fastapi import Depends, Header, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import get_settings
from app.database.session import get_db
from app.models.entities import ApiKey
from app.schemas.v1 import Envelope, Pagination
from app.security.api_keys import record_use, verify_api_key

# Keeps the offset of the last page far inside the 64 bits a database accepts.
MAX_PAGE = 10**15


class ApiError(HTTPException):
    """HTTPException carrying the documented error envelope."""

    def __init__(
        self, status_code: int, code: str, message: str, details=None, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(
            status_code=status_code,
            detail={"error": {"code": code, "message": message, "details": details}},
            headers=headers,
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
    page: int = Query(1, ge=1, le=MAX_PAGE, description="1-based page number"),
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
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    db: Session = Depends(get_db),
) -> ApiKey | None:
    """Resolve an optional API key. Never raises for anonymous callers.

    Wrong keys are counted per address, apart from its other requests. An address
    that used up its wrong guesses is refused before the key is looked at;
    otherwise the answer would still tell a right guess from a wrong one.
    """
    # Whatever happens from here on is counted; before this, see CountedRoute.
    request.state.reached_limiter = True
    settings = get_settings()
    if not x_api_key:
        return None
    guesses = f"wrong-key:{_client_address(request)}"
    if settings.rate_limit_enabled:
        _count_request(guesses, settings.rate_limit_requests, amount=0)
    record = verify_api_key(db, x_api_key, settings.api_key_pepper)
    if record is None:
        if settings.rate_limit_enabled:
            _count_request(guesses, settings.rate_limit_requests)
        raise ApiError(status.HTTP_401_UNAUTHORIZED, "INVALID_API_KEY", "API key is invalid or revoked")
    record_use(db, record)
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

# Requests per caller in the current window. The whole table is dropped when the
# window ends, so it never holds more than the callers of one window.
_counts: dict[str, int] = {}
_current_window = 0
_counts_lock = Lock()


def _count_request(identity: str, limit: float, *, amount: int = 1) -> None:
    """Add ``amount`` requests to ``identity``, or answer 429 when it has no quota left."""
    global _current_window
    window_seconds = get_settings().rate_limit_window_seconds
    now = time.monotonic()
    with _counts_lock:
        window = int(now // window_seconds)
        if window != _current_window:
            _counts.clear()
            _current_window = window
        used = _counts.get(identity, 0)
        if used < limit:
            if amount:
                _counts[identity] = used + amount
            return
    raise ApiError(
        status.HTTP_429_TOO_MANY_REQUESTS,
        "RATE_LIMIT_EXCEEDED",
        f"Rate limit of {limit} requests per {window_seconds}s exceeded",
        headers={"Retry-After": str(math.ceil((window + 1) * window_seconds - now))},
    )


def _client_address(request: Request) -> str:
    """The caller's address, or its /64 network in IPv6.

    A single connection is given the whole network, 2**64 addresses, and could
    otherwise start again with a full quota at every request.
    """
    host = request.client.host if request.client else "unknown"
    try:
        address = ip_address(host)
    except ValueError:
        return host
    if address.version == 4:
        return host
    if address.ipv4_mapped:
        return str(address.ipv4_mapped)
    return str(IPv6Address(int(address) >> 64 << 64))


def _identity(request: Request, api_key: ApiKey | None) -> str:
    return f"key:{api_key.id}" if api_key else f"ip:{_client_address(request)}"


def rate_limiter(request: Request, api_key: ApiKey | None = Depends(current_api_key)) -> None:
    """Fixed-window limiter.

    Each process counts on its own, so with several workers the limit is per
    worker. Authenticated callers get their key's own limit, so plans can differ
    per key.
    """
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return

    limit = api_key.rate_limit if api_key and api_key.rate_limit else settings.rate_limit_requests
    _count_request(_identity(request, api_key), limit)


def charge_extra(request: Request, api_key: ApiKey | None, amount: int) -> None:
    """Count a request that was already let in as ``amount`` more; the next ones pay for them."""
    if get_settings().rate_limit_enabled:
        _count_request(_identity(request, api_key), math.inf, amount=amount)


class CountedRoute(APIRoute):
    """Counts the requests that end before the limiter runs.

    FastAPI reads the body ahead of every dependency, so one that is not JSON or
    is too large would cost its sender nothing.
    """

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def counted(request: Request):
            try:
                return await handle(request)
            except (StarletteHTTPException, RequestValidationError):
                if not getattr(request.state, "reached_limiter", False):
                    rate_limiter(request, None)
                raise

        return counted


def reset_rate_limits() -> None:
    _counts.clear()
