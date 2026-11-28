"""DOCX parser (python-docx): heading styles (Title, Heading 1-n, "Heading1", styles with an
outline level) build the heading path, body paragraphs between headings form one section, tables
become their own sections. Every paragraph and list item stays on its own line; list items (list
styles or numbering properties) are prefixed with "- " or their number (one space deeper when
nested), so a list of learning outcomes survives as a list. Page numbers are unknown (a
DOCX has no fixed pagination), so sections carry no page."""

import io
import re
from typing import Any

from app.ingestion.parsers.base import (
    MAX_HEADING_DEPTH,
    Deadline,
    ParsedDocument,
    ParsedSection,
    ParseError,
    ParseLimits,
    TextBudget,
    check_zip_container,
    clean_heading,
    clean_text,
)
from app.ingestion.parsers.docx_diagrams import diagram_texts
from app.ingestion.parsers.figures import (
    FigureCollector,
    is_caption,
    normalise_anchor,
)

_HEADING_STYLE = re.compile(r"^heading\s*(\d+)$", re.IGNORECASE)
_LIST_STYLE = re.compile(r"^list\b|\blist (paragraph|bullet|number|continue)\b", re.IGNORECASE)
_ORDERED_FORMATS = frozenset(
    {"decimal", "decimalZero", "lowerLetter", "upperLetter", "lowerRoman", "upperRoman"}
)
_MAX_LIST_INDENT = 4
_MAX_HEADING_CHARS = 150


def _style_names(paragraph: Any) -> list[str]:
    """Name and id of the paragraph's style and of its base styles (closest first)."""
    names: list[str] = []
    try:
        style = paragraph.style
        for _ in range(6):
            if style is None:
                break
            names.append((style.name or "").strip())
            names.append((style.style_id or "").strip())
            style = style.base_style
    except Exception:  # noqa: S110 - an odd style must never fail the whole document
        pass
    return names


def _outline_level(paragraph: Any) -> int | None:
    """A ``w:outlineLvl`` set on the paragraph or on its style (0 = level 1; 9 = body text)."""
    try:
        candidates = [paragraph._p.pPr]
        style = paragraph.style
        for _ in range(4):
            if style is None:
                break
            candidates.append(style.element.pPr)
            style = style.base_style
        for ppr in candidates:
            if ppr is not None and ppr.outlineLvl is not None:
                value = int(ppr.outlineLvl.val)
                return value + 1 if value < 9 else None
    except Exception:
        return None
    return None


def _heading_level(paragraph: Any) -> int | None:
    names = _style_names(paragraph)
    if any(name.lower() == "title" for name in names):
        return 1
    for name in names:
        match = _HEADING_STYLE.match(name)
        if match:
            return max(1, min(int(match.group(1)), MAX_HEADING_DEPTH))
    outline = _outline_level(paragraph)
    if outline is not None:
        return max(1, min(outline, MAX_HEADING_DEPTH))
    return None


def _num_format(document: Any, num_id: int, level: int) -> str:
    """The ``w:numFmt`` of a numbering level ("bullet", "decimal"...); "bullet" when unknown."""
    try:
        numbering = document.part.numbering_part.element
        abstract_id = None
        for num in numbering.num_lst:
            if int(num.numId) == num_id:
                abstract_id = int(num.abstractNumId.val)
                break
        if abstract_id is not None:
            for abstract in numbering.findall(
                "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}abstractNum"
            ):
                if int(abstract.abstractNumId) != abstract_id:
                    continue
                for lvl in abstract.lvl_lst:
                    if int(lvl.ilvl) == level and lvl.numFmt is not None:
                        return str(lvl.numFmt.val)
    except Exception:
        return "bullet"
    return "bullet"


def _list_info(document: Any, paragraph: Any) -> tuple[bool, int] | None:
    """``(ordered, indent level)`` when the paragraph is a list item, else ``None``."""
    ordered = False
    level = 0
    is_item = False
    try:
        ppr = paragraph._p.pPr
        num_pr = ppr.numPr if ppr is not None else None
        if num_pr is not None and num_pr.numId is not None and int(num_pr.numId.val) != 0:
            is_item = True
            level = int(num_pr.ilvl.val) if num_pr.ilvl is not None else 0
            ordered = _num_format(document, int(num_pr.numId.val), level) in _ORDERED_FORMATS
    except Exception:  # noqa: S110 - odd numbering falls back to the style name
        pass
    if not is_item:
        for name in _style_names(paragraph)[:2]:
            if _LIST_STYLE.search(name):
                is_item = True
                ordered = "number" in name.lower()
                depth = re.search(r"(\d)$", name)  # "List Bullet 2" is one level deeper
                level = int(depth.group(1)) - 1 if depth and int(depth.group(1)) > 1 else 0
                break
    if not is_item:
        return None
    return ordered, max(0, min(level, _MAX_LIST_INDENT))


