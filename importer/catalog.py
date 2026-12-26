"""Reads the discovered INEP catalogue into concrete import targets.

The catalogue under ``data/metadata`` is produced by the discovery step. It is
the single source of truth for which booklets exist and where their files live;
no URL is ever constructed by guessing a naming pattern.

The one exception is ``data/metadata/errata.json``: a hand-curated list of links
the INEP page publishes under the wrong booklet. An entry only replaces a link
while the page still publishes exactly that wrong link, names a file on the
official host, pins its SHA-256, and records the evidence that the file is the
booklet's own (its letters agree with the other colours' official keys).
Rediscovery rewrites the year files but never the errata.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from importer.pipeline import BookletTarget

logger = logging.getLogger(__name__)

DEFAULT_METADATA_DIR = Path("data/metadata")
ERRATA_FILENAME = "errata.json"
OFFICIAL_HOSTS = ("download.inep.gov.br",)
# Compared with how the address starts, not with the host a parser finds in it:
# for "https://other\@download.inep.gov.br/" urllib and requests find different ones.
OFFICIAL_PREFIXES = tuple(f"https://{host}/" for host in OFFICIAL_HOSTS)


# A link on the INEP page is written "http//download.inep.gov.br/..." - the
# colon is missing - so resolving it against the page base yields
# "http://http//download.inep.gov.br/...", whose host is literally "http".
# Repairing it is not guessing a URL: the address is the one the page publishes,
# with a typo in its scheme.
DOUBLED_SCHEME_RE = re.compile(r"^(https?)://(https?)//(.+)$", re.IGNORECASE)


def _repair_url(url: str) -> str:
    match = DOUBLED_SCHEME_RE.match(url)
    if match:
        repaired = f"{match.group(2).lower()}://{match.group(3)}"
        logger.info("repairing malformed catalogue URL %s -> %s", url, repaired)
        url = repaired
    # A few links of the page are plain http, to a host that serves https.
    for host in OFFICIAL_HOSTS:
        url = url.replace(f"http://{host}/", f"https://{host}/", 1)
    return url


def _first_url(files: list[dict], kind: str) -> str | None:
    for item in files:
        if item.get("kind") == kind and item.get("url"):
            url = _repair_url(item["url"])
            if not url.startswith(OFFICIAL_PREFIXES):
                raise ValueError(f"{kind} {url} is not on an official INEP host")
            return url
    return None


def load_errata(metadata_dir: Path = DEFAULT_METADATA_DIR) -> list[dict]:
    """Return the curated link corrections, validated; an absent file means none."""
    path = Path(metadata_dir) / ERRATA_FILENAME
    if not path.exists():
        return []
    entries = json.loads(path.read_text(encoding="utf-8")).get("entries", [])
    for entry in entries:
        missing = [
            field
            for field in (
                "year",
                "stable_key",
                "kind",
                "published_url",
                "corrected_url",
                "sha256",
                "reason",
                "evidence",
            )
            if not entry.get(field)
        ]
        if missing:
            raise ValueError(f"erratum for {entry.get('stable_key')} lacks {', '.join(missing)}")
        if entry["kind"] != "gabarito":
            raise ValueError(f"erratum for {entry['stable_key']}: only gabarito links can be corrected")
        if not entry["corrected_url"].startswith(OFFICIAL_PREFIXES):
            raise ValueError(
                f"erratum for {entry['stable_key']}: {entry['corrected_url']} is not an official INEP host"
            )
        if not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]):
            raise ValueError(f"erratum for {entry['stable_key']}: sha256 must be 64 lowercase hex digits")
    return entries


def load_year(year: int, *, metadata_dir: Path = DEFAULT_METADATA_DIR) -> list[BookletTarget]:
    path = Path(metadata_dir) / f"{year}.json"
    if not path.exists():
        raise FileNotFoundError(f"no catalogue for {year} at {path}. Run: python -m importer discover --year {year}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    errata = [entry for entry in load_errata(metadata_dir) if entry["year"] == year]
    return targets_from_year_payload(payload, errata=errata)


def _apply_errata(targets: list[BookletTarget], errata: list[dict]) -> None:
    by_key = {target.stable_key: target for target in targets}
    for entry in errata:
        target = by_key.get(entry["stable_key"])
        if target is None:
            logger.warning("erratum for %s matches no catalogued booklet; ignored", entry["stable_key"])
            continue
        if target.gabarito_url != entry["published_url"]:
            # The page no longer publishes the wrong link (INEP fixed it, or
            # changed it again). Whatever it publishes now wins; the erratum is
            # stale and must be reviewed, never applied on top of a new link.
            logger.warning(
                "erratum for %s is stale: the page now links %s, not %s; ignored",
                entry["stable_key"],
                target.gabarito_url,
                entry["published_url"],
            )
            continue
        target.gabarito_url = entry["corrected_url"]
        target.gabarito_sha256 = entry["sha256"]
        target.gabarito_erratum = {
            "published_url": entry["published_url"],
            "corrected_url": entry["corrected_url"],
            "reason": entry["reason"],
            "evidence": entry["evidence"],
        }


ACCESSIBLE_MARKERS = ("ledor", "acessivel", "acessível", "ampliada", "superampliada", "braille")


def _accessible_variant(url: str) -> str | None:
    """Return the accessibility marker in a file name, if any.

    INEP publishes adapted booklets (``..._ledor.pdf``) alongside the standard
    one under the same catalogue entry, so both carry the same stable key. They
    are different documents and must not be merged into one booklet - left
    unhandled, the two sets of questions land in the same booklet and its
    question count doubles.
    """
    name = url.rsplit("/", 1)[-1].lower()
    for marker in ACCESSIBLE_MARKERS:
        if marker in name:
            return marker
    return None


def targets_from_year_payload(payload: dict, *, errata: list[dict] | None = None) -> list[BookletTarget]:
    year = payload["year"]
    source_page_url = payload.get("source_page_url")
    targets: list[BookletTarget] = []
    used_keys: set[str] = set()

    for application in payload.get("applications", []):
        app_slug = application.get("slug") or "regular"
        app_label = application.get("label")
        for booklet in application.get("booklets", []):
            files = booklet.get("files", [])
            prova_url = _first_url(files, "prova")
            gabarito_url = _first_url(files, "gabarito")
            if not prova_url:
                continue

            stable_key = booklet["stable_key"]
            variant = _accessible_variant(prova_url)
            is_accessible = bool(booklet.get("is_accessible")) or variant is not None
            if variant:
                stable_key = f"{stable_key}-{variant.upper()}"
            if stable_key in used_keys:
                # Same key, different file: keep both but make the key unique so
                # their questions do not pile into a single booklet.
                suffix = prova_url.rsplit("/", 1)[-1].rsplit(".", 1)[0].upper()[-12:]
                stable_key = f"{stable_key}-{suffix}"
            used_keys.add(stable_key)

            targets.append(
                BookletTarget(
                    year=year,
                    application=app_slug,
                    application_label=app_label,
                    day=booklet.get("day"),
                    booklet_number=booklet.get("booklet_number"),
                    color=booklet.get("color"),
                    label=booklet.get("label"),
                    stable_key=stable_key,
                    prova_url=prova_url,
                    gabarito_url=gabarito_url,
                    source_page_url=source_page_url,
                    is_accessible=is_accessible,
                )
            )
    if errata:
        _apply_errata(targets, errata)
    return _drop_redundant_accessible(targets)


def _drop_redundant_accessible(targets: list[BookletTarget]) -> list[BookletTarget]:
    """Skip accessibility booklets that only restate a standard booklet.

    A ``ledor`` or ``ampliada`` booklet is the same exam re-typeset for
    candidates who need it. Its questions are therefore the same questions, but
    the different layout changes the extracted text just enough that the content
    hash no longer matches, so they land as a second copy of every question
    instead of as extra occurrences of the existing ones. Measured over the
    corpus that was 2 221 of 10 608 questions - 21% of the dataset were
    duplicates, and in the later years they were being published.

    They are still imported when nothing else covers that day, so the rule
    removes redundancy without ever costing coverage.
    """
    covered = {(t.application, t.day) for t in targets if not t.is_accessible}
    kept, dropped = [], []
    for target in targets:
        if target.is_accessible and (target.application, target.day) in covered:
            dropped.append(target.stable_key)
        else:
            kept.append(target)
    if dropped:
        logger.info(
            "skipping %s accessibility booklet(s) already covered by a standard booklet: %s",
            len(dropped),
            ", ".join(sorted(dropped)[:5]) + ("..." if len(dropped) > 5 else ""),
        )
    return kept


def available_years(metadata_dir: Path = DEFAULT_METADATA_DIR) -> list[int]:
    years: list[int] = []
    for path in sorted(Path(metadata_dir).glob("*.json")):
        if path.stem.isdigit():
            years.append(int(path.stem))
    return years


def catalogued_years_with_files(metadata_dir: Path = DEFAULT_METADATA_DIR) -> list[int]:
    """Years whose catalogue actually contains at least one exam PDF."""
    years: list[int] = []
    for year in available_years(metadata_dir):
        try:
            if load_year(year, metadata_dir=metadata_dir):
                years.append(year)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("skipping catalogue for %s: %s", year, exc)
    return years
