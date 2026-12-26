"""HTTP client for retrieving official INEP documents.

Two real-world problems this module solves, both discovered against the live
INEP hosts rather than assumed:

1. ``download.inep.gov.br`` serves a valid certificate for ``*.inep.gov.br``
   issued by "RNP ICPEdu GR46 OV TLS CA 2025", but it sends **only the leaf
   certificate** and omits the intermediate. Stock trust stores therefore fail
   with ``unable to get local issuer certificate``.

   The wrong fix is ``verify=False``. The right fix, implemented here, is to
   follow the leaf's Authority Information Access (AIA) extension, fetch the
   published intermediate, and build a proper chain that is then verified
   normally. TLS verification stays ON.

2. The download host intermittently resets connections (WinError 10054 /
   ECONNRESET), so every request is retried with backoff.
"""

from __future__ import annotations

import hashlib
import logging
import socket
import ssl
import time
from dataclasses import dataclass
from pathlib import Path

import certifi
import requests
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.serialization import Encoding

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/pdf,text/html,*/*",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
}

AIA_OID = "1.3.6.1.5.5.7.1.1"


class DownloadError(RuntimeError):
    pass


@dataclass(slots=True)
class FetchResult:
    url: str
    content: bytes
    status_code: int
    media_type: str | None
    sha256: str
    byte_size: int

    @property
    def is_pdf(self) -> bool:
        return self.content[:5] == b"%PDF-"


def _leaf_certificate(host: str, port: int = 443, timeout: float = 20.0) -> x509.Certificate:
    """Read the server's leaf certificate without validating it.

    Inspection only: nothing is trusted based on this. It exists solely to read
    the AIA extension so the real chain can be assembled and then verified.
    """
    ctx = ssl._create_unverified_context()  # noqa: S323 - inspection only
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as tls:
            der = tls.getpeercert(binary_form=True)
    if not der:
        raise DownloadError(f"no certificate presented by {host}")
    return x509.load_der_x509_certificate(der)


def _signed_by_known_root(cert: x509.Certificate, roots: list[x509.Certificate]) -> bool:
    """True for a CA certificate that a root of the stock store issued.

    The address it came from proves nothing: the leaf that names it was read
    without verification, and an impostor would point to a CA of its own.
    """
    try:
        if not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            return False
    except x509.ExtensionNotFound:
        return False
    for root in roots:
        if root.subject != cert.issuer:
            continue
        try:
            cert.verify_directly_issued_by(root)
        except (ValueError, TypeError, InvalidSignature):
            continue
        return True
    return False


def _ca_issuer_urls(cert: x509.Certificate) -> list[str]:
    urls: list[str] = []
    try:
        ext = cert.extensions.get_extension_for_oid(x509.ObjectIdentifier(AIA_OID))
    except x509.ExtensionNotFound:
        return urls
    for desc in ext.value:
        if desc.access_method == x509.oid.AuthorityInformationAccessOID.CA_ISSUERS:
            urls.append(desc.access_location.value)
    return urls


def build_trust_bundle(host: str, cache_path: Path) -> Path:
    """Return a CA bundle that can verify ``host``.

    Starts from certifi and appends any intermediate the server failed to send,
    fetched from the issuer URL named in the leaf certificate itself. It is only
    accepted when one of certifi's roots signed it.

    A cached bundle is used while it starts with the roots certifi has today: a
    newer certifi may have dropped one that is no longer to be trusted.
    """
    bundle = Path(certifi.where()).read_text(encoding="utf-8")
    if cache_path.exists() and cache_path.read_text(encoding="utf-8").startswith(bundle):
        return cache_path

    try:
        leaf = _leaf_certificate(host)
    except Exception as exc:  # pragma: no cover - network dependent
        # Transient failure. Fall back to the stock store for this call but do
        # NOT cache it: caching an incomplete bundle would poison every later
        # run with a permanent verification failure.
        logger.warning("could not inspect certificate for %s: %s", host, exc)
        return Path(certifi.where())

    roots = x509.load_pem_x509_certificates(bundle.encode("utf-8"))
    appended = 0
    for url in _ca_issuer_urls(leaf):
        try:
            raw = requests.get(url, headers=DEFAULT_HEADERS, timeout=30).content
            inter = (
                x509.load_pem_x509_certificate(raw)
                if raw.lstrip().startswith(b"-----")
                else x509.load_der_x509_certificate(raw)
            )
            if not _signed_by_known_root(inter, roots):
                logger.warning("ignoring the certificate at %s: no known root issued it", url)
                continue
            bundle += "\n" + inter.public_bytes(Encoding.PEM).decode("ascii")
            appended += 1
            logger.info("added intermediate CA %s", inter.subject.rfc4514_string())
        except Exception as exc:  # pragma: no cover - network dependent
            logger.warning("could not fetch intermediate from %s: %s", url, exc)

    if appended == 0:
        # Nothing to add: the stock store either already works or the failure is
        # not a missing-intermediate problem. Again, do not cache.
        return Path(certifi.where())

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(bundle, encoding="utf-8")
    return cache_path


class OfficialHttpClient:
    """Polite, verified HTTP client for official document retrieval."""

    def __init__(
        self,
        *,
        cache_dir: Path = Path("data/cache"),
        timeout: float = 120.0,
        max_retries: int = 4,
        backoff: float = 3.0,
        delay_between_requests: float = 1.0,
        max_bytes: int = 200 * 1024 * 1024,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff = backoff
        self.delay_between_requests = delay_between_requests
        self.max_bytes = max_bytes
        self._session = requests.Session()
        self._session.headers.update(DEFAULT_HEADERS)
        self._bundles: dict[str, str] = {}
        self._last_request_at = 0.0

    def _verify_for(self, url: str) -> str | bool:
        host = requests.utils.urlparse(url).hostname or ""
        if not host:
            return True
        if host not in self._bundles:
            path = build_trust_bundle(host, self.cache_dir / f"{host}.pem")
            self._bundles[host] = str(path)
        return self._bundles[host]

    def _forget_bundle(self, url: str) -> None:
        """Have the bundle of a host built again: its site may have changed issuer."""
        host = requests.utils.urlparse(url).hostname or ""
        self._bundles.pop(host, None)
        (self.cache_dir / f"{host}.pem").unlink(missing_ok=True)

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < self.delay_between_requests:
            time.sleep(self.delay_between_requests - elapsed)
        self._last_request_at = time.monotonic()

    def fetch(self, url: str, *, referer: str | None = None) -> FetchResult:
        headers = dict(DEFAULT_HEADERS)
        if referer:
            headers["Referer"] = referer

        last_error: Exception | None = None

        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            try:
                response = self._session.get(
                    url, headers=headers, timeout=self.timeout, verify=self._verify_for(url), stream=True
                )
                response.raise_for_status()

                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_content(64 * 1024):
                    total += len(chunk)
                    if total > self.max_bytes:
                        raise DownloadError(f"{url} exceeds max_bytes={self.max_bytes}")
                    chunks.append(chunk)
                content = b"".join(chunks)

                return FetchResult(
                    url=url,
                    content=content,
                    status_code=response.status_code,
                    media_type=response.headers.get("Content-Type"),
                    sha256=hashlib.sha256(content).hexdigest(),
                    byte_size=len(content),
                )
            except Exception as exc:  # noqa: BLE001 - retried below
                last_error = exc
                if isinstance(exc, requests.exceptions.SSLError):
                    self._forget_bundle(url)
                logger.warning("fetch attempt %s/%s failed for %s: %s", attempt, self.max_retries, url, exc)
                if attempt < self.max_retries:
                    time.sleep(self.backoff * attempt)

        raise DownloadError(f"failed to fetch {url}: {last_error}") from last_error

    def download_to(self, url: str, destination: Path, *, referer: str | None = None) -> FetchResult:
        """Download a PDF. Anything else, and half a file, never gets its name."""
        result = self.fetch(url, referer=referer)
        if not result.is_pdf:
            raise DownloadError(f"{url} answered with something that is not a PDF ({result.media_type})")
        destination.parent.mkdir(parents=True, exist_ok=True)
        partial = destination.with_name(destination.name + ".part")
        partial.write_bytes(result.content)
        partial.replace(destination)
        return result

    def close(self) -> None:
        self._session.close()
