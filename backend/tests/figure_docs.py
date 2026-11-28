"""Documents with figures, generated in code (our own content) for the figure tests."""

import io

import pymupdf
from docx import Document as DocxDocument
from pptx import Presentation
from pptx.util import Inches


def make_png(
    width: int = 300, height: int = 200, color: tuple[int, int, int] = (200, 40, 40)
) -> bytes:
    """A white PNG with a coloured inner box (two colours give two different images)."""
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height), False)
    pix.clear_with(255)
    inner = pymupdf.IRect(width // 4, height // 4, width * 3 // 4, height * 3 // 4)
    pix.set_rect(inner, color)
    return bytes(pix.tobytes("png"))


def make_figure_pdf(
    *,
    pages: int = 5,
    raster_page: int | None = 1,
    vector_page: int | None = 2,
    icon_page: int | None = 3,
    logo: bool = True,
) -> bytes:
    """A PDF with body text on every page, a "Figure 1" picture on ``raster_page``, a vector flow
    chart (boxes and arrows) on ``vector_page``, a tiny icon on ``icon_page`` and the same logo
    on every page."""
    doc = pymupdf.open()
    picture = make_png(300, 200, (30, 90, 200))
    logo_png = make_png(200, 200, (10, 160, 60))
    icon = make_png(40, 40, (0, 0, 0))
    for number in range(1, pages + 1):
        page = doc.new_page(width=595, height=842)
        page.insert_textbox(
            pymupdf.Rect(72, 120, 523, 190),
            f"Page {number}. A binary heap keeps the largest item at the root of the tree.",
            fontsize=11,
        )
        if logo:
            page.insert_image(pymupdf.Rect(500, 10, 560, 70), stream=logo_png)
        if number == raster_page:
            page.insert_image(pymupdf.Rect(72, 200, 372, 400), stream=picture)
            page.insert_text((72, 420), "Figure 1: Heap overview picture", fontsize=10)
        if number == vector_page:
            boxes = page.new_shape()
            for x, y in ((100, 250), (100, 350), (100, 450), (320, 350)):
                boxes.draw_rect(pymupdf.Rect(x, y, x + 140, y + 50))
            boxes.finish(color=(0, 0, 0), fill=(0.9, 0.9, 1.0), width=1)
            arrows = page.new_shape()
            arrows.draw_line((170, 300), (170, 350))
            arrows.draw_line((170, 400), (170, 450))
            arrows.draw_line((240, 375), (320, 375))
            arrows.finish(color=(0, 0, 0), width=1.5)
            boxes.commit()
            arrows.commit()
            page.insert_text((100, 540), "Figure 2: Flow of the heap algorithm", fontsize=10)
        if number == icon_page:
            page.insert_image(pymupdf.Rect(72, 600, 112, 640), stream=icon)
    data = doc.tobytes()
    doc.close()
    return bytes(data)


def make_figure_pptx() -> bytes:
    """Slide 1: a title, a picture and a caption; slide 2: only a small icon."""
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = "Heap shape"
    slide.shapes.add_picture(io.BytesIO(make_png(320, 240)), Inches(1), Inches(2), Inches(4))
    caption = slide.shapes.add_textbox(Inches(1), Inches(5.5), Inches(5), Inches(0.5))
    caption.text_frame.text = "Figure 3: The heap as a tree"
    second = prs.slides.add_slide(prs.slide_layouts[5])
    second.shapes.title.text = "Icons"
    second.shapes.add_picture(io.BytesIO(make_png(40, 40)), Inches(1), Inches(2), Inches(1))
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


def make_figure_docx() -> bytes:
    """A heading, a paragraph, an inline picture, its caption, then a second section."""
    doc = DocxDocument()
    doc.add_heading("Heaps", level=1)
    doc.add_paragraph("A binary heap keeps the largest item at the root of the tree.")
    doc.add_picture(io.BytesIO(make_png(320, 240, (90, 30, 160))))
    doc.add_paragraph("Figure 4: A heap drawn as a tree")
    doc.add_heading("Graphs", level=1)
    doc.add_paragraph("Dijkstra uses a priority queue over weighted edges.")
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
