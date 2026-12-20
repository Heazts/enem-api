"""Storage abstraction for binary assets (question images, source PDFs).

Large binaries never go into PostgreSQL. The API depends on this interface
rather than on a concrete provider, so local disk (development) and any
S3-compatible service (production: AWS S3, Cloudflare R2, MinIO) are
interchangeable.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class StoredObject:
    key: str
    url: str
    byte_size: int
    sha256: str
    content_type: str | None = None


class Storage(ABC):
    """Content-addressed blob storage."""

    @abstractmethod
    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> StoredObject: ...

    @abstractmethod
    def get(self, key: str) -> bytes: ...

    @abstractmethod
    def exists(self, key: str) -> bool: ...

    @abstractmethod
    def url_for(self, key: str) -> str: ...

    def put_file(self, key: str, path: str | Path, *, content_type: str | None = None) -> StoredObject:
        return self.put(key, Path(path).read_bytes(), content_type=content_type)


class LocalStorage(Storage):
    """Filesystem-backed storage, served by the API under ``base_url``."""

    def __init__(self, root: str | Path = "data/assets", base_url: str = "/assets") -> None:
        self.root = Path(root)
        self.base_url = base_url.rstrip("/")
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        safe = key.strip("/").replace("..", "_")
        return self.root / safe

    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> StoredObject:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return StoredObject(
            key=key,
            url=self.url_for(key),
            byte_size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            content_type=content_type,
        )

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def url_for(self, key: str) -> str:
        return f"{self.base_url}/{key.strip('/')}"

    def copy_in(self, key: str, source: str | Path) -> StoredObject:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, path)
        data = path.read_bytes()
        return StoredObject(
            key=key, url=self.url_for(key), byte_size=len(data), sha256=hashlib.sha256(data).hexdigest()
        )


class S3Storage(Storage):
    """S3-compatible storage (AWS S3, Cloudflare R2, MinIO).

    ``boto3`` is imported lazily so the dependency is only required when this
    backend is actually selected.
    """

    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        region: str | None = None,
        public_base_url: str | None = None,
    ) -> None:
        try:
            import boto3  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError("S3Storage requires boto3. Install it with: pip install boto3") from exc

        self.bucket = bucket
        self.public_base_url = (public_base_url or "").rstrip("/")
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
        )

    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> StoredObject:
        extra = {"ContentType": content_type} if content_type else {}
        self._client.put_object(Bucket=self.bucket, Key=key, Body=data, **extra)
        return StoredObject(
            key=key,
            url=self.url_for(key),
            byte_size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            content_type=content_type,
        )

    def get(self, key: str) -> bytes:
        return self._client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self.bucket, Key=key)
            return True
        except Exception:  # noqa: BLE001 - any miss means "not there"
            return False

    def url_for(self, key: str) -> str:
        if self.public_base_url:
            return f"{self.public_base_url}/{key.strip('/')}"
        return f"s3://{self.bucket}/{key.strip('/')}"


def build_storage(settings) -> Storage:
    """Select a backend from settings, defaulting to local disk."""
    backend = (getattr(settings, "storage_backend", "local") or "local").lower()
    if backend == "s3":
        return S3Storage(
            bucket=settings.s3_bucket,
            endpoint_url=settings.s3_endpoint or None,
            access_key=settings.s3_access_key or None,
            secret_key=settings.s3_secret_key or None,
            region=getattr(settings, "s3_region", None) or None,
            public_base_url=getattr(settings, "s3_public_base_url", None),
        )
    return LocalStorage(
        root=getattr(settings, "assets_dir", "data/assets"),
        base_url=getattr(settings, "assets_base_url", "/assets"),
    )
