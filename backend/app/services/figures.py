"""Figures (diagrams and pictures extracted from documents): access-checked reads and the link to
passages and answers (CLAUDE.md sections 7.1, 8 and 10).

A figure is an excerpt of its document, like a passage: the same rules apply. Its document must be
``ready``, the caller must pass the access filter (``retrieval/access.py``, applied inside the
SQL), and with ``VISIBLE_YEARS`` set only modules of visible years count. Anything else is "not
found". Figures are shown only when ``FIGURES_ENABLED`` is true.
"""

import json
from collections.abc import Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import not_found
from app.models import DocumentFigure
from app.retrieval.access import AccessContext, figure_access_filter
from app.retrieval.hybrid import RetrievedChunk, get_passage
from app.schemas.figures import FigureOut

MAX_FIGURES_PER_PASSAGE = 6
MAX_FIGURES_PER_CITATION = 2
MAX_FIGURES_PER_ANSWER = 6


def figure_url(figure_id: str) -> str:
    return f"/api/v1/figures/{figure_id}"


_VISIBLE_MODULES = (
    " AND f.module_id IN (SELECT m.id FROM modules m JOIN blocks b ON b.id = m.block_id "
    "JOIN years y ON y.id = b.year_id WHERE y.number IN ({numbers}))"
)
_SELECT = "SELECT f.id FROM document_figures f JOIN documents d ON d.id = f.document_id WHERE "


def _visible_sql(visible_years: Sequence[int]) -> str:
    if not visible_years:
        return ""
    numbers = ", ".join(str(int(n)) for n in visible_years)  # validated integers
    return _VISIBLE_MODULES.format(numbers=numbers)


def _readable_sql(
    access: AccessContext, visible_years: Sequence[int]
) -> tuple[str, dict[str, Any]]:
    guard = figure_access_filter(access)
    sql = f"d.status = 'ready' AND ({guard.sql})" + _visible_sql(visible_years)
    return sql, dict(guard.params)


async def get_readable_figure(
    db: AsyncSession,
    *,
    access: AccessContext,
    figure_id: str,
    settings: Settings,
) -> DocumentFigure:
    """The figure, or 404 (also when figures are off, the document is not ready or the caller
    may not read its module)."""
    if not settings.figures_enabled:
        raise not_found("Figure not found.")
    where, params = _readable_sql(access, settings.visible_years)
    row = (
        await db.execute(
            text(_SELECT + f"f.id = :figure_id AND {where}"),
            {**params, "figure_id": figure_id},
        )
    ).first()
    figure = await db.get(DocumentFigure, row.id) if row is not None else None
    if figure is None:
        raise not_found("Figure not found.")
    return figure


def _matches(figure: DocumentFigure, chunk: RetrievedChunk) -> bool:
    if figure.page is not None:
        if chunk.page_start is None:
            return False
        return chunk.page_start <= figure.page <= (chunk.page_end or chunk.page_start)
    if figure.slide_number is not None:
        if chunk.slide_number is None:
            return False
        raw_end = chunk.metadata.get("slide_end")
        last = raw_end if isinstance(raw_end, int) else chunk.slide_number
        return chunk.slide_number <= figure.slide_number <= last
    return figure.chunk_ordinal is not None and figure.chunk_ordinal == chunk.ordinal


def _out(figure: DocumentFigure) -> FigureOut:
    return FigureOut(
        id=figure.id,
        url=figure_url(figure.id),
        caption=figure.caption,
        page=figure.page,
        slide_number=figure.slide_number,
        width=figure.width,
        height=figure.height,
    )


async def figures_for_chunk(
    db: AsyncSession,
    *,
    access: AccessContext,
    chunk: RetrievedChunk,
    settings: Settings,
    limit: int = MAX_FIGURES_PER_PASSAGE,
) -> list[FigureOut]:
    """Figures of the page(s), slide(s) or section a passage covers, in document order."""
    if not settings.figures_enabled:
        return []
    where, params = _readable_sql(access, settings.visible_years)
    rows = (
        await db.execute(
            text(_SELECT + f"f.document_id = :document_id AND {where} ORDER BY f.ordinal"),
            {**params, "document_id": chunk.document_id},
        )
    ).all()
    out: list[FigureOut] = []
    for row in rows:
        figure = await db.get(DocumentFigure, row.id)
        if figure is not None and _matches(figure, chunk):
            out.append(_out(figure))
            if len(out) >= limit:
                break
    return out


async def attach_to_citations(
    db: AsyncSession,
    *,
    access: AccessContext,
    citations: list[dict[str, Any]],
    settings: Settings,
) -> None:
    """Add ``figures`` to each material citation (at most 2 each, 6 per answer, no figure twice).
    Additive: the other fields of a citation are unchanged. Stored with the message."""
    if not settings.figures_enabled:
        return
    shown: set[str] = set()
    for citation in citations:
        if citation.get("kind") != "material" or len(shown) >= MAX_FIGURES_PER_ANSWER:
            continue
        chunk = await get_passage(
            db,
            access=access,
            chunk_id=str(citation.get("chunk_id", "")),
            visible_years=tuple(settings.visible_years),
        )
        if chunk is None:
            continue
        found = await figures_for_chunk(db, access=access, chunk=chunk, settings=settings)
        fresh = [f for f in found if f.id not in shown][:MAX_FIGURES_PER_CITATION]
        fresh = fresh[: MAX_FIGURES_PER_ANSWER - len(shown)]
        if fresh:
            shown.update(f.id for f in fresh)
            citation["figures"] = [json.loads(f.model_dump_json()) for f in fresh]
