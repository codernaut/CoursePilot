"""Figure extraction in the parsers: PDF pictures and vector diagrams, PPTX pictures, DOCX inline
pictures, skipped formats and the per-document limits. Everything is generated in code."""

import io
import struct

import pymupdf
import pytest
from docx import Document as DocxDocument
from pptx import Presentation
from pptx.util import Inches

from app.ingestion.parsers import ParsedFigure, ParseLimits, parse_document
from app.ingestion.parsers import figures as figures_module
from app.ingestion.parsers import pdf as pdf_module
from app.ingestion.parsers.figures import (
    FigureCollector,
    encode_image_bytes,
    image_size,
    link_to_chunk,
)
from tests.figure_docs import make_figure_docx, make_figure_pdf, make_figure_pptx, make_png

ON = ParseLimits(figures_enabled=True)


def _png_header(width: int, height: int) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", width, height)
    )


def test_figures_are_off_by_default() -> None:
    parsed = parse_document("pdf", make_figure_pdf(), ParseLimits())
    assert parsed.figures == []


def test_pdf_raster_and_vector_figures_without_logo_or_icon() -> None:
    parsed = parse_document("pdf", make_figure_pdf(), ON)
    by_page = {f.page: f for f in parsed.figures}
    assert sorted(p for p in by_page if p is not None) == [
        1,
        2,
    ]  # raster on 1, vector flow chart on 2; no logo, no icon
    raster, vector = by_page[1], by_page[2]
    assert raster.caption and raster.caption.startswith("Figure 1")
    assert vector.caption and vector.caption.startswith("Figure 2")
    for figure in parsed.figures:
        assert figure.png.startswith(b"\x89PNG")  # re-encoded, never the original bytes
        pix = pymupdf.Pixmap(figure.png)
        assert (pix.width, pix.height) == (figure.width, figure.height)
        assert max(figure.width, figure.height) <= 1600
        assert pix.alpha == 0
    assert raster.width == 300 and raster.height == 200  # the embedded picture, decoded as is
    assert vector.width >= 150 and vector.height >= 150  # a clip of the page


def test_pdf_logo_on_few_pages_is_kept_but_repeated_logo_is_dropped() -> None:
    few = parse_document("pdf", make_figure_pdf(pages=2, raster_page=None, vector_page=None), ON)
    assert len(few.figures) == 2 and {f.page for f in few.figures} == {1, 2}
    many = parse_document("pdf", make_figure_pdf(pages=5, raster_page=None, vector_page=None), ON)
    assert many.figures == []


def test_min_px_and_count_and_byte_limits() -> None:
    strict = ParseLimits(figures_enabled=True, figure_min_px=400)
    assert parse_document("pdf", make_figure_pdf(), strict).figures == []  # the 300 px picture
    one = ParseLimits(figures_enabled=True, figure_max_per_document=1)
    assert len(parse_document("pdf", make_figure_pdf(), one).figures) == 1
    tiny = ParseLimits(figures_enabled=True, figure_max_bytes=100)
    assert parse_document("pdf", make_figure_pdf(), tiny).figures == []


def test_pdf_without_drawings_or_pictures_has_no_figures() -> None:
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 100), "Only text on this page, nothing else to see.")
    parsed = parse_document("pdf", bytes(doc.tobytes()), ON)
    assert parsed.figures == []


def test_pptx_pictures_per_slide() -> None:
    parsed = parse_document("pptx", make_figure_pptx(), ON)
    assert len(parsed.figures) == 1  # the 40 px icon on slide 2 is too small
    figure = parsed.figures[0]
    assert figure.slide_number == 1 and figure.page is None
    assert figure.caption == "Figure 3: The heap as a tree"
    assert figure.png.startswith(b"\x89PNG") and (figure.width, figure.height) == (320, 240)


def test_docx_inline_picture_with_caption_and_anchor() -> None:
    parsed = parse_document("docx", make_figure_docx(), ON)
    assert len(parsed.figures) == 1
    figure = parsed.figures[0]
    assert figure.page is None and figure.slide_number is None
    assert figure.heading_path == ("Heaps",)
    assert figure.caption == "Figure 4: A heap drawn as a tree"
    assert figure.anchor and figure.anchor.endswith("root of the tree.")


def test_formats_that_cannot_be_decoded_are_skipped() -> None:
    assert encode_image_bytes(b"not an image at all", 10) is None
    assert encode_image_bytes(b"\x01\x00\x00\x00\x20\x00\x00\x00EMF" + bytes(64), 10) is None
    assert encode_image_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'/>", 10) is None
    assert encode_image_bytes(_png_header(300, 300) + b"truncated", 10) is None  # corrupt data


def test_decompression_bomb_is_refused_before_decoding() -> None:
    assert image_size(_png_header(60000, 60000)) == (60000, 60000)
    assert encode_image_bytes(_png_header(60000, 60000), 10) is None


def test_encode_downscales_and_strips_alpha() -> None:
    big = encode_image_bytes(make_png(2400, 1200), 10)
    assert big is not None and (big[1], big[2]) == (1600, 800)
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 200), True)
    pix.clear_with(128)
    alpha = encode_image_bytes(bytes(pix.tobytes("png")), 10)
    assert alpha is not None and pymupdf.Pixmap(alpha[0]).alpha == 0


