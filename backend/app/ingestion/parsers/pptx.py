"""PPTX parser (python-pptx): one body section per slide (title as the heading), tables as their
own sections and speaker notes as their own sections."""

import io
from collections.abc import Iterator
from typing import Any

from app.ingestion.parsers.base import (
    Deadline,
    ParsedDocument,
    ParsedSection,
    ParseError,
    ParseLimitError,
    ParseLimits,
    TextBudget,
    check_zip_container,
    clean_heading,
    clean_text,
)
from app.ingestion.parsers.figures import FigureCollector, is_caption

MAX_SHAPE_DEPTH = 20
PICTURE_SHAPE_TYPES = (13, 14)  # MSO_SHAPE_TYPE.PICTURE, PLACEHOLDER (a picture placeholder)


def _is_group(shape: Any) -> bool:
    try:
        return bool(shape.shape_type == 6 and hasattr(shape, "shapes"))  # MSO_SHAPE_TYPE.GROUP
    except NotImplementedError:  # python-pptx cannot classify some exotic shapes
        return False


def _walk_shapes(shapes: Any, depth: int = 0) -> Iterator[Any]:
    """Shapes in reading order (top, then left), descending into groups."""
    if depth > MAX_SHAPE_DEPTH:
        return
    ordered = sorted(shapes, key=lambda s: (s.top or 0, s.left or 0))
    for shape in ordered:
        if _is_group(shape):
            yield from _walk_shapes(shape.shapes, depth + 1)
        else:
            yield shape


def _picture_blob(shape: Any) -> bytes | None:
    """The embedded image bytes of a picture (or picture placeholder) shape, else ``None``."""
    try:
        if shape.shape_type not in PICTURE_SHAPE_TYPES:
            return None
        blob = shape.image.blob
    except Exception:  # not a picture, a linked picture or a damaged image part
        return None
    return bytes(blob) if isinstance(blob, bytes | bytearray) else None


def _table_text(table: Any) -> str:
    rows = []
    for row in table.rows:
        cells = [" ".join(clean_text(cell.text).split()) for cell in row.cells]
        if any(cells):
            rows.append(" | ".join(cells))
    return "\n".join(rows)


def parse_pptx(data: bytes, limits: ParseLimits) -> ParsedDocument:
    from pptx import Presentation

    check_zip_container(data, limits, "PPTX")
    deadline = Deadline(limits.timeout_s)
    budget = TextBudget()
    try:
        presentation = Presentation(io.BytesIO(data))
        slides = list(presentation.slides)
    except Exception as exc:
        raise ParseError("This PPTX file is damaged or cannot be opened.") from exc
    if len(slides) > limits.max_pages:
        raise ParseLimitError(
            f"This presentation has {len(slides)} slides; the limit is {limits.max_pages}."
        )

    collector = FigureCollector(limits)
    sections: list[ParsedSection] = []
    for number, slide in enumerate(slides, start=1):
        deadline.check()
        try:
            title_shape = slide.shapes.title
            title = clean_heading(title_shape.text_frame.text) if title_shape is not None else ""
            heading = (title,) if title else ()
            body: list[str] = []
            tables: list[str] = []
            pictures: list[bytes] = []
            captions: list[str] = []
            for shape in _walk_shapes(slide.shapes):
                if title_shape is not None and shape.shape_id == title_shape.shape_id:
                    continue
                if collector.active:
                    blob = _picture_blob(shape)
                    if blob is not None:
                        pictures.append(blob)
                        continue
                if getattr(shape, "has_table", False) and shape.has_table:
                    text = _table_text(shape.table)
                    if text:
                        tables.append(text)
                elif getattr(shape, "has_text_frame", False) and shape.has_text_frame:
                    lines = []
                    for paragraph in shape.text_frame.paragraphs:
                        line = clean_text(paragraph.text.replace(chr(11), chr(10)))
                        if line:
                            lines.append(("  " * min(paragraph.level, 4)) + line)
                            if is_caption(line):
                                captions.append(line)
                    if lines:
                        body.append("\n".join(lines))
            notes = ""
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
                notes = clean_text(slide.notes_slide.notes_text_frame.text)
        except Exception as exc:
            raise ParseError(f"Slide {number} of this presentation could not be read.") from exc

        seen_here: set[str] = set()
        for blob in pictures:
            if not collector.active:
                break
            key, encoded = collector.encode_blob(blob)
            if key in seen_here:
                continue  # the same picture twice on one slide
            seen_here.add(key)
            if encoded is not None:
                collector.add(
                    encoded,
                    slide_number=number,
                    heading_path=heading,
                    caption=captions[0] if captions else (title or None),
                )

        body_text = clean_text("\n\n".join(body))
        if not body_text and title:
            body_text = title  # a title-only slide still carries searchable text
        for text, kind in ((body_text, "body"), ("\n\n".join(tables), "table")):
            if text:
                budget.spend(text)
                sections.append(
                    ParsedSection(
                        text=text,
                        slide_number=number,
                        heading_path=heading,
                        kind=kind,  # type: ignore[arg-type]
                    )
                )
        if notes:
            budget.spend(notes)
            sections.append(
                ParsedSection(
                    text=notes,
                    slide_number=number,
                    heading_path=heading,
                    kind="speaker_notes",
                )
            )
    figures = collector.finalize() if collector.enabled else []
    return ParsedDocument(sections=sections, page_count=len(slides), figures=figures)
