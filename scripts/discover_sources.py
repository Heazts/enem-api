from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup, Tag

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "https://www.gov.br/inep/pt-br/areas-de-atuacao/avaliacao-e-exames-educacionais/enem/provas-e-gabaritos"
YEARS = range(1998, 2027)
USER_AGENT = "enem-api-source-discovery/0.1 (open-source catalog; contact via repository)"

BOOKLET_RE = re.compile(
    r"(?:"
    r"(?P<day_before>[12])(?:º|o|°)?\s*Dia"
    r"|Dia\s*(?P<day_after>[12])"
    r")\s*[–-]?\s*Caderno\s*(?P<number>\d+)\s*[–-]\s*(?P<color>[^–-]+)",
    re.I,
)

# From 1998 to 2008 the ENEM was a single-day exam published as one booklet, and
# the page heading is just "Caderno Amarelo" - no day, no number. Requiring the
# modern "Nº Dia – Caderno N – Cor" shape made eleven whole editions invisible
# to the discovery, so they were reported as "no files at source" when the PDF
# is in fact published.
LEGACY_BOOKLET_RE = re.compile(r"^Caderno\s+(?P<color>[A-Za-zÀ-ÿ]+)\s*$", re.I)
APPLICATION_PATTERNS = (
    (
        "reaplicacao_ppl",
        re.compile(r"reaplica[cç][aã]o\s*/?\s*ppl|ppl\s*/?\s*reaplica[cç][aã]o", re.I),
    ),
    # "2ª aplicação" is how the 2016 page writes it: the December application
    # for candidates whose venues were occupied. Without the numeral form those
    # eight booklets fell into the preceding "Aplicação regular" section.
    ("segunda_aplicacao", re.compile(r"segunda\s+aplica[cç][aã]o|\b2\s*[ªºa°]\.?\s*aplica[cç][aã]o", re.I)),
    # 2014 holds a third application after the Reaplicação/PPL; its two booklets
    # were filed under PPL because the heading matched nothing.
    ("terceira_aplicacao", re.compile(r"terceira\s+aplica[cç][aã]o|\b3\s*[ªºa°]\.?\s*aplica[cç][aã]o", re.I)),
    # 2025: the Belém metropolitan area sat the exam on other dates (COP30).
    ("belem_ananindeua_e_marituba", re.compile(r"bel[eé]m\W+ananindeua\W+e\W+marituba", re.I)),
    ("reaplicacao", re.compile(r"reaplica[cç][aã]o", re.I)),
    ("ppl", re.compile(r"\bppl\b", re.I)),
    ("digital", re.compile(r"digital", re.I)),
    ("regular", re.compile(r"aplica[cç][aã]o\s+regular|regular", re.I)),
)
# The label an application gets when only a booklet heading names it. Without
# this the application took the whole heading as its label ("1º Dia – Caderno 1
# – Azul – Aplicação Regular"), which then named the exam.
APPLICATION_LABELS = {
    "regular": "Aplicação regular",
    "reaplicacao_ppl": "Reaplicação/PPL",
    "segunda_aplicacao": "2ª aplicação",
    "reaplicacao": "Reaplicação",
    "ppl": "PPL",
    "digital": "Aplicação digital",
    "terceira_aplicacao": "Terceira aplicação",
    "belem_ananindeua_e_marituba": "Aplicação Belém, Ananindeua e Marituba",
}
# Booklet headings follow a template that ends in "– Aplicação Regular" even
# inside another application's section (2025's Belém, Ananindeua e Marituba
# booklets), and 2019 marks a Reaplicação/PPL booklet "2ª Aplicação". These
# markers only tell a booklet apart from the regular application, so inside any
# other section the section decides.
GENERIC_BOOKLET_MARKERS = {"regular", "segunda_aplicacao"}
# A section heading that names an application no pattern above knows. Ignoring
# one filed its booklets under the previous section - 2014's "Terceira
# aplicação" under PPL, 2025's Belém application under regular - so an unknown
# one becomes an application of its own, named after the heading, with a warning.
OTHER_APPLICATION_HEADING_RE = re.compile(r"\b(?:re)?aplica[cç](?:[aã]o|[oõ]es)\b", re.I)
OTHER_APPLICATION_HEADING_MAX_CHARS = 80


def clean_catalog_text(value: str) -> str:
    replacements = {
        "Ã¡": "á",
        "Ã©": "é",
        "Ã­": "í",
        "Ã³": "ó",
        "Ãº": "ú",
        "Ã§": "ç",
        "Ã£": "ã",
        "Ãµ": "õ",
        "Ã¢": "â",
        "Ãª": "ê",
        "Ã´": "ô",
        "Ã": "í",
        "AplicaÃ§Ã£o": "Aplicação",
        "ReaplicaÃ§Ã£o": "Reaplicação",
        "Segunda AplicaÃ§Ã£o": "Segunda Aplicação",
    }
    cleaned = value
    for malformed, correct in replacements.items():
        cleaned = cleaned.replace(malformed, correct)
    return " ".join(cleaned.split())


