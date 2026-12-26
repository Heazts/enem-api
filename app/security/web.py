"""What a request may bring in and what a served page may run."""

from __future__ import annotations

import re
from base64 import b64encode
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from fastapi import status
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.v1.deps import ApiError

# The largest body the schemas accept is a review that rewrites a whole question:
# 72 000 characters, some 430 kB when each one is written as \uXXXX.
MAX_BODY_BYTES = 1024 * 1024


class BodyLimit:
    """Refuse a body above ``MAX_BODY_BYTES`` instead of keeping all of it in memory.

    The bytes are counted as they arrive, so a caller that does not declare the
    size, or lies about it, gets no further. FastAPI passes on an HTTPException
    raised here, and the answer has the envelope of every other error.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        received = 0

        async def counted() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BODY_BYTES:
                raise ApiError(
                    status.HTTP_413_CONTENT_TOO_LARGE,
                    "BODY_TOO_LARGE",
                    f"The request body may have at most {MAX_BODY_BYTES} bytes",
                )
            return message

        await self.app(scope, counted, send)


@lru_cache(maxsize=8)
def _page_policy(page: Path, _modified_ns: int) -> str:
    """Let the page run the scripts written in its file, and nothing that data brings into it."""
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", page.read_text(encoding="utf-8"), re.DOTALL)
    hashes = " ".join(f"'sha256-{b64encode(sha256(script.encode()).digest()).decode()}'" for script in scripts)
    return "; ".join(
        (
            "default-src 'none'",
            f"script-src {hashes or "'none'"}",
            "style-src 'unsafe-inline'",
            # The reader may point the page to an API at another address.
            "connect-src http: https:",
            "img-src http: https: data:",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        )
    )


class Pages(StaticFiles):
    """Static files whose HTML goes out with a Content-Security-Policy."""

    def file_response(self, full_path, stat_result, *args, **kwargs):
        response = super().file_response(full_path, stat_result, *args, **kwargs)
        page = Path(full_path)
        if page.suffix == ".html":
            response.headers["Content-Security-Policy"] = _page_policy(page, stat_result.st_mtime_ns)
        return response
