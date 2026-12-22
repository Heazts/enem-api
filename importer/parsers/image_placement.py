"""How a page shows each of its images: where, how much of it and which way up.

A PDF can place a whole scanned sheet and show one corner of it, cut by a
clipping path. The box PyMuPDF reports for that image is the one of the sheet,
so a figure printed at the foot of a page seems to start at its top - and is
filed under another question. It can place the same sheet again on that page, to
show another corner. And it can store a picture upside down and turn it as it
draws it. Running the page through the rendering engine tells every drawing with
both boxes, the one the image fills and the part the page lets through, and the
matrix that says how the image is turned.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import pymupdf
from PIL.Image import Transpose
from pymupdf import mupdf

# How far, in points, two descriptions of the box of one drawing may be apart.
SAME_BOX_TOLERANCE = 1.5


@dataclass(slots=True)
class PlacedImage:
    """One drawing of an image on a page, in page coordinates."""

    size: tuple[int, int]  # width and height of the stored image, in pixels
    area: pymupdf.Rect  # what the whole image would cover
    visible: pymupdf.Rect  # the part the page shows; empty when it shows none
    matrix: pymupdf.Matrix  # from the unit square of the image to the page

    def fills(self, box: pymupdf.Rect) -> bool:
        return max(abs(a - b) for a, b in zip(self.area, box, strict=True)) <= SAME_BOX_TOLERANCE

    @property
    def visible_fraction(self) -> float:
        whole = self.area.width * self.area.height
        if self.visible.is_empty or whole <= 0:
            return 0.0
        return min(1.0, self.visible.width * self.visible.height / whole)

    @property
    def visible_pixels(self) -> pymupdf.IRect:
        """The visible part, in pixels of the image as it is stored."""
        width, height = self.size
        seen = self.visible * ~self.matrix
        box = pymupdf.IRect(
            math.floor(seen.x0 * width + 0.01),
            math.floor(seen.y0 * height + 0.01),
            math.ceil(seen.x1 * width - 0.01),
            math.ceil(seen.y1 * height - 0.01),
        )
        return box & pymupdf.IRect(0, 0, width, height)

    @property
    def turns(self) -> list[Transpose]:
        """What makes the stored image look the way the page draws it."""
        turns = []
        across, down = self.matrix.a, self.matrix.d
        if abs(self.matrix.b) > abs(self.matrix.a):  # lying on its side
            turns.append(Transpose.TRANSPOSE)
            across, down = self.matrix.c, self.matrix.b
        if across < 0:
            turns.append(Transpose.FLIP_LEFT_RIGHT)
        if down < 0:
            turns.append(Transpose.FLIP_TOP_BOTTOM)
        return turns


class _ImageRecorder(mupdf.FzDevice2):
    """A drawing surface that only takes note of the images it is asked to draw."""

    def __init__(self) -> None:
        super().__init__()
        self.use_virtual_fill_image()
        self.use_virtual_fill_image_mask()
        self.drawn: list[tuple[tuple[int, int], pymupdf.Matrix, pymupdf.Rect]] = []

    def _record(self, image, ctm) -> None:
        # The engine keeps the clipping in force, whatever set it: a path, a
        # form's box, a mask or text.
        clip = mupdf.ll_fz_device_current_scissor(self.m_internal)
        matrix = pymupdf.Matrix(ctm.a, ctm.b, ctm.c, ctm.d, ctm.e, ctm.f)
        self.drawn.append(((image.w, image.h), matrix, pymupdf.Rect(clip.x0, clip.y0, clip.x1, clip.y1)))

    def fill_image(self, ctx, image, ctm, alpha, color_params) -> None:
        self._record(image, ctm)

    def fill_image_mask(self, ctx, image, ctm, colorspace, color, alpha, color_params) -> None:
        self._record(image, ctm)


def placed_images(page: pymupdf.Page) -> list[PlacedImage]:
    """Every drawing of an image on the page, in drawing order."""
    recorder = _ImageRecorder()
    mupdf.fz_run_page(page.this, recorder, mupdf.FzMatrix(), mupdf.FzCookie())
    mupdf.fz_close_device(recorder)
    placed = []
    for size, matrix, clip in recorder.drawn:
        area = pymupdf.Rect(0, 0, 1, 1) * matrix
        placed.append(PlacedImage(size=size, area=area, visible=area & page.rect & clip, matrix=matrix))
    return placed