def slugify(value: str) -> str:
    value = value.strip().lower()
    replacements = {
        "á": "a",
        "à": "a",
        "ã": "a",
        "â": "a",
        "é": "e",
        "ê": "e",
        "í": "i",
        "ó": "o",
        "ô": "o",
        "õ": "o",
        "ú": "u",
        "ç": "c",
    }
    value = "".join(replacements.get(char, char) for char in value)
    return re.sub(r"[^a-z0-9]+", "_", value).strip("_")


def application_from_heading(text: str) -> tuple[str, str] | None:
    for slug, pattern in APPLICATION_PATTERNS:
        if pattern.search(text):
            return slug, text.strip()
    return None


def other_application_from_section(text: str) -> tuple[str, str] | None:
    """An application named by a section heading that no known pattern covers."""
    text = text.strip()
    if len(text) > OTHER_APPLICATION_HEADING_MAX_CHARS or not OTHER_APPLICATION_HEADING_RE.search(text):
        return None
    slug = re.sub(r"^aplicac(?:ao|oes)_", "", slugify(text))
    if not slug:
        return None
    print(f"aviso: seção de aplicação não reconhecida tratada como aplicação própria: {text!r} -> {slug}",
          file=sys.stderr)
    return slug, text


def filename_from_url(url: str) -> str:
    name = Path(urlparse(url).path).name
    return name or "arquivo_sem_nome"


def media_type(filename: str) -> str:
    if filename.lower().endswith(".pdf"):
        return "application/pdf"
    if filename.lower().endswith(".txt"):
        return "text/plain"
    return "application/octet-stream"


def is_accessible(label: str) -> bool:
    lowered = label.lower()
    return any(
        token in lowered
        for token in (
            "ledor",
            "ampliada",
            "superampliada",
            "nvda",
            "dosvox",
            "atendimento especializado",
            "libras",
            "braile",
        )
    )


def classify_file(label: str) -> str:
    return "gabarito" if "gabarito" in label.lower() else "prova"


def _is_section_heading(node: Tag) -> bool:
    return node.name in {"h2", "h3", "h4"} or (node.name == "p" and "callout" in (node.get("class") or []))


def _links_per_heading(core: Tag) -> dict[int, list[Tag]]:
    """Map each heading to the links that belong to it, in document order.

    The pages are not laid out consistently across years. Up to 2021 the file
    links follow the booklet heading as its siblings; from 2022 the heading sits
    alone inside its own ``div`` and the links live in a *sibling div* as a
    ``<ul>``, so walking ``heading.next_sibling`` finds nothing and the whole
    year is catalogued with no files at all - which is why 2022 regular, 2022
    digital and 2023 regular had 44 booklets and zero downloads between them.

    Reading the document in order sidesteps the nesting entirely: every link
    belongs to the last heading seen before it.
    """
    links: dict[int, list[Tag]] = {}
    current: int | None = None
    for node in core.find_all(["h2", "h3", "h4", "p", "a"]):
        if _is_section_heading(node):
            current = id(node)
            links.setdefault(current, [])
            continue
        if node.name == "a" and current is not None:
            # Skip anchors that are part of the heading text itself.
            if any(_is_section_heading(p) for p in node.parents if isinstance(p, Tag)):
                continue
            links[current].append(node)
    return links


