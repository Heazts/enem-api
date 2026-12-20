"""ENEM API application entrypoint."""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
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
from app.schemas.v1 import HealthOut, ReadyOut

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

if settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )


@app.middleware("http")
async def request_context(request: Request, call_next):
    """Attach a request id and timing to every response and log line."""
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    started = time.perf_counter()
    response = await call_next(request)
    duration_ms = (time.perf_counter() - started) * 1000
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Response-Time-ms"] = f"{duration_ms:.2f}"
    logger.info(
        "request",
        extra={
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "status": response.status_code,
            "duration_ms": round(duration_ms, 2),
        },
    )
    return response


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    if isinstance(exc.detail, dict) and "error" in exc.detail:
        return JSONResponse(status_code=exc.status_code, content=exc.detail)
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": "HTTP_ERROR", "message": str(exc.detail), "details": None}},
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "Request parameters failed validation",
                "details": [{"field": ".".join(str(p) for p in e["loc"]), "message": e["msg"]} for e in exc.errors()],
            }
        },
    )


@app.get("/health", response_model=HealthOut, tags=["system"])
def health() -> HealthOut:
    return HealthOut(status="ok", version=API_VERSION)


@app.get("/ready", response_model=ReadyOut, tags=["system"])
def ready(db: Session = Depends(get_db)) -> ReadyOut:
    """Readiness probe: verifies the database actually answers."""
    try:
        db.execute(text("SELECT 1"))
        total = int(db.scalar(select(func.count(Question.id))) or 0)
        return ReadyOut(status="ready", database=True, questions_available=total)
    except Exception:  # noqa: BLE001 - probe must not raise
        return ReadyOut(status="degraded", database=False, questions_available=0)


for router in (questions.router, catalog.router, insights.router, admin.router):
    app.include_router(router, prefix="/api/v1", dependencies=[Depends(rate_limiter)])

# Question images are served from disk in the default local-storage setup.
_assets_dir = Path(settings.assets_dir)
_assets_dir.mkdir(parents=True, exist_ok=True)
app.mount(settings.assets_base_url, StaticFiles(directory=_assets_dir), name="assets")

# Browser console for inspecting the imported data. Served from the API itself
# so it shares the origin: no CORS entry to maintain and question images resolve
# against the same host. Guarded because slim deployments may omit the folder.
_web_dir = Path(__file__).resolve().parent.parent / "web"
if _web_dir.is_dir():
    app.mount("/explorer", StaticFiles(directory=_web_dir, html=True), name="explorer")


def run() -> None:  # pragma: no cover - convenience entrypoint
    import uvicorn

    uvicorn.run("app.main:app", host=settings.api_host, port=settings.api_port, reload=True)


if __name__ == "__main__":  # pragma: no cover
    run()
