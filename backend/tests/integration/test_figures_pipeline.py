"""Figures through the pipeline: rows and stored PNGs are created with the chunks, replaced by a
re-index (old objects removed after the commit), removed by the delete job, never left behind by
a failure or a delete race, and linked to passages by page, slide or chunk."""

import os
import time
from collections.abc import AsyncIterator, Sequence
from datetime import timedelta
from pathlib import Path

import pymupdf
import pytest
from sqlalchemy import select, update

from app.db import storage_journal
from app.db.base import utcnow
from app.ingestion import pipeline
from app.ingestion.embedder import FakeEmbedder
from app.ingestion.parser_pool import ParserPool
from app.jobs.base import JobError
from app.models import Document, DocumentFigure, StoragePending
from app.models.enums import DocumentStatus
from app.retrieval.access import AccessContext
from app.retrieval.hybrid import get_passage
from app.services import figures as figure_service
from app.storage import LocalStorage, StorageError, new_key
from tests.figure_docs import make_figure_docx, make_figure_pdf, make_figure_pptx
from tests.ingest_support import DIM, Env, build_env


@pytest.fixture
async def env(tmp_path: Path, template_db: Path) -> AsyncIterator[Env]:
    created = await build_env(tmp_path, template_db, figures_enabled=True)
    yield created
    await created.close()


async def figure_rows(env: Env, document_id: str) -> list[DocumentFigure]:
    async with env.database.read_session() as db:
        rows = await db.execute(
            select(DocumentFigure)
            .where(DocumentFigure.document_id == document_id)
            .order_by(DocumentFigure.ordinal)
        )
        return list(rows.scalars())


async def ingest(env: Env, data: bytes, name: str) -> Document:
    doc = await env.add_document(data, name, title=Path(name).stem)
    assert await pipeline.process_document(env.deps, doc.id) is pipeline.Outcome.READY
    return doc


async def test_pdf_ingest_stores_figure_rows_and_png_objects(env: Env) -> None:
    doc = await ingest(env, make_figure_pdf(), "heaps.pdf")
    rows = await figure_rows(env, doc.id)
    assert [(r.page, r.ordinal) for r in rows] == [(1, 0), (2, 1)]
    for row in rows:
        assert row.module_id == env.module_id
        assert row.document_id == doc.id and row.chunk_ordinal is None
        assert len(row.storage_key) == 32 and row.storage_key != doc.storage_key
        assert await env.storage.exists(row.storage_key)
        assert await env.storage.size(row.storage_key) == row.size_bytes
        data = b"".join([c async for c in env.storage.read(row.storage_key)])
        assert data.startswith(b"\x89PNG")
        pix = pymupdf.Pixmap(data)
        assert (pix.width, pix.height) == (row.width, row.height)
        assert len(row.sha256) == 64
    assert rows[0].caption is not None and rows[0].caption.startswith("Figure 1")


async def test_figures_off_creates_nothing(tmp_path: Path, template_db: Path) -> None:
    off = await build_env(tmp_path, template_db)  # the neutral test default: figures_enabled=False
    try:
        doc = await ingest(off, make_figure_pdf(), "heaps.pdf")
        assert await figure_rows(off, doc.id) == []
    finally:
        await off.close()


async def test_figures_survive_the_parser_process(env: Env) -> None:
    pool = ParserPool(grace_s=5.0)
    env.deps.parser_pool = pool
    try:
        doc = await ingest(env, make_figure_pdf(), "heaps.pdf")
    finally:
        await pool.aclose()
    assert len(await figure_rows(env, doc.id)) == 2


