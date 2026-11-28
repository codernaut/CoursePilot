import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import sqlite_vec
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from fastapi import FastAPI
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.db.base import Base, utcnow
from app.db.migrate import alembic_config, upgrade_to_head
from app.models import Block, Module, User, UserSession, Year
from app.models.enums import Role
from app.services import structure
from tests.conftest import make_settings

EXPECTED_TABLES = {
    "access_codes",
    "app_meta",
    "audit_log",
    "blocks",
    "chunk_vectors",
    "chunks",
    "chunks_fts",
    "conversations",
    "document_figures",
    "documents",
    "storage_pending",
    "guest_accounts",
    "jobs",
    "messages",
    "modules",
    "sessions",
    "users",
    "years",
}


def _run_in_thread(fn: Callable[..., Any], *args: Any) -> Any:
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(fn, *args).result()


def _sqlite(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    return conn


@pytest.fixture
def fresh(tmp_path: Path) -> Settings:
    """Settings pointing at a database that has NOT been migrated yet."""
    return make_settings(tmp_path, embedding_dim=16)


def test_migration_creates_everything_on_fresh_db(fresh: Settings, tmp_path: Path) -> None:
    _run_in_thread(upgrade_to_head, fresh)
    conn = _sqlite(tmp_path / "test.db")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables >= EXPECTED_TABLES
    assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0004",)
    meta = dict(conn.execute("SELECT key, value FROM app_meta"))
    assert meta == {
        "embedding_provider": fresh.embedding_provider,
        "embedding_model": fresh.embedding_model,
        "embedding_dim": "16",
    }


def test_virtual_tables_exist_with_configured_dimension(fresh: Settings, tmp_path: Path) -> None:
    _run_in_thread(upgrade_to_head, fresh)
    conn = _sqlite(tmp_path / "test.db")
    ddl = dict(
        conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE name IN ('chunk_vectors', 'chunks_fts')"
        )
    )
    assert "vec0" in ddl["chunk_vectors"]
    assert "float[16]" in ddl["chunk_vectors"]
    assert "distance_metric=cosine" in ddl["chunk_vectors"]
    assert "fts5" in ddl["chunks_fts"].lower()
    assert "porter unicode61" in ddl["chunks_fts"]


def test_vector_and_fulltext_round_trip(fresh: Settings, tmp_path: Path) -> None:
    _run_in_thread(upgrade_to_head, fresh)
    conn = _sqlite(tmp_path / "test.db")
    near = [1.0] + [0.0] * 15
    far = [0.0, 1.0] + [0.0] * 14
    conn.execute(
        "INSERT INTO chunk_vectors(rowid, embedding) VALUES (?, ?)",
        (1, sqlite_vec.serialize_float32(near)),
    )
    conn.execute(
        "INSERT INTO chunk_vectors(rowid, embedding) VALUES (?, ?)",
        (2, sqlite_vec.serialize_float32(far)),
    )
    rows = conn.execute(
        "SELECT rowid, distance FROM chunk_vectors WHERE embedding MATCH ? AND k = 2 "
        "ORDER BY distance",
        (sqlite_vec.serialize_float32(near),),
    ).fetchall()
    assert [r[0] for r in rows] == [1, 2]
    assert rows[0][1] == pytest.approx(0.0, abs=1e-6)
    conn.execute("INSERT INTO chunks_fts(rowid, embed_text) VALUES (1, 'Running quickly')")
    hit = conn.execute(
        "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?", ('"run"',)
    ).fetchall()
    assert hit == [(1,)]  # porter stemming


def test_models_and_migration_agree(fresh: Settings, tmp_path: Path) -> None:
    """No pending autogenerate differences (virtual tables are excluded by name)."""
    _run_in_thread(upgrade_to_head, fresh)
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")

    @event.listens_for(engine, "connect")
    def _load_vec(dbapi_connection, _record):  # type: ignore[no-untyped-def]
        dbapi_connection.enable_load_extension(True)
        sqlite_vec.load(dbapi_connection)

    def include(obj, name, type_, reflected, compare_to):  # type: ignore[no-untyped-def]
        return not (type_ == "table" and name and name.startswith(("chunk_vectors", "chunks_fts")))

    with engine.connect() as connection:
        ctx = MigrationContext.configure(
            connection,
            opts={"include_object": include, "render_as_batch": True},
        )
        diff = compare_metadata(ctx, Base.metadata)
    engine.dispose()
    assert diff == []


