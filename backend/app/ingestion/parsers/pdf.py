"""PDF parser (pymupdf, AGPL-3.0 like this project).

One section per page. Repeated headers/footers (text blocks in the top or bottom margin that
repeat on most pages, page numbers included) are dropped, words hyphenated at a line break are
rejoined and lines of a block are reflowed into a paragraph. PDFs with (almost) no selectable text
are reported as needing OCR.
"""

import math
import re
from collections import Counter
from typing import Any

from app.ingestion.parsers.base import (
    Deadline,
    NeedsOcrError,
    ParsedDocument,
    ParsedFigure,
    ParsedSection,
    ParseError,
    ParseLimitError,
    ParseLimits,
    TextBudget,
    clean_heading,
    clean_text,
)
from app.ingestion.parsers.figures import (
    MAX_PAGES_PER_HASH,
    MAX_SIDE_PX,
    MAX_SOURCE_PIXELS,
    FigureCollector,
    encode_pixmap,
    is_caption,
)

MARGIN_FRACTION = 0.12  # top/bottom share of the page height where headers/footers live
MIN_PAGES_FOR_MARGIN_REMOVAL = 3
REPEAT_SHARE = 0.5
MIN_CHARS_PER_PAGE = 10  # fewer non-space characters than this = an "empty" page
MAX_TOC_ENTRIES = 5000

MAX_VECTOR_FIGURES_PER_PAGE = 5
MAX_DRAWINGS_PER_PAGE = 3000  # more vector paths than this (maps, plots): not clustered
MAX_FIGURES_PER_PAGE = 8
MIN_DRAWING_ITEMS = 5  # a flow chart is boxes plus connectors; a few rules are not a figure
MIN_SHAPE_ITEMS = 2  # rectangles, quads or curves among them (not only straight lines)
BACKGROUND_SHARE = 0.85  # a drawing or image covering this much of the page is a frame/background
MIN_DISPLAY_PT = 40  # an image shown smaller than this on the page is an icon
CAPTION_REACH_PT = 100
FIGURE_DPI = 150
PAGE_MARGIN_PT = 4

_HYPHEN_BREAK = re.compile(r"(?<=[^\W\d_])[-\N{HYPHEN}]\n(?=[^\W\d_A-Z])")
_DIGITS = re.compile(r"\d+")


def _margin_key(text: str) -> str:
    return _DIGITS.sub("#", " ".join(text.lower().split()))


def _reflow(text: str) -> str:
    """Rejoin hyphenated line breaks, then turn line breaks inside the block into spaces."""
    text = _HYPHEN_BREAK.sub("", text)
    return " ".join(line.strip() for line in text.split("\n") if line.strip())


def _outline(doc: Any) -> dict[int, tuple[str, ...]]:
    """Heading path per page (1-based) from the PDF outline, if it has one."""
    try:
        entries = doc.get_toc(simple=True)[:MAX_TOC_ENTRIES]
    except Exception:  # a broken outline is not worth failing the document for
        return {}
    by_page: dict[int, list[tuple[int, str]]] = {}
    for level, title, page in entries:
        if isinstance(page, int) and page >= 1 and isinstance(level, int):
            heading = clean_heading(str(title))
            if heading:
                by_page.setdefault(page, []).append((level, heading))
    result: dict[int, tuple[str, ...]] = {}
    stack: list[tuple[int, str]] = []
    for page in range(1, doc.page_count + 1):
        for level, heading in by_page.get(page, []):
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading))
        if stack:
            result[page] = tuple(title for _, title in stack[-6:])
    return result


def _area(rect: Any) -> float:
    return float(max(rect.width, 0) * max(rect.height, 0))


def _caption_for(blocks: list[Any], rect: Any, heading: tuple[str, ...]) -> str | None:
    """A "Figure N..." line near the figure, else the heading path of the page."""
    best: tuple[float, str] | None = None
    for block in blocks:
        if block[6] != 0:
            continue
        text = clean_text(str(block[4]))
        if not text or not is_caption(text):
            continue
        gap = max(block[1] - rect.y1, rect.y0 - block[3], 0.0)
        if gap <= CAPTION_REACH_PT and (best is None or gap < best[0]):
            best = (gap, text)
    if best is not None:
        return best[1]
    return " > ".join(heading) or None


