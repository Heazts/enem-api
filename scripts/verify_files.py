from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx

ROOT = Path(__file__).resolve().parents[1]
ALLOWED_HOSTS = {"download.inep.gov.br", "www.gov.br", "gov.br"}
USER_AGENT = "enem-api-source-verifier/0.1 (official-source validation)"


def assets(metadata_dir: Path, year: int | None):
    paths = [metadata_dir / f"{year}.json"] if year else sorted(metadata_dir.glob("[0-9][0-9][0-9][0-9].json"))
    for path in paths:
        if not path.exists():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        yield from ((payload.get("year"), item) for item in payload.get("files", []))


def verify(client: httpx.Client, url: str) -> dict:
    result = {"url": url, "checked_at": datetime.now(timezone.utc).isoformat()}
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "") not in ALLOWED_HOSTS:
        result.update(status="blocked", error="domínio ou esquema não permitido")
        return result
    try:
        response = client.head(url, follow_redirects=True)
        if response.status_code in {403, 405}:
            response = client.get(url, headers={"Range": "bytes=0-1023"}, follow_redirects=True)
        result.update(
            status="ok" if response.is_success else "broken",
            http_status=response.status_code,
            final_url=str(response.url),
            content_type=response.headers.get("content-type"),
            content_length=response.headers.get("content-length"),
        )
    except httpx.HTTPError as exc:
        result.update(status="error", error=str(exc))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Verifica links de fontes oficiais catalogadas.")
    parser.add_argument("--year", type=int)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args()
    output_path = ROOT / "data" / "processed" / "source_verification.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    records = []
    with httpx.Client(timeout=args.timeout, headers={"User-Agent": USER_AGENT}) as client:
        for index, (year, asset) in enumerate(assets(ROOT / "data" / "metadata", args.year)):
            if args.limit and index >= args.limit:
                break
            record = verify(client, asset["url"])
            record.update({"year": year, "kind": asset.get("kind"), "stable_key": asset.get("stable_key")})
            records.append(record)
            print(f"{record['status']}: {asset['url']}")
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total": len(records),
        "ok": sum(item["status"] == "ok" for item in records),
        "broken": sum(item["status"] in {"broken", "error", "blocked"} for item in records),
        "records": records,
    }
    output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0 if payload["broken"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
