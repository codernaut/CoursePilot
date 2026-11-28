"""Journal of stored objects that may need removing (table ``storage_pending``).

A cleanup must never delete anything it did not itself create, so the sweep never lists the
storage backend: it only looks at keys that were journaled BEFORE their object was written (or
before an old object was replaced) and only deletes one that no ``documents`` / ``document_figures``
row references. A database that is empty, restored from an older backup or the wrong one therefore
cannot make the sweep delete uploaded course documents: their keys are not in its journal.
"""

from collections.abc import Iterable
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.base import utcnow
from app.models import Document, DocumentFigure, StoragePending
from app.storage import Storage

log = get_logger(__name__)

FIGURE_NEW = "figure_new"  # written, not yet referenced by a committed figure row
FIGURE_OLD = "figure_old"  # was referenced; replaced or deleted, object still to remove

SWEEP_MIN_AGE_S = 3600.0  # never touch a journal row younger than this (work in flight)
SWEEP_MAX_PER_RUN = 1000


async def record(db: AsyncSession, keys: Iterable[str], reason: str) -> None:
    """Journal ``keys`` (no commit). A key already journaled keeps its row."""
    for key in keys:
        await db.execute(
            sqlite_insert(StoragePending)
            .values(key=key, reason=reason, created_at=utcnow())
            .on_conflict_do_update(index_elements=["key"], set_={"reason": reason})
        )


async def forget(db: AsyncSession, keys: Iterable[str]) -> None:
    """Drop journal rows (no commit)."""
    wanted = list(keys)
    if wanted:
        await db.execute(delete(StoragePending).where(StoragePending.key.in_(wanted)))


async def sweep(
    db: AsyncSession,
    storage: Storage,
    *,
    min_age_s: float = SWEEP_MIN_AGE_S,
    limit: int = SWEEP_MAX_PER_RUN,
) -> int:
    """Settle journal rows older than ``min_age_s``: a still-referenced key just loses its row, any
    other key has its object deleted (a missing object is fine) and then its row. Returns how many
    objects were deleted."""
    cutoff = utcnow() - timedelta(seconds=min_age_s)
    rows = await db.execute(
        select(StoragePending.key)
        .where(StoragePending.created_at < cutoff)
        .order_by(StoragePending.created_at)
        .limit(limit)
    )
    candidates = [str(k) for k in rows.scalars()]
    if not candidates:
        return 0
    referenced: set[str] = set()
    for model in (Document, DocumentFigure):
        found = await db.execute(select(model.storage_key).where(model.storage_key.in_(candidates)))
        referenced.update(str(k) for k in found.scalars())
    await db.rollback()  # no snapshot held while deleting
    removed = 0
    done: list[str] = list(referenced)
    for key in candidates:
        if key in referenced:
            continue
        try:
            await storage.delete(key)
        except Exception as exc:  # keep the row; the next run retries
            log.warning("orphan_object_delete_failed", error=type(exc).__name__)
            continue
        removed += 1
        done.append(key)
    await forget(db, done)
    await db.commit()
    return removed