def _vector_clusters(page: Any, min_px: int) -> list[Any]:
    """Rectangles that enclose a vector diagram (boxes and connectors), largest first."""
    import pymupdf

    page_area = _area(page.rect) or 1.0
    try:
        if len(page.get_cdrawings()) > MAX_DRAWINGS_PER_PAGE:
            return []
    except Exception:
        return []
    drawings = [
        d
        for d in page.get_drawings()
        if _area(pymupdf.Rect(d["rect"])) < page_area * BACKGROUND_SHARE
    ]
    if len(drawings) < 2 and sum(len(d["items"]) for d in drawings) < MIN_DRAWING_ITEMS:
        return []
    found: list[Any] = []
    for cluster in page.cluster_drawings(drawings=drawings):
        rect = pymupdf.Rect(cluster)
        if rect.width < min_px or rect.height < min_px or _area(rect) > page_area * 0.9:
            continue
        grown = pymupdf.Rect(rect.x0 - 2, rect.y0 - 2, rect.x1 + 2, rect.y1 + 2)
        items = 0
        shapes = 0
        for drawing in drawings:
            if pymupdf.Rect(drawing["rect"]).intersects(grown):
                for item in drawing["items"]:
                    items += 1
                    shapes += 1 if item[0] in ("re", "qu", "c") else 0
        if items >= MIN_DRAWING_ITEMS and shapes >= MIN_SHAPE_ITEMS:
            found.append(rect)
    found.sort(key=_area, reverse=True)
    return found[:MAX_VECTOR_FIGURES_PER_PAGE]


def _render_clip(page: Any, rect: Any, min_px: int) -> tuple[bytes, int, int] | None:
    import pymupdf

    clip = pymupdf.Rect(
        rect.x0 - PAGE_MARGIN_PT,
        rect.y0 - PAGE_MARGIN_PT,
        rect.x1 + PAGE_MARGIN_PT,
        rect.y1 + PAGE_MARGIN_PT,
    )
    clip.intersect(page.rect)
    if clip.is_empty:
        return None
    zoom = min(FIGURE_DPI / 72, MAX_SIDE_PX / max(clip.width, clip.height))
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
    return encode_pixmap(pix, min_px)


def _xref_pixels(doc: Any, xref: int) -> int | None:
    """Width x height from the image object's own dictionary (not from what a caller claims)."""
    try:
        width = int(doc.xref_get_key(xref, "Width")[1])
        height = int(doc.xref_get_key(xref, "Height")[1])
    except Exception:
        return None
    return width * height if width > 0 and height > 0 else None


def _decode_image(doc: Any, image: Any, min_px: int) -> tuple[bytes, int, int] | None:
    """An embedded PDF image as PNG; the pixel limit is checked on the image dictionary (and on
    the soft mask's) BEFORE anything is decoded."""
    import pymupdf

    pixels = _xref_pixels(doc, int(image[0]))
    if pixels is None or pixels > MAX_SOURCE_PIXELS:
        return None
    picture = pymupdf.Pixmap(doc, int(image[0]))
    if int(image[1]) and picture.colorspace is not None and not picture.alpha:
        mask_pixels = _xref_pixels(doc, int(image[1]))
        if mask_pixels is None or mask_pixels > MAX_SOURCE_PIXELS:
            return None
        picture = pymupdf.Pixmap(picture, pymupdf.Pixmap(doc, int(image[1])))  # soft mask
    return encode_pixmap(picture, min_px)


def _page_figures(
    doc: Any,
    page: Any,
    number: int,
    heading: tuple[str, ...],
    skip_xrefs: set[int],
    collector: FigureCollector,
) -> None:
    import pymupdf

    min_px = collector.min_px
    page_area = _area(page.rect) or 1.0
    blocks = page.get_text("blocks", sort=True)
    text_chars = sum(len(str(b[4])) for b in blocks if b[6] == 0)
    found: list[tuple[float, float, tuple[bytes, int, int], str | None]] = []
    taken: list[Any] = []
    done: set[int] = set()
    for image in page.get_images(full=True):
        if collector.out_of_time:
            break
        xref, width, height = int(image[0]), int(image[2]), int(image[3])
        if xref in skip_xrefs or xref in done:
            continue
        done.add(xref)
        if width < min_px or height < min_px or width * height > MAX_SOURCE_PIXELS:
            continue
        try:
            rects = page.get_image_rects(xref)
        except Exception:
            rects = []
        rect = pymupdf.Rect(rects[0]) if rects else pymupdf.Rect(page.rect)
        for extra in rects[1:]:
            rect |= extra
        if rect.width < MIN_DISPLAY_PT or rect.height < MIN_DISPLAY_PT:
            continue
        if _area(rect) >= page_area * BACKGROUND_SHARE and text_chars >= 200:
            continue  # a page background behind text
        try:
            encoded = _decode_image(doc, image, min_px)
        except Exception:  # noqa: S112 - one undecodable image must not stop the others
            continue
        if encoded is not None:
            taken.append(rect)
            found.append((rect.y0, rect.x0, encoded, _caption_for(blocks, rect, heading)))
    try:
        clusters = [] if collector.out_of_time else _vector_clusters(page, min_px)
    except Exception:
        clusters = []
    for rect in clusters:
        if collector.out_of_time:
            break
        if any(_area(rect & other) > 0.5 * _area(rect) for other in taken):
            continue  # already extracted as a picture
        try:
            clip_png = _render_clip(page, rect, min_px)
        except Exception:  # noqa: S112
            continue
        if clip_png is not None:
            found.append((rect.y0, rect.x0, clip_png, _caption_for(blocks, rect, heading)))
    found.sort(key=lambda f: (f[0], f[1]))
    for _, _, encoded, caption in found[:MAX_FIGURES_PER_PAGE]:
        collector.add(encoded, page=number, heading_path=heading, caption=caption)