async def test_reindex_replaces_figures_and_removes_old_objects(env: Env) -> None:
    doc = await ingest(env, make_figure_pdf(), "heaps.pdf")
    before = await figure_rows(env, doc.id)
    old_keys = {r.storage_key for r in before}

    class ChecksOldObjects(FakeEmbedder):
        async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
            # while the re-index works, the old figures are still there
            for key in old_keys:
                assert await env.storage.exists(key)
            return await super().embed_documents(texts)

    env.deps.embedder_factory = lambda: ChecksOldObjects(model="fake-hash-v1", dim=DIM)
    assert await pipeline.process_document(env.deps, doc.id) is pipeline.Outcome.READY
    after = await figure_rows(env, doc.id)
    assert len(after) == len(before) == 2
    new_keys = {r.storage_key for r in after}
    assert not new_keys & old_keys
    for key in old_keys:
        assert not await env.storage.exists(key)
    for key in new_keys:
        assert await env.storage.exists(key)


async def test_delete_job_removes_figure_rows_and_objects(env: Env) -> None:
    doc = await ingest(env, make_figure_pdf(), "heaps.pdf")
    keys = [r.storage_key for r in await figure_rows(env, doc.id)]
    async with env.database.session() as db:
        row = await db.get(Document, doc.id)
        assert row is not None
        row.status = DocumentStatus.DELETING
        await db.commit()
    assert await pipeline.delete_document(env.deps, doc.id) is True
    assert await figure_rows(env, doc.id) == []
    assert keys and not any([await env.storage.exists(k) for k in keys])


async def test_a_failed_figure_write_leaves_no_objects_and_keeps_old_figures(env: Env) -> None:
    doc = await ingest(env, make_figure_pdf(), "heaps.pdf")
    old = await figure_rows(env, doc.id)
    stored: list[str] = []

    class FlakyStorage(LocalStorage):
        async def put(self, key: str, chunks: "AsyncIterator[bytes]") -> int:  # type: ignore[override]
            if len(stored) == 1:
                raise StorageError("disk full")
            stored.append(key)
            return await super().put(key, chunks)

    env.deps.storage = FlakyStorage(env.settings.data_dir)
    with pytest.raises(JobError):
        await pipeline.process_document(env.deps, doc.id)
    assert stored and not await env.storage.exists(stored[0])  # the first new object was removed
    still = await figure_rows(env, doc.id)
    assert [r.id for r in still] == [r.id for r in old]  # the old figures are untouched
    assert all([await env.storage.exists(r.storage_key) for r in still])


async def test_a_document_deleted_while_processing_leaves_no_figure_objects(env: Env) -> None:
    doc = await env.add_document(make_figure_pdf(), "heaps.pdf", title="Heaps")

    class DeletesWhileEmbedding(FakeEmbedder):
        async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
            async with env.database.session() as db:
                row = await db.get(Document, doc.id)
                assert row is not None
                row.status = DocumentStatus.DELETING
                await db.commit()
            return await super().embed_documents(texts)

    env.deps.embedder_factory = lambda: DeletesWhileEmbedding(model="fake-hash-v1", dim=DIM)
    assert await pipeline.process_document(env.deps, doc.id) is pipeline.Outcome.DISCARDED
    assert await figure_rows(env, doc.id) == []
    files = [p for p in (Path(env.settings.data_dir) / "files").rglob("*") if p.is_file()]
    assert [p.name for p in files] == [doc.storage_key]  # only the uploaded file remains


def access_of(env: Env) -> AccessContext:
    return AccessContext(user_id=env.user_id, is_active=True)


async def passage_figures(env: Env, document_id: str, access: AccessContext) -> list[list[str]]:
    """Figure ids per chunk (in chunk order) as the passage view would show them."""
    out: list[list[str]] = []
    for chunk in await env.chunks(document_id):
        async with env.database.read_session() as db:
            passage = await get_passage(db, access=access, chunk_id=chunk.id)
            assert passage is not None
            found = await figure_service.figures_for_chunk(
                db, access=access, chunk=passage, settings=env.settings
            )
        out.append([f.id for f in found])
    return out