def parse_year_page(year: int, html: str) -> dict:
    page_url = f"{BASE_URL}/{year}"
    soup = BeautifulSoup(html, "html.parser")
    core = soup.select_one("#content-core") or soup
    catalogued_at = datetime.now(timezone.utc).isoformat()
    applications: dict[str, dict] = {}
    files: list[dict] = []
    current_application = ("regular", "Aplicação regular")

    content_markers = core.find_all(["h2", "h3", "h4", "p"])
    links_by_heading = _links_per_heading(core)
    for heading in content_markers:
        heading_text = clean_catalog_text(" ".join(heading.get_text(" ", strip=True).split()))
        application = application_from_heading(heading_text)
        booklet_match = BOOKLET_RE.search(heading_text)
        legacy_match = None if booklet_match else LEGACY_BOOKLET_RE.match(heading_text)
        if not booklet_match and not legacy_match and application is None and heading.name in {"h2", "h3", "h4"}:
            application = other_application_from_section(heading_text)
        if application and not booklet_match and not legacy_match:
            current_application = application
        if not booklet_match and not legacy_match:
            continue
        if booklet_match:
            day = int(booklet_match.group("day_before") or booklet_match.group("day_after"))
            booklet_number = int(booklet_match.group("number"))
            color_label = booklet_match.group("color").strip()
        else:
            # Single-day edition (1998-2008): one booklet, no day or number
            # printed. Day 1 is a statement of fact about the exam, not a guess.
            day = 1
            booklet_number = 1
            color_label = legacy_match.group("color").strip()
        color = slugify(re.split(r"\(", color_label, maxsplit=1)[0])
        if application and application[0] in GENERIC_BOOKLET_MARKERS and current_application[0] != "regular":
            application = None
        if application is None or application[0] == current_application[0]:
            application_slug, application_label = current_application
        else:
            application_slug = application[0]
            application_label = APPLICATION_LABELS.get(application_slug, application[1])
        stable_key = f"ENEM-{year}-{application_slug.upper()}-D{day}-CD{booklet_number}-{color.upper()}"
        booklet = {
            "day": day,
            "booklet_number": booklet_number,
            "color": color,
            "label": heading_text,
            "stable_key": stable_key,
            "is_accessible": is_accessible(heading_text),
            "files": [],
        }
        for anchor in links_by_heading.get(id(heading), ()):
            label = " ".join(anchor.get_text(" ", strip=True).split())
            href = anchor.get("href")
            if not href:
                continue
            url = urljoin(page_url, href)
            kind = classify_file(label)
            item = {
                "application": application_slug,
                "application_label": application_label,
                "day": day,
                "booklet_number": booklet_number,
                "color": color,
                "booklet_label": heading_text,
                "stable_key": stable_key,
                "kind": kind,
                "label": label or kind,
                "url": url,
                "source_page_url": page_url,
                "original_filename": filename_from_url(url),
                "media_type": media_type(filename_from_url(url)),
                "is_accessible": is_accessible(label) or is_accessible(heading_text),
                "catalogued_at": catalogued_at,
            }
            booklet["files"].append(item)
            files.append(item)
        applications.setdefault(
            application_slug, {"slug": application_slug, "label": application_label, "booklets": []}
        )["booklets"].append(booklet)

    essay_topics = []
    for anchor in core.find_all("a"):
        label = " ".join(anchor.get_text(" ", strip=True).split())
        if "tema da redação" in label.lower():
            href = anchor.get("href")
            if href:
                essay_topics.append(
                    {
                        "application": current_application[0],
                        "topic": None,
                        "proposal_url": urljoin(page_url, href),
                        "source_url": page_url,
                        "confirmed": False,
                        "note": (
                            "Link oficial de proposta localizado; tema textual requer "
                            "confirmação em fonte oficial de conteúdo."
                        ),
                    }
                )

    return {
        "schema_version": "1.0",
        "year": year,
        "format_version": "modern" if year >= 2009 else "legacy",
        "source_page_url": page_url,
        "source_institution": "INEP",
        "catalogued_at": catalogued_at,
        "applications": list(applications.values()),
        "files": files,
        "essay_topics": essay_topics,
    }


def fetch(url: str, client: httpx.Client) -> str:
    response = client.get(url, follow_redirects=True)
    response.raise_for_status()
    return response.text


def main() -> int:
    parser = argparse.ArgumentParser(description="Descobre arquivos oficiais do ENEM no portal do INEP.")
    parser.add_argument("--year", type=int, action="append", dest="years")
    parser.add_argument("--all", action="store_true", help="Processa todas as páginas anuais atualmente listadas.")
    parser.add_argument("--base-url", default=BASE_URL)
    args = parser.parse_args()
    years = sorted(set(args.years or (list(YEARS) if args.all or not args.years else [])))
    if not years:
        parser.error("Use --year ANO ou --all.")
    metadata_dir = ROOT / "data" / "metadata"
    metadata_dir.mkdir(parents=True, exist_ok=True)
    all_catalog = []
    with httpx.Client(timeout=30, headers={"User-Agent": USER_AGENT}) as client:
        for year in years:
            url = f"{args.base_url.rstrip('/')}/{year}"
            try:
                payload = parse_year_page(year, fetch(url, client))
            except Exception as exc:  # noqa: BLE001
                payload = {
                    "schema_version": "1.0",
                    "year": year,
                    "source_page_url": url,
                    "source_institution": "INEP",
                    "catalogued_at": datetime.now(timezone.utc).isoformat(),
                    "status": "source_unavailable",
                    "error": str(exc),
                    "applications": [],
                    "files": [],
                    "essay_topics": [],
                }
            (metadata_dir / f"{year}.json").write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            all_catalog.append(payload)
            print(f"{year}: {len(payload.get('files', []))} arquivos, status={payload.get('status', 'ok')}")
    existing_years: dict[int, dict] = {}
    catalog_path = metadata_dir / "catalog.json"
    if catalog_path.is_file():
        try:
            existing_years = {
                int(item["year"]): item
                for item in json.loads(catalog_path.read_text(encoding="utf-8")).get("years", [])
            }
        except (ValueError, KeyError, TypeError):
            existing_years = {}
    existing_years.update({int(item["year"]): item for item in all_catalog})
    merged = {
        "schema_version": "1.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_index": BASE_URL,
        "years": [existing_years[year] for year in sorted(existing_years)],
    }
    catalog_path.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