def _table_text(table: Any) -> str:
    rows: list[str] = []
    for row in table.rows:
        cells: list[str] = []
        previous = None
        for cell in row.cells:
            if cell._tc is previous:  # merged cells repeat the same cell object
                continue
            previous = cell._tc
            cells.append(" ".join(clean_text(cell.text).split()))
        if any(cells):
            rows.append(" | ".join(cells))
    return "\n".join(rows)


def _image_blobs(document: Any, element: Any) -> list[bytes]:
    """Embedded pictures (inline or floating) of a paragraph or table, in document order."""
    blobs: list[bytes] = []
    try:
        for rid in element.xpath(".//a:blip/@r:embed"):
            part = document.part.related_parts.get(str(rid))
            blob = getattr(part, "blob", None)
            if isinstance(blob, bytes):
                blobs.append(blob)
    except Exception:  # noqa: S110 - a damaged relationship only loses that picture
        pass
    return blobs


def parse_docx(data: bytes, limits: ParseLimits) -> ParsedDocument:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    check_zip_container(data, limits, "DOCX")
    deadline = Deadline(limits.timeout_s)
    budget = TextBudget()
    try:
        document = Document(io.BytesIO(data))
        items = list(document.iter_inner_content())
    except Exception as exc:
        raise ParseError("This DOCX file is damaged or cannot be opened.") from exc

    sections: list[ParsedSection] = []
    stack: list[tuple[int, str]] = []
    paragraphs: list[tuple[str, bool]] = []  # (text, is a list item)
    counters: dict[int, int] = {}
    collector = FigureCollector(limits)
    pending: list[tuple[tuple[bytes, int, int], tuple[str, ...], str | None]] = []
    last_text: list[str | None] = [None]  # tail of the latest body paragraph under this heading

    def release(caption: str | None) -> None:
        for encoded, heading, anchor in pending:
            collector.add(
                encoded,
                heading_path=heading,
                anchor=anchor,
                caption=caption or (" > ".join(heading) or None),
            )
        pending.clear()

    def take_images(element: Any) -> None:
        seen_here: set[str] = set()
        for blob in _image_blobs(document, element):
            if not collector.active:
                return
            key, encoded = collector.encode_blob(blob)
            if key in seen_here:
                continue
            seen_here.add(key)
            if encoded is not None:
                release(None)  # a caption can only belong to the figure just before it
                pending.append((encoded, path(), last_text[0]))

    def take_diagrams(element: Any) -> None:
        texts = diagram_texts(document, element)
        if not texts:
            return
        flush()
        for text in texts:
            budget.spend(text)
            sections.append(ParsedSection(text=text, heading_path=path()))

    def path() -> tuple[str, ...]:
        return tuple(title for _, title in stack)

    def flush() -> None:
        pieces: list[str] = []
        previous_item = False
        for text_, is_item in paragraphs:
            if pieces:
                pieces.append("\n" if is_item or previous_item else "\n\n")
            pieces.append(text_)
            previous_item = is_item
        text = clean_text("".join(pieces))
        paragraphs.clear()
        counters.clear()
        if text:
            budget.spend(text)
            sections.append(ParsedSection(text=text, heading_path=path()))

    for count, item in enumerate(items):
        if count % 200 == 0:
            deadline.check()
        if isinstance(item, Paragraph):
            level = _heading_level(item)
            text = clean_text(item.text)
            if pending and text:
                release(text if is_caption(text) else None)
            # a "heading" this long is a body paragraph with an outline level: keep it as text
            if level is not None and text and len(text) <= _MAX_HEADING_CHARS:
                flush()
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, clean_heading(text)))
                last_text[0] = None
            elif text:
                last_text[0] = normalise_anchor(text)
                info = _list_info(document, item)
                if info is None:
                    paragraphs.append((text, False))
                    counters.clear()
                else:
                    ordered, indent = info
                    for deeper in [k for k in counters if k > indent]:
                        del counters[deeper]
                    if ordered:
                        counters[indent] = counters.get(indent, 0) + 1
                        marker = f"{counters[indent]}."
                    else:
                        counters.pop(indent, None)
                        marker = "-"
                    # one leading space marks a nested item (clean_text squeezes longer runs)
                    paragraphs.append((" " * min(indent, 1) + marker + " " + text, True))
            take_images(item._p)
            take_diagrams(item._p)
        elif isinstance(item, Table):
            take_images(item._tbl)
            take_diagrams(item._tbl)
            flush()
            text = _table_text(item)
            if text:
                budget.spend(text)
                sections.append(ParsedSection(text=text, heading_path=path(), kind="table"))
    flush()
    release(None)
    figures = collector.finalize() if collector.enabled else []
    return ParsedDocument(sections=sections, page_count=None, figures=figures)