async def test_pdf_figures_link_to_chunks_by_page(env: Env) -> None:
    doc = await ingest(env, make_figure_pdf(), "heaps.pdf")
    rows = await figure_rows(env, doc.id)
    by_page = {r.page: r.id for r in rows}
    chunks = await env.chunks(doc.id)
    shown = await passage_figures(env, doc.id, access_of(env))
    for chunk, ids in zip(chunks, shown, strict=True):
        expected = [
            r.id
            for r in rows
            if chunk.page_start <= (r.page or 0) <= (chunk.page_end or 0)  # type: ignore[operator]
        ]
        assert ids == expected
    assert {i for ids in shown for i in ids} == set(by_page.values())


async def test_pptx_and_docx_figures_link_to_their_chunks(env: Env) -> None:
    slides = await ingest(env, make_figure_pptx(), "slides.pptx")
    rows = await figure_rows(env, slides.id)
    assert [(r.slide_number, r.page) for r in rows] == [(1, None)]
    shown = await passage_figures(env, slides.id, access_of(env))
    assert any(rows[0].id in ids for ids in shown)

    docx = await ingest(env, make_figure_docx(), "heaps.docx")
    drows = await figure_rows(env, docx.id)
    assert len(drows) == 1 and drows[0].chunk_ordinal is not None
    chunks = await env.chunks(docx.id)
    by_ordinal = {c.ordinal: c for c in chunks}
    linked = by_ordinal[drows[0].chunk_ordinal]
    assert linked.section_path == "Heaps" and "binary heap" in linked.text
    shown_docx = await passage_figures(env, docx.id, access_of(env))
    assert [drows[0].id in ids for ids in shown_docx] == [
        c.ordinal == drows[0].chunk_ordinal for c in chunks
    ]


async def test_figure_objects_live_under_the_files_directory_that_backups_copy(env: Env) -> None:
    doc = await ingest(env, make_figure_pdf(), "heaps.pdf")
    files = (Path(env.settings.data_dir) / "files").resolve()
    for row in await figure_rows(env, doc.id):
        assert files in env.storage.path_for(row.storage_key).resolve().parents


async def pending_keys(env: Env) -> dict[str, str]:
    async with env.database.read_session() as db:
        rows = await db.execute(select(StoragePending.key, StoragePending.reason))
        return {str(k): str(r) for k, r in rows.all()}


async def journal(env: Env, key: str, reason: str, *, age_s: float = 7200) -> None:
    async with env.database.session() as db:
        db.add(
            StoragePending(key=key, reason=reason, created_at=utcnow() - timedelta(seconds=age_s))
        )
        await db.commit()


async def sweep(env: Env) -> int:
    async with env.database.session() as db:
        return await storage_journal.sweep(db, env.storage)


async def put_object(env: Env, key: str) -> None:
    await env.storage.put(key, _one(b"\x89PNG data"))


async def test_ingest_leaves_no_pending_rows_and_reindex_settles_old_keys(env: Env) -> None:
    doc = await ingest(env, make_figure_pdf(), "heaps.pdf")
    assert await pending_keys(env) == {}  # new keys are referenced by the committed rows
    old_keys = {r.storage_key for r in await figure_rows(env, doc.id)}
    assert await pipeline.process_document(env.deps, doc.id) is pipeline.Outcome.READY
    assert await pending_keys(env) == {}  # old objects deleted, their rows dropped
    for key in old_keys:
        assert not await env.storage.exists(key)


async def test_sweep_deletes_only_journaled_unreferenced_keys(env: Env) -> None:
    doc = await ingest(env, make_figure_pdf(), "heaps.pdf")
    referenced = [r.storage_key for r in await figure_rows(env, doc.id)]
    orphan, young, plain = new_key(), new_key(), new_key()
    for key in (orphan, young, plain):
        await put_object(env, key)
    await journal(env, orphan, "figure_old")
    await journal(env, young, "figure_new", age_s=60)  # work may be in flight
    await journal(env, referenced[0], "figure_new")  # journaled but referenced
    assert await sweep(env) == 1
    assert not await env.storage.exists(orphan)
    assert await env.storage.exists(young)  # too young
    assert await env.storage.exists(plain)  # never journaled: not ours
    for key in [*referenced, doc.storage_key]:
        assert await env.storage.exists(key)
    assert set(await pending_keys(env)) == {young}  # settled rows are gone