def test_collector_dedupes_same_place_and_caps() -> None:
    collector = FigureCollector(ParseLimits(figures_enabled=True, figure_max_per_document=2))
    encoded = encode_image_bytes(make_png(200, 200), 10)
    other = encode_image_bytes(make_png(200, 200, (1, 2, 3)), 10)
    third = encode_image_bytes(make_png(200, 200, (9, 9, 9)), 10)
    assert encoded and other and third
    collector.add(encoded, page=1)
    collector.add(encoded, page=1)  # same picture, same place
    collector.add(other, page=2)
    collector.add(third, page=3)
    figures = collector.finalize()
    assert [f.page for f in figures] == [1, 2]


class _Chunk:
    def __init__(self, ordinal: int, text: str, section_path: str | None) -> None:
        self.ordinal, self.text, self.section_path = ordinal, text, section_path


def _figure(**kw: object) -> ParsedFigure:
    base: dict[str, object] = {"png": b"x", "width": 1, "height": 1, "sha256": "s"}
    base.update(kw)
    return ParsedFigure(**base)  # type: ignore[arg-type]


def test_link_to_chunk_by_anchor_then_section() -> None:
    chunks = [
        _Chunk(0, "Intro text.\n\nA binary heap keeps the largest item.", "Heaps"),
        _Chunk(1, "A binary heap keeps the largest item.\n\nMore heap text.", "Heaps"),
        _Chunk(2, "Dijkstra uses a queue.", "Graphs"),
    ]
    # the anchor is in the overlap of chunks 0 and 1: the later chunk wins
    assert link_to_chunk(_figure(anchor="keeps the largest item."), chunks) == 1
    assert link_to_chunk(_figure(anchor="not there", heading_path=("Graphs",)), chunks) == 2
    assert link_to_chunk(_figure(heading_path=("Missing",)), chunks) is None
    assert link_to_chunk(_figure(page=3), chunks) is None  # PDF figures are found by page


def test_transparent_areas_become_white_not_black() -> None:
    pix = pymupdf.Pixmap(pymupdf.csRGB, 200, 200, bytes([0, 0, 0, 0]) * 40000, True)
    encoded = encode_image_bytes(bytes(pix.tobytes("png")), 10)
    assert encoded is not None
    flat = pymupdf.Pixmap(encoded[0])
    assert flat.alpha == 0 and flat.pixel(100, 100) == (255, 255, 255)


# --- review fixes: bounded figure work -------------------------------------------------------


def _count_decodes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    real = figures_module.encode_image_bytes

    def counting(data: bytes, min_px: int) -> tuple[bytes, int, int] | None:
        calls.append(len(data))
        return real(data, min_px)

    monkeypatch.setattr(figures_module, "encode_image_bytes", counting)
    return calls


def test_pptx_same_picture_many_times_is_decoded_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _count_decodes(monkeypatch)
    prs = Presentation()
    png = make_png(400, 300)
    for number in range(3):
        slide = prs.slides.add_slide(prs.slide_layouts[5])
        slide.shapes.title.text = f"Slide {number}"
        for _ in range(7):
            slide.shapes.add_picture(io.BytesIO(png), Inches(1), Inches(2), Inches(2))
    out = io.BytesIO()
    prs.save(out)
    parsed = parse_document("pptx", out.getvalue(), ON)
    assert len(calls) == 1  # 21 picture shapes, one decode
    assert sorted(f.slide_number for f in parsed.figures if f.slide_number) == [1, 2, 3]
    assert len({f.sha256 for f in parsed.figures}) == 1


def test_docx_same_picture_many_times_is_decoded_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _count_decodes(monkeypatch)
    doc = DocxDocument()
    doc.add_heading("Heaps", level=1)
    png = make_png(400, 300)
    for i in range(15):
        doc.add_paragraph(f"Paragraph {i} about heaps.")
        doc.add_picture(io.BytesIO(png))
    out = io.BytesIO()
    doc.save(out)
    parsed = parse_document("docx", out.getvalue(), ON)
    assert len(calls) == 1
    assert parsed.sections  # the text is there


@pytest.mark.parametrize(
    ("kind", "data"),
    [("pdf", make_figure_pdf()), ("pptx", make_figure_pptx()), ("docx", make_figure_docx())],
)
def test_figure_time_budget_spent_keeps_the_text(
    monkeypatch: pytest.MonkeyPatch, kind: str, data: bytes
) -> None:
    monkeypatch.setattr(figures_module, "FIGURE_TIME_SHARE", -1.0)  # budget already over
    parsed = parse_document(kind, data, ON)
    assert parsed.figures == []
    assert parsed.sections


def test_pdf_page_with_too_many_drawings_is_not_clustered(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    shape = page.new_shape()
    for i in range(pdf_module.MAX_DRAWINGS_PER_PAGE + 100):
        x, y = (i % 60) * 9, (i // 60) * 9
        shape.draw_rect(pymupdf.Rect(x, y, x + 6, y + 6))
        shape.finish(color=(0, 0, 0), width=0.2)  # one path each
    shape.commit()

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("get_drawings must not run on a page with that many paths")

    monkeypatch.setattr(pymupdf.Page, "get_drawings", forbidden)
    assert pdf_module._vector_clusters(page, 150) == []


def test_pdf_image_dictionary_over_the_pixel_limit_is_not_decoded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(figures_module, "MAX_SOURCE_PIXELS", 10_000)
    monkeypatch.setattr(pdf_module, "MAX_SOURCE_PIXELS", 10_000)
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_image(pymupdf.Rect(50, 50, 350, 250), stream=make_png(300, 200))
    image = page.get_images(full=True)[0]
    assert pdf_module._xref_pixels(doc, int(image[0])) == 300 * 200

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("must not be decoded")

    monkeypatch.setattr(pymupdf, "Pixmap", forbidden)
    assert pdf_module._decode_image(doc, image, 150) is None
