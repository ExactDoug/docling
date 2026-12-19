"""OCR detection on scans with a stamped text layer (RFR review of PR #6).

Image bounds from pdfium are in the page's unrotated frame, so coverage has
to be measured against the visible page box in that same frame, not against
``get_size()``, which is rotated. An image inside a Form XObject reports its
bounds in the form's space, so the enclosing forms' matrices apply too.
"""

import ctypes
from pathlib import Path

import app as webui
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
import pytest

# 42 non-whitespace characters: more than MIN_TEXT_CHARS, fewer than
# SPARSE_TEXT_CHARS, like a Bates number plus a header line.
STAMP = "ACME-000123 CONFIDENTIAL produced 2026-12-19 page 1"


def _add_image(
    pdf: pdfium.PdfDocument,
    page: pdfium.PdfPage,
    rect: tuple[float, float, float, float],
) -> None:
    bitmap = pdfium.PdfBitmap.new_native(8, 8, pdfium_c.FPDFBitmap_BGRA)
    bitmap.fill_rect((128, 128, 128, 255), 0, 0, 8, 8)
    img = pdfium.PdfImage.new(pdf)
    img.set_bitmap(bitmap)
    x0, y0, x1, y1 = rect
    img.set_matrix(pdfium.PdfMatrix().scale(x1 - x0, y1 - y0).translate(x0, y0))
    page.insert_obj(img)


def _add_stamp(
    pdf: pdfium.PdfDocument, page: pdfium.PdfPage, x: float, y: float
) -> None:
    font = pdfium_c.FPDFText_LoadStandardFont(pdf, b"Helvetica")
    text = pdfium_c.FPDFPageObj_CreateTextObj(pdf, font, 10.0)
    wide = ctypes.create_string_buffer((STAMP + "\0").encode("utf-16-le"))
    pdfium_c.FPDFText_SetText(
        text, ctypes.cast(wide, ctypes.POINTER(pdfium_c.FPDF_WCHAR))
    )
    pdfium_c.FPDFPageObj_Transform(text, 1, 0, 0, 1, x, y)
    pdfium_c.FPDFPage_InsertObject(page, text)


def _make_pdf(
    path: Path,
    *,
    media: tuple[float, float, float, float] = (0, 0, 600, 800),
    crop: tuple[float, float, float, float] | None = None,
    image: tuple[float, float, float, float] = (0, 0, 600, 800),
    rotation: int = 0,
) -> Path:
    """One page: an image over ``image`` (unrotated frame) and a text stamp."""
    pdf = pdfium.PdfDocument.new()
    page = pdf.new_page(media[2] - media[0], media[3] - media[1])
    page.set_mediabox(*media)
    if crop is not None:
        page.set_cropbox(*crop)
    _add_image(pdf, page, image)
    _add_stamp(pdf, page, image[0] + 20, image[1] + 20)
    page.set_rotation(rotation)
    page.gen_content()
    pdf.save(path)
    return path


def _make_form_pdf(path: Path, scales: list[float]) -> Path:
    """A 600 x 800 page whose scan is drawn through nested Form XObjects.

    The scan starts as a small page that the image fills. Each scale wraps the
    page so far in a Form XObject, scaled by that factor, on a new page.
    """
    width = 600.0
    for factor in scales:
        width /= factor
    height = width * 800 / 600
    src = pdfium.PdfDocument.new()
    page = src.new_page(width, height)
    _add_image(src, page, (0, 0, width, height))
    page.gen_content()
    for factor in scales:
        width, height = width * factor, height * factor
        dest = pdfium.PdfDocument.new()
        page = dest.new_page(width, height)
        form = src.page_as_xobject(0, dest).as_pageobject()
        form.set_matrix(pdfium.PdfMatrix().scale(factor, factor))
        page.insert_obj(form)
        page.gen_content()
        src = dest
    _add_stamp(src, page, 20, 20)
    page.gen_content()
    src.save(path)
    return path


def test_stamp_has_the_intended_length() -> None:
    chars = sum(1 for c in STAMP if not c.isspace())
    assert webui.MIN_TEXT_CHARS <= chars < webui.SPARSE_TEXT_CHARS


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_rotated_stamped_scan_gets_ocr(tmp_path: Path, rotation: int) -> None:
    pdf = _make_pdf(tmp_path / "scan.pdf", rotation=rotation)
    mode, reason = webui._detect_ocr(pdf)
    assert mode is webui.OcrMode.AUTO, reason
    assert "images cover 100%" in reason


def test_stamped_scan_with_shifted_crop_box_gets_ocr(tmp_path: Path) -> None:
    # The visible box starts at (200, 200); the scan fills exactly that box.
    box = (200, 200, 800, 1000)
    pdf = _make_pdf(
        tmp_path / "scan.pdf", media=(0, 0, 1000, 1200), crop=box, image=box
    )
    mode, reason = webui._detect_ocr(pdf)
    assert mode is webui.OcrMode.AUTO, reason
    assert "images cover 100%" in reason


@pytest.mark.parametrize("rotation", [0, 90])
def test_half_page_image_keeps_ocr_off(tmp_path: Path, rotation: int) -> None:
    # A born-digital page with a figure: under 80% image, so the text layer
    # is trusted.
    pdf = _make_pdf(tmp_path / "doc.pdf", image=(0, 0, 600, 400), rotation=rotation)
    mode, reason = webui._detect_ocr(pdf)
    assert mode is webui.OcrMode.OFF, reason


@pytest.mark.parametrize("scales", [[10], [5, 2]], ids=["one form", "nested forms"])
def test_stamped_scan_inside_form_xobjects_gets_ocr(
    tmp_path: Path, scales: list[float]
) -> None:
    pdf = _make_form_pdf(tmp_path / "scan.pdf", scales)
    mode, reason = webui._detect_ocr(pdf)
    assert mode is webui.OcrMode.AUTO, reason
    assert "images cover 100%" in reason
