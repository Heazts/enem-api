"""Figures are served the way the page shows them.

The 2010 booklets place whole scanned A4 sheets on the page and show, through a
clipping path, the one figure a question needs. Read by the box of the sheet, the
figure starts at the top of the page and went to whichever question is there.
The same sheet can be drawn again on that page to show another figure. Other
booklets store a picture upside down and turn it while drawing, or store it as
amounts of black ink, which taken for light make a negative.
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import replace
from pathlib import Path

import pymupdf
import pytest
from PIL import Image
from sqlalchemy import select

from app.core.storage import LocalStorage
from app.models.entities import Question, QuestionAlternative, QuestionAsset, Source, SourceDocument
from importer.extractors.question_extractor import QuestionExtractor
from importer.parsers.image_placement import PlacedImage
from importer.parsers.pdf_document import PdfDocumentParser
from importer.pipeline import BookletTarget, ImportPipeline, ImportStats

PAGE = pymupdf.Rect(0, 0, 580, 780)
GREY, RED = (200, 200, 200), (220, 20, 20)

# The sheet covers most of the page; the page shows only the figure of the last
# question of the second column.
SHEET = pymupdf.Rect(40, 60, 540, 760)
SHOWN = pymupdf.Rect(300, 500, 500, 600)
UPRIGHT = "500 0 0 700 40 20"  # the matrix that draws an image on SHEET


def _sheet(shown: pymupdf.Rect = SHOWN, sheet: pymupdf.Rect = SHEET) -> pymupdf.Pixmap:
    """A grey scan, two pixels per point, that is red where the page shows it."""
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, int(sheet.width * 2), int(sheet.height * 2)), False)
    pixmap.set_rect(pixmap.irect, GREY)
    pixmap.set_rect(((shown - (sheet.x0, sheet.y0, sheet.x0, sheet.y0)) * 2).irect, RED)
    return pixmap


def _shades(mode: str = "RGB") -> Image.Image:
    """A picture in which no two places look the same."""
    down = Image.linear_gradient("L").resize((500, 700))
    across = Image.linear_gradient("L").rotate(90).resize((500, 700))
    return Image.merge("RGB", (down, across, Image.new("L", down.size, 90))).convert(mode)


def _encoded(picture: Image.Image, file_format: str) -> bytes:
    out = io.BytesIO()
    picture.save(out, format=file_format, quality=95)
    return out.getvalue()


def _booklet(
    path: Path,
    *,
    clip: pymupdf.Rect | None = SHOWN,
    again: tuple[pymupdf.Rect, ...] = (),
    pages: int = 8,
    picture: bytes | None = None,
    matrix: str = UPRIGHT,
    keys: dict[str, str] | None = None,
    samples: bytes | None = None,
    under: str = "",
) -> Path:
    """Two questions per column on every page, and the scan on page 3.

    ``clip`` is the window the scan is drawn through, and ``again`` holds the
    windows of its further drawings. ``keys`` and ``samples`` replace what the
    PDF says of the image and the pixels it holds, and ``under`` is drawn before it.
    """
    doc = pymupdf.open()
    number = 0
    for _ in range(pages):
        page = doc.new_page(width=PAGE.width, height=PAGE.height)
        for x in (37, 297):
            for y in (80, 420):
                number += 1
                page.insert_text((x, y), f"QUESTÃO {number}", fontsize=8)
                page.insert_text((x, y + 20), f"Enunciado da questão {number}, longo o bastante.", fontsize=8)
                for row, letter in enumerate("ABCDE"):
                    option = f"{letter} opção {letter} da questão {number}."
                    page.insert_text((x, y + 200 + 15 * row), option, fontsize=8)
    page = doc[2]
    image_xref = page.insert_image(SHEET, stream=picture or _sheet().tobytes("png"))
    if samples is not None:
        doc.update_stream(image_xref, samples)
    for key, value in (keys or {}).items():
        doc.xref_set_key(image_xref, key, value)
    drawing_xref = page.get_contents()[-1]
    drawing = doc.xref_stream(drawing_xref).decode()
    assert f"{UPRIGHT} cm" in drawing
    drawings = []
    for shown in (clip, *again):
        # PDF coordinates grow upwards.
        window = "" if shown is None else f"{shown.x0} {PAGE.height - shown.y1} {shown.width} {shown.height} re W n"
        drawings.append(f"q {window} {under}\n{drawing.replace(UPRIGHT, matrix)}\nQ")
    doc.update_stream(drawing_xref, "\n".join(drawings).encode())
    doc.save(path)
    doc.close()
    return path


def _read(path: Path) -> tuple[list, dict]:
    parsed = PdfDocumentParser(glyph_recovery=False).parse(path)
    return parsed.images, {q.number: q for q in QuestionExtractor().extract(parsed)}


def test_figure_cut_from_a_scan_goes_to_the_question_beside_it(tmp_path):
    images, questions = _read(_booklet(tmp_path / "exam.pdf"))

    assert len(images) == 1
    # Page 3 holds questions 9 and 10 on the left, 11 and 12 on the right.
    assert [number for number, q in questions.items() if q.images] == [12]


def test_every_drawing_of_a_scan_is_a_figure(tmp_path):
    """2010, day 1: one sheet drawn twice on page 27, each time for another figure."""
    left = pymupdf.Rect(60, 150, 200, 250)
    images, questions = _read(_booklet(tmp_path / "exam.pdf", again=(left, left)))

    assert [(image.width, image.height) for image in images] == [(400, 200), (280, 200)], "the repeated one counts once"
    assert {number: len(q.images) for number, q in questions.items() if q.images} == {9: 1, 12: 1}
    assert len({image.name for image in images}) == 2


@pytest.mark.parametrize("second", [pymupdf.Rect(60, 150, 130, 248), SHEET])
def test_pictures_of_the_same_size_are_not_taken_for_each_other(tmp_path, second):
    """Side by side, or one printed over the other as in 2013 PPL, day 1."""
    path = _booklet(tmp_path / "exam.pdf", clip=None, picture=_encoded(_shades(), "PNG"))
    alike = _encoded(_shades().transpose(Image.Transpose.FLIP_LEFT_RIGHT), "PNG")
    with pymupdf.open(path) as doc:
        doc[2].insert_image(second, stream=alike)
        doc.save(tmp_path / "two.pdf")
    images, _ = _read(tmp_path / "two.pdf")

    assert [round(image.x0) for image in images] == [40, second.x0]
    assert len({image.sha256 for image in images}) == 2
    assert _farthest_from_page(tmp_path / "two.pdf", images[1]) <= 6


def test_figures_are_listed_the_way_they_are_read(tmp_path):
    """Whatever the order the page draws them in: down the column, left to right within a row."""
    row = [pymupdf.Rect(300, 600, 380, 660), pymupdf.Rect(400, 598, 480, 660)]
    path = _booklet(tmp_path / "exam.pdf", clip=row[1], again=(row[0], pymupdf.Rect(300, 500, 400, 580)))
    (question,) = [q for q in _read(path)[1].values() if q.images]

    assert [(round(image.x0), round(image.y0)) for image in question.images] == [(300, 500), (300, 600), (400, 598)]


def test_only_the_visible_part_of_the_scan_is_served(tmp_path):
    path = _booklet(tmp_path / "exam.pdf")
    image = _read(path)[0][0]
    with pymupdf.open(path) as doc:
        stream = doc.extract_image(image.xref)

    assert (image.width, image.height) == (SHOWN.width * 2, SHOWN.height * 2)
    assert [round(value) for value in (image.x0, image.y0, image.x1, image.y1)] == list(SHOWN)
    shown = pymupdf.Pixmap(image.data)
    assert {shown.pixel(x, y) for x in (0, shown.width - 1) for y in (0, shown.height - 1)} == {RED}
    # Derived from the stream the PDF embeds, and says so.
    assert (image.ext, image.rendered_reason) == ("png", "clip:400x200+520+880")
    assert image.sha256 == hashlib.sha256(stream["image"]).hexdigest()


def test_image_is_placed_by_what_shows_of_it_even_when_it_is_served_whole(tmp_path):
    """2023, day 1: the hidden top edge of a poster reached into the question above."""
    # The sheet starts at y=60, above the marker of question 9 at y=80.
    clip = pymupdf.Rect(40, 100, 540, 760)
    images, questions = _read(_booklet(tmp_path / "exam.pdf", clip=clip))

    assert images[0].rendered_reason is None
    assert images[0].y0 == pytest.approx(100, abs=1)
    assert [number for number, q in questions.items() if q.images] == [9]


@pytest.mark.parametrize(
    "clip",
    [
        pymupdf.Rect(5, 5, 30, 40),  # outside the sheet
        pymupdf.Rect(300, 500, 500, 500.4),  # a sliver
    ],
)
def test_scan_the_page_does_not_show_is_ignored(tmp_path, clip):
    images, questions = _read(_booklet(tmp_path / "exam.pdf", clip=clip))

    assert images == []
    assert not any(q.images for q in questions.values())


@pytest.mark.parametrize("clip", [None, pymupdf.Rect(42, 62, 538, 758)])
def test_image_shown_whole_keeps_its_original_bytes(tmp_path, clip):
    """A frame that trims a hair off the border is no reason to touch the image."""
    image = _read(_booklet(tmp_path / "exam.pdf", clip=clip))[0][0]

    assert (image.width, image.height) == (SHEET.width * 2, SHEET.height * 2)
    assert image.rendered_reason is None


def _farthest_from_page(path: Path, image) -> int:
    """The largest difference of colour between the served figure and the printed page."""
    with pymupdf.open(path) as doc:
        box = pymupdf.Rect(image.x0, image.y0, image.x1, image.y1)
        printed = doc[image.page - 1].get_pixmap(clip=box, matrix=pymupdf.Matrix(2, 2))
    served = Image.open(io.BytesIO(image.data)).convert("RGB").resize((printed.width, printed.height))
    points = [
        (printed.width * across // 20, printed.height * down // 20)
        for across in range(1, 20, 2)
        for down in range(1, 20, 2)
    ]
    return max(
        abs(a - b) for point in points for a, b in zip(served.getpixel(point), printed.pixel(*point), strict=True)
    )


@pytest.mark.parametrize("clip", [None, SHOWN])
@pytest.mark.parametrize(
    ("matrix", "note"),
    [
        ("500 0 0 -700 40 720", "drawn:flipped"),
        ("-500 0 0 700 540 20", "drawn:mirrored"),
        ("-500 0 0 -700 540 720", "drawn:mirrored-flipped"),  # half a turn
        ("0 -700 500 0 40 720", "drawn:sideways-mirrored"),  # a quarter turn to the right
        ("0 700 -500 0 540 20", "drawn:sideways-flipped"),  # and to the left
    ],
)
def test_figure_is_served_the_way_the_page_turns_it(tmp_path, matrix, note, clip):
    """1999 and 2012 store figures upside down and draw them with a negative height."""
    path = _booklet(tmp_path / "exam.pdf", clip=clip, matrix=matrix, picture=_encoded(_shades(), "PNG"))
    (image,) = _read(path)[0]

    assert _farthest_from_page(path, image) <= 6
    assert image.ext == "png"
    assert image.rendered_reason.split(",")[-1] == note
    assert ("clip:" in image.rendered_reason) is (clip is not None)
    assert (image.width, image.height) == Image.open(io.BytesIO(image.data)).size


def test_slightly_tilted_figure_is_left_alone(tmp_path):
    """2021, day 1: a comic pasted a degree off the straight."""
    path = _booklet(tmp_path / "exam.pdf", clip=None, matrix="500 9 -12 700 40 20")

    assert _read(path)[0][0].rendered_reason is None


BLACK_INK = "[/Separation /Black /DeviceCMYK <</FunctionType 2 /Domain [0 1] /C0 [0 0 0 0] /C1 [0 0 0 1] /N 1>>]"


def test_jpeg_that_stores_amounts_of_ink_is_not_served_as_a_negative(tmp_path):
    """2012 and 2013: one component, like a grey image, but 255 is black."""
    photo = _encoded(_shades("L"), "JPEG")
    path = _booklet(tmp_path / "exam.pdf", clip=None, picture=photo, keys={"ColorSpace": BLACK_INK})
    (image,) = _read(path)[0]

    assert _farthest_from_page(path, image) <= 6
    assert (image.ext, image.rendered_reason) == ("png", "colorspace:Separation")


@pytest.mark.parametrize("decode", ["[0 1]", "[1 0]"])
def test_stencil_is_served_as_the_ink_it_leaves_on_the_page(tmp_path, decode):
    """2021, day 1: a comic stored as the places where the page gets black ink."""
    drawing = _shades("L").point(lambda value: 255 if value > 128 else 0).convert("1")
    path = _booklet(
        tmp_path / "exam.pdf",
        clip=None,
        picture=_encoded(drawing, "PNG"),
        samples=drawing.tobytes(),
        keys={"ImageMask": "true", "ColorSpace": "null", "BitsPerComponent": "1", "Decode": decode},
    )
    (image,) = _read(path)[0]

    assert _farthest_from_page(path, image) <= 20  # its edges are drawn again
    assert (image.ext, image.rendered_reason) == ("png", "stencil")
    assert Image.open(io.BytesIO(image.data)).convert("L").getextrema() == (0, 255)


def test_stencil_in_white_ink_is_not_served_as_a_negative(tmp_path):
    """2009, day 2: a scan painted black first, then the white of its paper through a stencil."""
    drawing = Image.new("1", (500, 700), 1)
    drawing.paste(0, (100, 100, 200, 300))
    path = _booklet(
        tmp_path / "exam.pdf",
        clip=None,
        picture=_encoded(drawing, "PNG"),
        samples=drawing.tobytes(),
        keys={"ImageMask": "true", "ColorSpace": "null", "BitsPerComponent": "1", "Decode": "[1 0]"},
        under="0 0 0 rg 40 20 500 700 re f 1 1 1 rg",
    )
    (image,) = _read(path)[0]

    shown = Image.open(io.BytesIO(image.data)).convert("L")
    assert _farthest_from_page(path, image) <= 6
    assert shown.getpixel((150, 200)) < 5, "the drawing is black"
    assert shown.getpixel((400, 600)) > 250, "on white paper"


def test_grey_jpeg_keeps_its_original_bytes(tmp_path):
    photo = _encoded(_shades("L"), "JPEG")
    path = _booklet(tmp_path / "exam.pdf", clip=None, picture=photo)
    (image,) = _read(path)[0]

    assert _farthest_from_page(path, image) <= 6
    assert (image.data, image.rendered_reason) == (photo, None)


@pytest.mark.parametrize(
    ("matrix", "expected"),
    [
        (pymupdf.Matrix(100, 0, 0, 200, 0, 0), (0, 0, 50, 25)),
        (pymupdf.Matrix(100, 0, 0, -200, 0, 200), (0, 75, 50, 100)),  # drawn upside down
        (pymupdf.Matrix(-100, 0, 0, 200, 100, 0), (50, 0, 100, 25)),  # drawn mirrored
        (pymupdf.Matrix(0, 200, -100, 0, 100, 0), (0, 50, 25, 100)),  # a quarter turn
    ],
)
def test_visible_pixels_follow_the_way_the_image_is_drawn(matrix, expected):
    area, visible = pymupdf.Rect(0, 0, 100, 200), pymupdf.Rect(0, 0, 50, 50)
    placed = PlacedImage(size=(100, 100), area=area, visible=visible, matrix=matrix)

    assert tuple(placed.visible_pixels) == expected
    assert placed.visible_fraction == pytest.approx(0.125)


@pytest.fixture
def stored(clean_db, tmp_path):
    """Question 12 as read from the booklet, its row in the database and a way to store its figures."""
    db = clean_db
    source = Source(organization="INEP", slug="inep-image-test", is_official=True)
    db.add(source)
    db.flush()
    document = SourceDocument(source_id=source.id, url="https://example.invalid/prova.pdf", kind="prova", year=2010)
    question = Question(year=2010, application="regular", content_hash="0" * 64)
    db.add_all([document, question])
    db.flush()
    db.add_all(QuestionAlternative(question_id=question.id, letter=letter) for letter in "ABCDE")
    db.flush()
    pipeline = ImportPipeline(db, storage=LocalStorage(tmp_path / "assets", "/assets"))
    target = BookletTarget(
        year=2010,
        application="regular",
        application_label=None,
        day=2,
        booklet_number=5,
        color="amarelo",
        label=None,
        stable_key="ENEM-2010-REGULAR-D2-CD5-AMARELO",
    )

    def store(extracted) -> list[QuestionAsset]:
        pipeline._store_assets(
            question=question,
            extracted=extracted,
            prova_doc=document,
            target=target,
            stats=ImportStats(booklet=target.stable_key),
        )
        db.commit()
        db.expire_all()
        return list(db.scalars(select(QuestionAsset).order_by(QuestionAsset.position)))

    return db, question, _read(_booklet(tmp_path / "exam.pdf"))[1][12], store


def test_import_replaces_a_scan_that_was_stored_whole(stored):
    db, question, reading, store = stored
    whole = QuestionAsset(question_id=question.id, hash=reading.images[0].sha256, file_url="/assets/whole.png")
    db.add(whole)
    db.commit()
    whole_id = whole.id

    (asset,) = store(reading)

    assert asset.id != whole_id
    assert (asset.width, asset.height, asset.render_note) == (400, 200, "clip:400x200+520+880")
    assert asset.file_url.endswith(f"/q012-pt-BR-{reading.images[0].name}.png")
    assert reading.images[0].name not in {whole.file_url, asset.hash[:12]}, "not the file of the whole scan"
    assert [again.id for again in store(reading)] == [asset.id], "a second import has nothing to change"


def test_two_figures_cut_from_one_scan_are_two_pictures(stored):
    db, _, reading, store = stored
    first = reading.images[0]
    second = replace(first, width=90, height=60, rendered_reason="clip:90x60+0+0")
    reading.images = [first, second]
    for alternative, image in zip(reading.alternatives, reading.images, strict=False):
        alternative.image = image

    assets = store(reading)

    assert len({asset.file_url for asset in assets}) == 2
    paired = select(QuestionAlternative.letter, QuestionAlternative.asset_id).where(
        QuestionAlternative.asset_id.is_not(None)
    )
    assert sorted(db.execute(paired).tuples()) == [("A", assets[0].id), ("B", assets[1].id)]
