"""Discovery tests: the INEP pages are not laid out the same way every year."""

from __future__ import annotations

from scripts.discover_sources import parse_year_page

# Layout used up to 2021: the file links follow the booklet heading as siblings.
SIBLING_LAYOUT = """
<div id="content-core">
  <h3>Aplicação regular</h3>
  <p class="callout">1º Dia – Caderno 1 – Azul – Aplicação Regular</p>
  <ul>
    <li><a href="/enem/2021_PV_D1_CD1.pdf">Prova</a></li>
    <li><a href="/enem/2021_GB_D1_CD1.pdf">Gabarito</a></li>
  </ul>
</div>
"""

# Layout used from 2022: the heading sits alone inside its own div and the links
# live in a sibling div, so walking the heading's siblings finds nothing.
NESTED_LAYOUT = """
<div id="content-core">
  <h3>Aplicação regular</h3>
  <div class="row">
    <div class="col"><p class="callout">1º Dia – Caderno 1 – Azul – Aplicação Regular</p></div>
    <div class="col">
      <ul>
        <li><a href="/enem/2022_PV_D1_CD1.pdf">Prova</a></li>
        <li><a href="/enem/2022_GB_D1_CD1.pdf">Gabarito</a></li>
      </ul>
    </div>
  </div>
</div>
"""


def _files(payload: dict) -> dict[str, str]:
    return {f["kind"]: f["url"] for f in payload["files"]}


def test_sibling_layout_is_still_read():
    files = _files(parse_year_page(2021, SIBLING_LAYOUT))
    assert files["prova"].endswith("2021_PV_D1_CD1.pdf")
    assert files["gabarito"].endswith("2021_GB_D1_CD1.pdf")


def test_nested_layout_is_read_too():
    """From 2022 the links are in a sibling div, not after the heading.

    Missing this catalogued 44 booklets across 2022 and 2023 with no files at
    all, so two whole regular editions were never downloaded.
    """
    files = _files(parse_year_page(2022, NESTED_LAYOUT))
    assert files["prova"].endswith("2022_PV_D1_CD1.pdf")
    assert files["gabarito"].endswith("2022_GB_D1_CD1.pdf")


def test_links_are_attributed_to_the_nearest_preceding_booklet():
    """Two booklets in a row must not pool their files together."""
    html = """
    <div id="content-core">
      <p class="callout">1º Dia – Caderno 1 – Azul – Aplicação Regular</p>
      <div><ul><li><a href="/a_CD1.pdf">Prova</a></li></ul></div>
      <p class="callout">1º Dia – Caderno 2 – Amarelo – Aplicação Regular</p>
      <div><ul><li><a href="/a_CD2.pdf">Prova</a></li></ul></div>
    </div>
    """
    payload = parse_year_page(2022, html)
    per_booklet = {
        b["stable_key"]: [f["url"] for f in b["files"]] for app in payload["applications"] for b in app["booklets"]
    }
    assert per_booklet["ENEM-2022-REGULAR-D1-CD1-AZUL"] == ["https://www.gov.br/a_CD1.pdf"]
    assert per_booklet["ENEM-2022-REGULAR-D1-CD2-AMARELO"] == ["https://www.gov.br/a_CD2.pdf"]


# 1998-2008: the ENEM was a single-day exam and the page names one booklet with
# no day and no number.
LEGACY_LAYOUT = """
<div id="content-core">
  <p class="callout">Caderno Amarelo</p>
  <ul><li><a href="/educacao_basica/enem/provas/2005/2005_amarela.pdf">Prova</a></li></ul>
</div>
"""


def test_single_day_editions_are_discovered():
    """Requiring "Nº Dia – Caderno N – Cor" hid eleven whole editions.

    They were reported as "no files at source" when the PDF is published.
    """
    payload = parse_year_page(2005, LEGACY_LAYOUT)
    booklets = [b for app in payload["applications"] for b in app["booklets"]]

    assert len(booklets) == 1
    assert booklets[0]["stable_key"] == "ENEM-2005-REGULAR-D1-CD1-AMARELO"
    assert booklets[0]["day"] == 1
    assert _files(payload)["prova"].endswith("2005_amarela.pdf")


def test_legacy_pattern_does_not_swallow_modern_headings():
    """ "1º Dia – Caderno 1 – Azul" must keep its day and number."""
    payload = parse_year_page(2021, SIBLING_LAYOUT)
    booklets = [b for app in payload["applications"] for b in app["booklets"]]

    assert booklets[0]["stable_key"] == "ENEM-2021-REGULAR-D1-CD1-AZUL"
    assert booklets[0]["booklet_number"] == 1


def test_2010_regular_heading_with_day_after_word_is_discovered():
    html = """
    <div id="content-core">
      <h3>Aplicação regular</h3>
      <p class="callout">Dia 1 - Caderno 1 - Azul – Aplicação regular</p>
      <ul>
        <li><a href="/2010/PV_D1_CD1.pdf">Prova</a></li>
        <li><a href="/2010/GB_D1_CD1.pdf">Gabarito</a></li>
      </ul>
    </div>
    """
    payload = parse_year_page(2010, html)
    booklets = [booklet for app in payload["applications"] for booklet in app["booklets"]]
    assert [booklet["stable_key"] for booklet in booklets] == ["ENEM-2010-REGULAR-D1-CD1-AZUL"]
    assert set(_files(payload)) == {"prova", "gabarito"}


def test_2010_reapplication_heading_without_day_separator_is_discovered():
    html = """
    <div id="content-core">
      <h3>Segunda aplicação</h3>
      <p class="callout">1º Dia Caderno 1 – Azul – Reaplicação/PPL</p>
      <ul><li><a href="/2010/PV_reaplicacao_D1_CD1.pdf">Prova</a></li></ul>
    </div>
    """
    payload = parse_year_page(2010, html)
    booklet = payload["applications"][0]["booklets"][0]
    assert booklet["stable_key"] == "ENEM-2010-REAPLICACAO_PPL-D1-CD1-AZUL"