def _extract_figures(
    doc: Any, limits: ParseLimits, outline: dict[int, tuple[str, ...]]
) -> list[ParsedFigure]:
    """Embedded pictures and vector diagrams per page, as PNG. Never fails the document."""
    collector = FigureCollector(limits)
    try:
        pages_of: Counter[int] = Counter()
        for index in range(doc.page_count):
            if collector.out_of_time:
                break
            pages_of.update({int(img[0]) for img in doc[index].get_images(full=True)})
        logos = {xref for xref, count in pages_of.items() if count > MAX_PAGES_PER_HASH}
        for index in range(doc.page_count):
            if not collector.active:  # full or the figure time budget is spent: keep the text
                break
            try:
                _page_figures(
                    doc, doc[index], index + 1, outline.get(index + 1, ()), logos, collector
                )
            except Exception:  # noqa: S112 - a page whose figures fail simply has none
                continue
    except Exception:  # noqa: S110 - the time limit or a broken file: keep what was found
        pass
    return collector.finalize()


def parse_pdf(data: bytes, limits: ParseLimits) -> ParsedDocument:
    import pymupdf

    pymupdf.TOOLS.mupdf_display_errors(False)
    deadline = Deadline(limits.timeout_s)
    budget = TextBudget()
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise ParseError("This PDF is damaged or cannot be opened.") from exc
    with doc:
        if doc.needs_pass or doc.is_encrypted:
            raise ParseError("This PDF is password-protected. Remove the password and upload it.")
        page_count = doc.page_count
        if page_count > limits.max_pages:
            raise ParseLimitError(
                f"This PDF has {page_count} pages; the limit is {limits.max_pages}. "
                "Split it into smaller files."
            )
        pages: list[list[tuple[bool, bool, str]]] = []  # (in header zone, in footer zone, text)
        for index in range(page_count):
            deadline.check()
            try:
                page = doc[index]
                height = float(page.rect.height) or 1.0
                raw_blocks = page.get_text("blocks", sort=True)
            except Exception as exc:
                raise ParseError(f"Page {index + 1} of this PDF could not be read.") from exc
            blocks: list[tuple[bool, bool, str]] = []
            for block in raw_blocks:
                if block[6] != 0:  # 0 = text, 1 = image
                    continue
                text = clean_text(str(block[4]))
                if not text:
                    continue
                budget.spend(text)  # as pages are read, not afterwards (a text bomb never grows)
                blocks.append(
                    (
                        block[3] <= height * MARGIN_FRACTION,
                        block[1] >= height * (1 - MARGIN_FRACTION),
                        text,
                    )
                )
            pages.append(blocks)
        outline = _outline(doc)
        figures = _extract_figures(doc, limits, outline) if limits.figures_enabled else []

    repeated: set[str] = set()
    if page_count >= MIN_PAGES_FOR_MARGIN_REMOVAL:
        seen: Counter[str] = Counter()
        for blocks in pages:
            seen.update({_margin_key(t) for header, footer, t in blocks if header or footer})
        threshold = max(MIN_PAGES_FOR_MARGIN_REMOVAL, math.ceil(page_count * REPEAT_SHARE))
        repeated = {key for key, count in seen.items() if count >= threshold}

    sections: list[ParsedSection] = []
    empty_pages = 0
    for number, blocks in enumerate(pages, start=1):
        deadline.check()
        kept = [
            _reflow(text)
            for header, footer, text in blocks
            if not ((header or footer) and _margin_key(text) in repeated)
        ]
        text = "\n\n".join(block for block in kept if block)
        if len(re.sub(r"\s", "", text)) < MIN_CHARS_PER_PAGE:
            empty_pages += 1
        if not text:
            continue
        sections.append(ParsedSection(text=text, page=number, heading_path=outline.get(number, ())))

    if page_count and empty_pages * 2 >= page_count:
        if limits.ocr_enabled:
            raise ParseError(
                "This PDF looks scanned (no selectable text) and needs OCR, but OCR support "
                "is not available in this version."
            )
        raise NeedsOcrError(
            "This PDF looks scanned: it has no selectable text, and OCR is not enabled on this "
            "server. Upload a text-based PDF, or ask an administrator to enable OCR."
        )
    return ParsedDocument(sections=sections, page_count=page_count, figures=figures)
