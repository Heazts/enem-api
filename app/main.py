"""ENEM API application entrypoint."""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.v1 import admin, catalog, insights, questions
from app.api.v1.deps import rate_limiter
from app.config import get_settings
from app.database.session import get_db, init_db
from app.models.entities import Question
from app.schemas.v1 import ErrorResponse, HealthOut, ReadyOut
from app.security.web import BodyLimit, Pages

logger = logging.getLogger("enem_api")
settings = get_settings()

API_VERSION = "1.0.0"


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="ENEM API",
    version=API_VERSION,
    description=(
        "API REST aberta de questões, provas e gabaritos do ENEM, construída a partir dos "
        "documentos oficiais publicados pelo INEP.\n\n"
        "**Princípios**\n\n"
        "- Nenhum dado é inventado. Informação não disponível é `null`.\n"
        "- Toda questão é rastreável até o PDF oficial, com hash SHA-256 e página de origem "
        "(`GET /api/v1/questions/{id}/source`).\n"
        "- Gabaritos vêm exclusivamente dos documentos oficiais e são armazenados por idioma, "
        "porque o bloco de língua estrangeira do 1º dia tem gabaritos diferentes para inglês e "
        "espanhol.\n"
        "- Classificações automáticas nunca são apresentadas como oficiais: cada uma carrega "
        "`classification_method` e `confidence_score`.\n\n"
        "Projeto independente, sem afiliação com o INEP ou o MEC."
    ),
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)


def _error(status_code: int, code: str, message: str, details=None, headers=None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "details": details}},
        headers=headers,
    )


# Added first, and so inside request_context: its refusal gets the same headers as the rest.
app.add_middleware(BodyLimit)


@app.middleware("http")
async def request_context(request: Request, call_next):
    """Attach a request id, timing and the security headers to every response, errors included."""
    request_id = request.headers.get("X-Request-ID", "")
    if not request_id or len(request_id) > 100 or not request_id.isprintable():
        request_id = str(uuid.uuid4())
    started = time.perf_counter()
    if "\x00" in request.scope["path"] or b"%00" in request.scope["query_string"]:
        # PostgreSQL has no way to store or compare this character.
        response = _error(422, "VALIDATION_ERROR", "The NUL character is not allowed in the URL")
    else:
        try:
            response = await call_next(request)
        except Exception:
            # The path is quoted because it may hold line breaks.
            logger.exception("unhandled error on %s %r (request %s)", request.method, request.url.path, request_id)
            response = _error(500, "INTERNAL_ERROR", "Unexpected error", {"request_id": request_id})
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Response-Time-ms"] = f"{(time.perf_counter() - started) * 1000:.2f}"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    if "X-API-Key" in request.headers:
        # A shared cache does not know that this header decides who may see the answer.
        response.headers["Cache-Control"] = "no-store"
    return response


# Added after request_context, and so around it: a browser can only read an error
# that carries the CORS headers too.
if settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
        allow_headers=["*"],
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    if isinstance(exc.detail, dict) and "error" in exc.detail:
        return JSONResponse(status_code=exc.status_code, content=exc.detail, headers=exc.headers)
    return _error(exc.status_code, "HTTP_ERROR", str(exc.detail), headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return _error(
        422,
        "VALIDATION_ERROR",
        "Request parameters failed validation",
        [{"field": ".".join(str(p) for p in e["loc"]), "message": e["msg"]} for e in exc.errors()],
    )


@app.head("/health", include_in_schema=False)
@app.get("/health", response_model=HealthOut, tags=["system"])
def health() -> HealthOut:
    return HealthOut(status="ok", version=API_VERSION)


@app.head("/ready", include_in_schema=False)
@app.get(
    "/ready",
    response_model=ReadyOut,
    responses={503: {"model": ReadyOut, "description": "The database does not answer"}},
    tags=["system"],
)
def ready(response: Response, db: Session = Depends(get_db)) -> ReadyOut:
    """Readiness probe: verifies the database actually answers."""
    try:
        db.execute(text("SELECT 1"))
        total = int(db.scalar(select(func.count(Question.id))) or 0)
        return ReadyOut(status="ready", database=True, questions_available=total)
    except Exception as exc:  # noqa: BLE001 - probe must not raise
        logger.warning("not ready, the database does not answer: %s", exc)
        response.status_code = 503
        return ReadyOut(status="degraded", database=False, questions_available=0)


ERROR_RESPONSES = {
    401: {"model": ErrorResponse, "description": "API key missing, invalid or revoked"},
    404: {"model": ErrorResponse, "description": "Not found"},
    413: {"model": ErrorResponse, "description": "Request body too large"},
    422: {"model": ErrorResponse, "description": "Invalid parameters"},
    429: {
        "model": ErrorResponse,
        "description": "Rate limit exceeded",
        "headers": {"Retry-After": {"description": "Seconds until the next window", "schema": {"type": "integer"}}},
    },
}

for router in (questions.router, catalog.router, insights.router, admin.router):
    app.include_router(router, prefix="/api/v1", dependencies=[Depends(rate_limiter)], responses=ERROR_RESPONSES)

# Question images are served from disk in the default local-storage setup.
_assets_dir = Path(settings.assets_dir)
_assets_dir.mkdir(parents=True, exist_ok=True)
app.mount(settings.assets_base_url, StaticFiles(directory=_assets_dir), name="assets")

# Browser console for inspecting the imported data. Served from the API itself
# so it shares the origin: no CORS entry to maintain and question images resolve
# against the same host. Guarded because slim deployments may omit the folder.
_web_dir = Path(__file__).resolve().parent.parent / "web"
if _web_dir.is_dir():
    app.mount("/explorer", Pages(directory=_web_dir, html=True), name="explorer")


def run() -> None:  # pragma: no cover - convenience entrypoint
    import uvicorn

    uvicorn.run("app.main:app", host=settings.api_host, port=settings.api_port)


if __name__ == "__main__":  # pragma: no cover
    run()