def test_downgrade_removes_everything(fresh: Settings, tmp_path: Path) -> None:
    _run_in_thread(upgrade_to_head, fresh)
    _run_in_thread(command.downgrade, alembic_config(fresh), "base")
    conn = _sqlite(tmp_path / "test.db")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not (EXPECTED_TABLES & tables)


def test_upgrade_is_idempotent(fresh: Settings) -> None:
    _run_in_thread(upgrade_to_head, fresh)
    _run_in_thread(upgrade_to_head, fresh)


async def test_connection_pragmas_and_vec_loaded(app: FastAPI) -> None:
    async with app.state.database.session() as db:
        assert (await db.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
        assert (await db.execute(text("PRAGMA foreign_keys"))).scalar() == 1
        assert (await db.execute(text("PRAGMA busy_timeout"))).scalar() == 10_000
        assert (await db.execute(text("PRAGMA synchronous"))).scalar() == 1  # NORMAL
        assert (await db.execute(text("SELECT vec_version()"))).scalar()


async def test_foreign_keys_are_enforced(app: FastAPI) -> None:
    async with app.state.database.session() as db:
        db.add(
            UserSession(
                user_id="0" * 32,
                token_hash="a" * 64,
                csrf_token="c",
                expires_at=utcnow(),
                last_seen_at=utcnow(),
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()


async def test_write_sessions_use_begin_immediate_and_read_sessions_do_not(
    app: FastAPI, settings: Settings
) -> None:
    database = app.state.database
    path = settings.database_url.removeprefix("sqlite+aiosqlite:///")
    async with database.session() as writer:
        await writer.execute(text("SELECT 1"))  # first statement opens BEGIN IMMEDIATE
        other = sqlite3.connect(path, timeout=0.1)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")  # the write lock is already held
        finally:
            other.close()
        async with database.read_session() as reader:  # readers are not blocked (WAL)
            assert (await reader.execute(text("SELECT count(*) FROM users"))).scalar() == 0


async def test_timestamps_round_trip_as_aware_utc(app: FastAPI) -> None:
    async with app.state.database.session() as db:
        user = User(
            email="t@example.edu",
            display_name="T",
            role=Role.STUDENT,
            password_hash="x",
        )
        db.add(user)
        await db.commit()
    async with app.state.database.read_session() as db:
        row = (await db.execute(select(User))).scalar_one()
    assert row.created_at.tzinfo is UTC
    assert abs((datetime.now(UTC) - row.created_at).total_seconds()) < 60
    assert row.must_change_password is True  # new accounts must change their password
    assert len(row.id) == 32


async def test_naive_datetimes_are_rejected(app: FastAPI) -> None:
    from sqlalchemy.exc import StatementError

    async with app.state.database.session() as db:
        db.add(
            UserSession(
                user_id="0" * 32,
                token_hash="b" * 64,
                csrf_token="c",
                expires_at=datetime(2030, 1, 1),
                last_seen_at=utcnow(),
            )
        )
        with pytest.raises((StatementError, ValueError)):
            await db.commit()


async def test_seed_structure_counts(app: FastAPI) -> None:
    async with app.state.database.session() as db:
        result = await structure.seed_structure(db, years=3, blocks_per_year=3, modules_per_block=3)
    assert (result.years, result.blocks, result.modules) == (3, 9, 27)
    async with app.state.database.read_session() as db:
        assert len((await db.execute(select(Module))).scalars().all()) == 27
        years = (await db.execute(select(Year).order_by(Year.number))).scalars().all()
        assert [y.title for y in years] == ["Year 1", "Year 2", "Year 3"]


async def test_seed_structure_is_idempotent(app: FastAPI) -> None:
    async with app.state.database.session() as db:
        await structure.seed_structure(db, years=3, blocks_per_year=3, modules_per_block=3)
    async with app.state.database.session() as db:
        again = await structure.seed_structure(db, years=3, blocks_per_year=3, modules_per_block=3)
    assert again.total == 0
    async with app.state.database.read_session() as db:
        assert len((await db.execute(select(Module))).scalars().all()) == 27


async def test_seed_structure_never_renames_or_deletes(app: FastAPI) -> None:
    async with app.state.database.session() as db:
        await structure.seed_structure(db, years=3, blocks_per_year=3, modules_per_block=3)
    async with app.state.database.session() as db:
        year = (await db.execute(select(Year).where(Year.number == 1))).scalar_one()
        year.title = "Foundations"
        module = (await db.execute(select(Module).order_by(Module.number))).scalars().first()
        assert module is not None
        module.title = "Custom"
        module.description = "kept"
        module_id = module.id
        await db.commit()
    async with app.state.database.session() as db:
        # Growing adds only the missing rows ...
        grown = await structure.seed_structure(db, years=4, blocks_per_year=3, modules_per_block=4)
        assert grown.years == 1
        assert (grown.blocks, grown.modules) == (3, 21)  # new year: 3x4; old blocks: +1 each
    async with app.state.database.session() as db:
        # ... and shrinking deletes nothing.
        shrunk = await structure.seed_structure(db, years=1, blocks_per_year=1, modules_per_block=1)
        assert shrunk.total == 0
    async with app.state.database.read_session() as db:
        assert (
            await db.execute(select(Year).where(Year.number == 1))
        ).scalar_one().title == "Foundations"
        module = await db.get(Module, module_id)
        assert module is not None
        assert (module.title, module.description) == ("Custom", "kept")
        assert len((await db.execute(select(Year))).scalars().all()) == 4
        assert len((await db.execute(select(Block))).scalars().all()) == 12


def test_migration_0002_keeps_documents_and_chunks_in_both_directions(
    fresh: Settings, tmp_path: Path
) -> None:
    """The `reindexing` column is added to (and dropped from) a table other tables point at, with
    data in it: no document, chunk or job may be lost by the batch table rebuild."""
    _run_in_thread(upgrade_to_head, fresh)
    _run_in_thread(command.downgrade, alembic_config(fresh), "0001")
    conn = _sqlite(tmp_path / "test.db")
    now = "2026-01-01 00:00:00.000000"
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        "INSERT INTO users (id, email, password_hash, display_name, role, is_active, "
        "must_change_password, created_at, updated_at) "
        f"VALUES ('u', 'a@x.edu', 'h', 'A', 'faculty', 1, 0, '{now}', '{now}')"
    )
    conn.execute(
        "INSERT INTO years (id, number, title, created_at, updated_at) "
        f"VALUES ('y', 1, 'Y', '{now}', '{now}')"
    )
    conn.execute(
        "INSERT INTO blocks (id, year_id, number, title, created_at, updated_at) "
        f"VALUES ('b', 'y', 1, 'B', '{now}', '{now}')"
    )
    conn.execute(
        "INSERT INTO modules (id, block_id, number, title, description, web_search_enabled, "
        f"created_at, updated_at) VALUES ('m', 'b', 1, 'M', '', 1, '{now}', '{now}')"
    )
    conn.execute(
        "INSERT INTO documents (id, module_id, uploaded_by, title, original_filename, mime_type, "
        "size_bytes, storage_key, content_sha256, status, created_at, updated_at) VALUES "
        f"('d', 'm', 'u', 'T', 'f.md', 'text/markdown', 1, '{'0' * 32}', 'sha', 'ready', "
        f"'{now}', '{now}')"
    )
    conn.execute(
        "INSERT INTO chunks (id, document_id, module_id, block_id, year_id, ordinal, text, "
        "embed_text, token_count, embedding_model, metadata, created_at, updated_at) VALUES "
        f"('c', 'd', 'm', 'b', 'y', 0, 't', 'e', 1, 'mod', '{{}}', '{now}', '{now}')"
    )
    conn.commit()
    conn.close()

    for step in (
        lambda: upgrade_to_head(fresh),
        lambda: command.downgrade(alembic_config(fresh), "0001"),
        lambda: upgrade_to_head(fresh),
    ):
        _run_in_thread(step)
        check = _sqlite(tmp_path / "test.db")
        assert check.execute("SELECT count(*) FROM documents").fetchone() == (1,)
        assert check.execute("SELECT count(*) FROM chunks").fetchone() == (1,)
        check.close()
    final = _sqlite(tmp_path / "test.db")
    assert final.execute("SELECT reindexing FROM documents").fetchone() == (0,)


def test_migration_0003_guest_role_in_both_directions(fresh: Settings, tmp_path: Path) -> None:
    """Upgrading widens the role check (existing users untouched, no table rebuild); a guest row
    is accepted; downgrading removes guests and their data and restores the old check."""
    _run_in_thread(upgrade_to_head, fresh)
    _run_in_thread(command.downgrade, alembic_config(fresh), "0002")
    conn = _sqlite(tmp_path / "test.db")
    now = "2026-01-01 00:00:00.000000"
    conn.execute("PRAGMA foreign_keys=ON")
    insert = (
        "INSERT INTO users (id, email, password_hash, display_name, role, is_active, "
        "must_change_password, created_at, updated_at) "
        f"VALUES (?, ?, 'h', 'N', ?, 1, 0, '{now}', '{now}')"
    )
    conn.execute(insert, ("u1", "a@x.edu", "faculty"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, ("g1", "g@guest.invalid", "guest"))
    conn.commit()
    conn.close()

    _run_in_thread(upgrade_to_head, fresh)
    conn = _sqlite(tmp_path / "test.db")
    conn.execute("PRAGMA foreign_keys=ON")
    assert conn.execute("SELECT role FROM users WHERE id = 'u1'").fetchone() == ("faculty",)
    conn.execute(insert, ("g1", "g@guest.invalid", "guest"))
    conn.execute(
        "INSERT INTO conversations (id, user_id, title, thread_id, created_at, updated_at) "
        f"VALUES ('c1', 'g1', 'T', 'c1', '{now}', '{now}')"
    )
    conn.execute(
        "INSERT INTO sessions (id, user_id, token_hash, csrf_token, expires_at, last_seen_at, "
        f"created_at, updated_at) VALUES ('s1', 'g1', 'h', 'c', '{now}', '{now}', '{now}', '{now}')"
    )
    conn.execute(
        "INSERT INTO audit_log (id, actor_id, action, details, created_at, updated_at) "
        f"VALUES ('a1', 'g1', 'guest_redeemed', '{{}}', '{now}', '{now}')"
    )
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, ("x", "x@x.edu", "janitor"))
    conn.close()

    _run_in_thread(command.downgrade, alembic_config(fresh), "0002")
    conn = _sqlite(tmp_path / "test.db")
    assert conn.execute("SELECT id FROM users").fetchall() == [("u1",)]
    assert conn.execute("SELECT count(*) FROM conversations").fetchone() == (0,)
    assert conn.execute("SELECT actor_id FROM audit_log").fetchone() == (None,)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not tables & {"access_codes", "guest_accounts"}
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, ("g2", "g2@guest.invalid", "guest"))
    conn.close()
    _run_in_thread(upgrade_to_head, fresh)


def test_migration_0003_upgrade_from_real_0002_database_with_data(
    fresh: Settings, tmp_path: Path
) -> None:
    """Upgrade a database built by migrations 0001 -> 0002 (the owner's real path), populated
    with users, documents, chunks, vec0 and FTS rows and a conversation: nothing is lost, the
    integrity check passes, foreign keys stay enforced and guests become insertable."""
    _run_in_thread(command.upgrade, alembic_config(fresh), "0002")
    conn = _sqlite(tmp_path / "test.db")
    users_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'users'").fetchone()[0]
    assert "'student')" in users_sql and "guest" not in users_sql
    now = "2026-01-01 00:00:00.000000"
    conn.execute(
        "INSERT INTO users (id, email, password_hash, display_name, role, is_active, "
        "must_change_password, created_at, updated_at) VALUES "
        f"('u', 'f@x.edu', 'h', 'F', 'faculty', 1, 0, '{now}', '{now}')"
    )
    conn.execute(
        "INSERT INTO years (id, number, title, created_at, updated_at) "
        f"VALUES ('y', 1, 'Y', '{now}', '{now}')"
    )
    conn.execute(
        "INSERT INTO blocks (id, year_id, number, title, created_at, updated_at) "
        f"VALUES ('b', 'y', 1, 'B', '{now}', '{now}')"
    )
    conn.execute(
        "INSERT INTO modules (id, block_id, number, title, description, web_search_enabled, "
        f"created_at, updated_at) VALUES ('m', 'b', 1, 'M', '', 1, '{now}', '{now}')"
    )
    conn.execute(
        "INSERT INTO documents (id, module_id, uploaded_by, title, original_filename, mime_type, "
        "size_bytes, storage_key, content_sha256, status, created_at, updated_at) VALUES "
        f"('d', 'm', 'u', 'T', 'f.md', 'text/markdown', 1, '{'0' * 32}', 'sha', 'ready', "
        f"'{now}', '{now}')"
    )
    conn.execute(
        "INSERT INTO chunks (id, document_id, module_id, block_id, year_id, ordinal, text, "
        "embed_text, token_count, embedding_model, metadata, created_at, updated_at) VALUES "
        f"('c', 'd', 'm', 'b', 'y', 0, 't', 'running fast', 1, 'mod', '{{}}', '{now}', '{now}')"
    )
    seq = conn.execute("SELECT seq FROM chunks WHERE id = 'c'").fetchone()[0]
    conn.execute(
        "INSERT INTO chunk_vectors(rowid, embedding) VALUES (?, ?)",
        (seq, sqlite_vec.serialize_float32([1.0] + [0.0] * 15)),
    )
    conn.execute("INSERT INTO chunks_fts(rowid, embed_text) VALUES (?, 'running fast')", (seq,))
    conn.execute(
        "INSERT INTO conversations (id, user_id, title, thread_id, created_at, updated_at) "
        f"VALUES ('cv', 'u', 'T', 'cv', '{now}', '{now}')"
    )
    conn.commit()
    conn.close()

    _run_in_thread(upgrade_to_head, fresh)

    conn = _sqlite(tmp_path / "test.db")
    assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    for table in ("users", "documents", "chunks", "conversations", "chunk_vectors"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (1,), table
    assert conn.execute(
        "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH '\"run\"'"
    ).fetchall() == [(seq,)]
    knn = conn.execute(
        "SELECT rowid FROM chunk_vectors WHERE embedding MATCH ? AND k = 1",
        (sqlite_vec.serialize_float32([1.0] + [0.0] * 15),),
    ).fetchall()
    assert knn == [(seq,)]
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        "INSERT INTO users (id, email, password_hash, display_name, role, is_active, "
        "must_change_password, created_at, updated_at) VALUES "
        f"('g', 'g@guest.invalid', '!', 'G', 'guest', 1, 0, '{now}', '{now}')"
    )
    with pytest.raises(sqlite3.IntegrityError):  # foreign keys still enforced
        conn.execute(
            "INSERT INTO conversations (id, user_id, title, thread_id, created_at, updated_at) "
            f"VALUES ('bad', 'nobody', 'T', 'bad', '{now}', '{now}')"
        )
    conn.rollback()
    conn.close()
    # A second upgrade is a no-op and a full down/up cycle still passes the integrity check.
    _run_in_thread(upgrade_to_head, fresh)
    _run_in_thread(command.downgrade, alembic_config(fresh), "0002")
    conn = _sqlite(tmp_path / "test.db")
    assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert conn.execute("SELECT count(*) FROM users").fetchone() == (1,)
    conn.close()
