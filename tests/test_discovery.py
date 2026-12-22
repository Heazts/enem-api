"""Discovery tests: the INEP pages are not laid out the same way every year."""

from __future__ import annotations

import json

import httpx
import pytest

from scripts.discover_sources import parse_year_page, update_year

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


def test_2016_second_application_written_with_a_numeral_is_its_own_application():
    html = """
    <div id="content-core">
      <h3>Aplicação regular</h3>
      <p class="callout">1º Dia - Caderno 1 - Azul – Aplicação regular</p>
      <ul><li><a href="/2016/PV_D1_CD1.pdf">Prova</a></li></ul>
      <p class="callout">1º Dia - Caderno 1 - Azul – 2ª aplicação</p>
      <ul><li><a href="/2016/P2_01_AZUL.pdf">Prova</a></li></ul>
    </div>
    """
    payload = parse_year_page(2016, html)

    applications = {app["slug"]: app for app in payload["applications"]}
    assert set(applications) == {"regular", "segunda_aplicacao"}
    assert applications["regular"]["label"] == "Aplicação regular"
    assert applications["segunda_aplicacao"]["label"] == "2ª aplicação"
    assert applications["segunda_aplicacao"]["booklets"][0]["stable_key"] == "ENEM-2016-SEGUNDA_APLICACAO-D1-CD1-AZUL"


def test_second_application_marker_inside_another_application_keeps_the_section():
    """2019 marks a superampliada booklet "2ª Aplicação" inside the Reaplicação/PPL section."""
    html = """
    <div id="content-core">
      <h3>Reaplicação/PPL</h3>
      <p class="callout">2º Dia – Caderno 5 – Amarelo (Superampliada) – 2ª Aplicação</p>
      <ul><li><a href="/2019/PPL_D2_CD5_SUPER.pdf">Prova</a></li></ul>
    </div>
    """
    payload = parse_year_page(2019, html)

    assert [app["slug"] for app in payload["applications"]] == ["reaplicacao_ppl"]


def test_application_label_comes_from_the_section_not_the_booklet_heading():
    payload = parse_year_page(2021, SIBLING_LAYOUT)

    assert payload["applications"][0]["label"] == "Aplicação regular"
    assert {f["application_label"] for f in payload["files"]} == {"Aplicação regular"}


def test_2025_belem_section_is_its_own_application_despite_regular_booklet_headings():
    """The booklets under "Aplicação BELÉM, ANANINDEUA E MARITUBA" end in "– Aplicação Regular"."""
    html = """
    <div id="content-core">
      <h2>Aplicação regular</h2>
      <p class="callout">1º Dia – Caderno 1 – Azul – Aplicação Regular</p>
      <ul><li><a href="/2025/2025_PV_impresso_D1_CD1.pdf">Prova</a></li></ul>
      <h3>Aplicação BELÉM, ANANINDEUA E MARITUBA</h3>
      <p class="callout">1º Dia – Caderno 1 – Azul – Aplicação Regular</p>
      <ul><li><a href="/2025/2025_PV_impresso_D3_CD1.pdf">Prova</a></li></ul>
      <h3>Reaplicação</h3>
      <p class="callout">1º Dia – Caderno 1 – Azul – Reaplicação</p>
      <ul><li><a href="/2025/2025_PV_impresso_D5_CD1.pdf">Prova</a></li></ul>
    </div>
    """
    payload = parse_year_page(2025, html)

    keys = {app["slug"]: [b["stable_key"] for b in app["booklets"]] for app in payload["applications"]}
    assert keys == {
        "regular": ["ENEM-2025-REGULAR-D1-CD1-AZUL"],
        "belem_ananindeua_e_marituba": ["ENEM-2025-BELEM_ANANINDEUA_E_MARITUBA-D1-CD1-AZUL"],
        "reaplicacao": ["ENEM-2025-REAPLICACAO-D1-CD1-AZUL"],
    }


def test_2014_third_application_is_not_filed_under_ppl():
    html = """
    <div id="content-core">
      <h3>Reaplicação/PPL</h3>
      <p class="callout">1º Dia – Caderno 3 – Branco – Reaplicação/PPL</p>
      <ul><li><a href="/2014/2014_PPL_PV_D1_CD3.pdf">Prova</a></li></ul>
      <h3>Terceira aplicação</h3>
      <p class="callout">1º Dia – Caderno 3 – Branco – Terceira aplicação</p>
      <ul><li><a href="/2014/2014_PV_terceira_aplicacao_D1_CD3.pdf">Prova</a></li></ul>
    </div>
    """
    payload = parse_year_page(2014, html)

    assert [(app["slug"], app["booklets"][0]["stable_key"]) for app in payload["applications"]] == [
        ("reaplicacao_ppl", "ENEM-2014-REAPLICACAO_PPL-D1-CD3-BRANCO"),
        ("terceira_aplicacao", "ENEM-2014-TERCEIRA_APLICACAO-D1-CD3-BRANCO"),
    ]


def test_an_unknown_application_section_becomes_its_own_application_with_a_warning(capsys):
    html = """
    <div id="content-core">
      <h2>Aplicação regular</h2>
      <p class="callout">1º Dia – Caderno 1 – Azul – Aplicação Regular</p>
      <ul><li><a href="/2030/PV_D1_CD1.pdf">Prova</a></li></ul>
      <h3>Aplicação Porto Alegre e Canoas</h3>
      <p class="callout">1º Dia – Caderno 1 – Azul – Aplicação Regular</p>
      <ul><li><a href="/2030/PV_D3_CD1.pdf">Prova</a></li></ul>
    </div>
    """
    payload = parse_year_page(2030, html)

    assert [app["slug"] for app in payload["applications"]] == ["regular", "porto_alegre_e_canoas"]
    assert payload["applications"][1]["label"] == "Aplicação Porto Alegre e Canoas"
    assert "porto_alegre_e_canoas" in capsys.readouterr().err


def test_a_paragraph_that_mentions_an_application_does_not_open_a_section():
    html = """
    <div id="content-core">
      <h2>Aplicação regular</h2>
      <p>Aplicação das provas nos dias 9 e 16 de novembro.</p>
      <p class="callout">1º Dia – Caderno 1 – Azul – Aplicação Regular</p>
      <ul><li><a href="/2030/PV_D1_CD1.pdf">Prova</a></li></ul>
    </div>
    """
    payload = parse_year_page(2030, html)

    assert [app["slug"] for app in payload["applications"]] == ["regular"]


def _client(status: int, html: str = "") -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(status, text=html)))


def test_the_catalogue_of_a_year_is_saved(tmp_path):
    assert update_year(2021, client=_client(200, SIBLING_LAYOUT), metadata_dir=tmp_path)
    saved = json.loads((tmp_path / "2021.json").read_text(encoding="utf-8"))
    assert [item["kind"] for item in saved["files"]] == ["prova", "gabarito"]


@pytest.mark.parametrize("client", [_client(503), _client(200, "<div id='content-core'><p>Em manutenção</p></div>")])
def test_a_page_that_cannot_be_read_does_not_erase_the_saved_catalogue(client, tmp_path, capsys):
    """A failed read used to be saved as a year without files, over the good one."""
    update_year(2021, client=_client(200, SIBLING_LAYOUT), metadata_dir=tmp_path)
    before = (tmp_path / "2021.json").read_bytes()

    assert not update_year(2021, client=client, metadata_dir=tmp_path)
    assert (tmp_path / "2021.json").read_bytes() == before
    assert "não foi alterado" in capsys.readouterr().err