async def test_sweep_never_deletes_an_unjournaled_object_even_with_an_empty_database(
    env: Env,
) -> None:
    """Regression: a worker pointed at a wrong, empty or older database must not delete uploads."""
    keys = [new_key() for _ in range(3)]
    for key in keys:
        await put_object(env, key)
        os.utime(env.storage.path_for(key), (time.time() - 7200,) * 2)
    assert await pending_keys(env) == {}
    assert await sweep(env) == 0
    for key in keys:
        assert await env.storage.exists(key)


async def test_crash_between_storing_and_committing_is_cleaned_by_the_sweep(env: Env) -> None:
    crashed = new_key()
    await put_object(env, crashed)  # the PNG was written and journaled, no figure row exists
    await journal(env, crashed, "figure_new")
    assert await sweep(env) == 1
    assert not await env.storage.exists(crashed)
    assert await pending_keys(env) == {}


async def test_missing_object_is_fine_and_its_row_is_dropped(env: Env) -> None:
    gone = new_key()
    await journal(env, gone, "figure_old")
    assert await sweep(env) == 1
    assert await pending_keys(env) == {}


async def test_failed_best_effort_delete_is_retried_by_the_sweep(env: Env) -> None:
    doc = await ingest(env, make_figure_pdf(), "heaps.pdf")
    old_keys = {r.storage_key for r in await figure_rows(env, doc.id)}
    real_delete = env.storage.delete
    failing = True

    class FailingDelete(LocalStorage):
        async def delete(self, key: str) -> None:
            if failing:
                raise StorageError("boom")
            await real_delete(key)

    env.deps.storage = FailingDelete(env.settings.data_dir)
    assert await pipeline.process_document(env.deps, doc.id) is pipeline.Outcome.READY
    assert set(await pending_keys(env)) == old_keys  # journaled, objects still there
    for key in old_keys:
        assert await env.storage.exists(key)
    async with env.database.session() as db:  # make the rows old enough for the sweep
        await db.execute(update(StoragePending).values(created_at=utcnow() - timedelta(hours=2)))
        await db.commit()
    failing = False
    async with env.database.session() as db:
        assert await storage_journal.sweep(db, env.deps.storage) == len(old_keys)
    for key in old_keys:
        assert not await env.storage.exists(key)
    assert await pending_keys(env) == {}
    for row in await figure_rows(env, doc.id):  # the new figures are untouched
        assert await env.storage.exists(row.storage_key)


async def test_delete_job_journals_figure_keys_so_a_failed_delete_is_retried(env: Env) -> None:
    doc = await ingest(env, make_figure_pdf(), "heaps.pdf")
    keys = {r.storage_key for r in await figure_rows(env, doc.id)}
    async with env.database.session() as db:
        row = await db.get(Document, doc.id)
        assert row is not None
        row.status = DocumentStatus.DELETING
        await db.commit()
    plain_delete = env.storage.delete

    class FailsOnFigures(LocalStorage):
        async def delete(self, key: str) -> None:
            if key in keys:
                raise StorageError("boom")
            await plain_delete(key)

    env.deps.storage = FailsOnFigures(env.settings.data_dir)
    assert await pipeline.delete_document(env.deps, doc.id) is True
    assert set(await pending_keys(env)) == keys
    async with env.database.session() as db:
        await db.execute(update(StoragePending).values(created_at=utcnow() - timedelta(hours=2)))
        await db.commit()
    assert await sweep(env) == len(keys)
    for key in keys:
        assert not await env.storage.exists(key)


async def _one(data: bytes) -> AsyncIterator[bytes]:
    yield data
