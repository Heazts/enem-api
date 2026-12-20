from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx

ROOT = Path(__file__).resolve().parents[1]
ALLOWED_HOSTS = {"download.inep.gov.br", "www.gov.br", "gov.br"}
USER_AGENT = "enem-api-downloader/0.1 (open-source catalog; official sources only)"


def safe_filename(value: str) -> str:
    return "".join(char if char.isalnum() or char in ".-_" else "_" for char in value)


def allowed_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "") in ALLOWED_HOSTS


def iter_assets(metadata_dir: Path, year: int | None, kind: str):
    paths = [metadata_dir / f"{year}.json"] if year else sorted(metadata_dir.glob("[0-9][0-9][0-9][0-9].json"))
    for path in paths:
        if not path.exists():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        for asset in payload.get("files", []):
            if kind != "all" and asset.get("kind") != kind:
                continue
            yield payload.get("year"), asset


def download_one(client: httpx.Client, asset: dict, target: Path, max_bytes: int) -> dict:
    result = {"url": asset["url"], "kind": asset["kind"], "status": "error"}
    if not allowed_url(asset["url"]):
        result["error"] = "domínio não permitido"
        return result
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with client.stream("GET", asset["url"], follow_redirects=True) as response:
            response.raise_for_status()
            length = response.headers.get("content-length")
            if length and int(length) > max_bytes:
                result["error"] = f"arquivo excede MAX_DOWNLOAD_BYTES ({max_bytes})"
                return result
            digest = hashlib.sha256()
            total = 0
            temp = target.with_suffix(target.suffix + ".part")
            with temp.open("wb") as handle:
                for chunk in response.iter_bytes(1024 * 128):
                    total += len(chunk)
                    if total > max_bytes:
                        temp.unlink(missing_ok=True)
                        result["error"] = f"arquivo excede MAX_DOWNLOAD_BYTES ({max_bytes})"
                        return result
                    digest.update(chunk)
                    handle.write(chunk)
            temp.replace(target)
        result.update(status="downloaded", local_path=str(target), size_bytes=total, sha256=digest.hexdigest())
    except (httpx.HTTPError, OSError, ValueError) as exc:
        result["error"] = str(exc)
        target.with_suffix(target.suffix + ".part").unlink(missing_ok=True)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Baixa arquivos catalogados em fontes oficiais do ENEM.")
    parser.add_argument("--year", type=int)
    parser.add_argument("--kind", choices=["prova", "gabarito", "all"], default="all")
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Limita a quantidade de arquivos nesta execução; 0 = sem limite.",
    )
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--max-bytes", type=int, default=50 * 1024 * 1024)
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Desabilita a validação TLS somente quando o ambiente não possui a CA oficial.",
    )
    args = parser.parse_args()
    raw_dir = ROOT / "data" / "raw"
    metadata_dir = ROOT / "data" / "metadata"
    manifest_path = ROOT / "data" / "processed" / "download_manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest: list[dict] = []
    count = 0
    with httpx.Client(
        timeout=args.timeout,
        headers={"User-Agent": USER_AGENT},
        verify=not args.insecure,
        follow_redirects=True,
    ) as client:
        for year, asset in iter_assets(metadata_dir, args.year, args.kind):
            if args.limit and count >= args.limit:
                break
            filename = safe_filename(asset.get("original_filename") or Path(urlparse(asset["url"]).path).name)
            target = (
                raw_dir
                / str(year)
                / safe_filename(asset.get("application", "unknown"))
                / f"d{asset.get('day', 0)}_cd{asset.get('booklet_number', 0)}"
                / asset["kind"]
                / filename
            )
            if target.exists() and not args.force:
                record = {
                    "url": asset["url"],
                    "kind": asset["kind"],
                    "status": "already_present",
                    "local_path": str(target),
                }
            else:
                record = download_one(client, asset, target, args.max_bytes)
            record.update(
                {
                    "year": year,
                    "stable_key": asset.get("stable_key"),
                    "catalogued_at": asset.get("catalogued_at"),
                }
            )
            manifest.append(record)
            count += 1
            print(f"{record['status']}: {asset['url']}")
    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tls_verification": not args.insecure,
        "records": manifest,
    }
    manifest_path.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0 if all(item["status"] in {"downloaded", "already_present"} for item in manifest) else 1


if __name__ == "__main__":
    sys.exit(main())
