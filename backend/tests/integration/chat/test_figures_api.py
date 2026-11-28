"""Figures over HTTP: GET /figures/{id} access rules and headers, figures in GET /chunks and in the
SSE ``citations`` event (stored with the message). Uses the chat fixtures (fake embedder + LLM)."""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import Settings
from app.ingestion import pipeline
from app.ingestion.pipeline import PipelineDeps
from app.models import Conversation, Document, DocumentFigure, Message
from app.models.enums import DocumentStatus, Role
from tests.conftest import Actor, insert_document, insert_user
from tests.figure_docs import make_figure_pdf
from tests.integration.chat.conftest import Llms, sse_of
from tests.integration.chat.test_guest_access import make_code, new_client, post_guest
from tests.integration.search.conftest import fake_embedder, module_ids

ActorFactory = Callable[..., Awaitable[Actor]]
QUESTION = "What does a binary heap keep at the root?"


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"figures_enabled": True})


async def ingest_pdf(app: FastAPI, settings: Settings, module_id: str) -> Document:
    uploader = await insert_user(app, email=f"up-{module_id[:6]}@example.edu", role=Role.FACULTY)
    document = await insert_document(
        app,
        module_id=module_id,
        uploaded_by=uploader.id,
        content=make_figure_pdf(),
        filename="heaps.pdf",
        title="Heaps",
        status=DocumentStatus.UPLOADED,
    )
    deps = PipelineDeps(
        database=app.state.database,
        storage=app.state.storage,
        settings=settings,
        embedder_factory=fake_embedder,
    )
    await pipeline.process_document(deps, document.id)
    return document


async def figure_ids(app: FastAPI, document_id: str) -> list[str]:
    async with app.state.database.read_session() as db:
        rows = await db.execute(
            select(DocumentFigure.id)
            .where(DocumentFigure.document_id == document_id)
            .order_by(DocumentFigure.ordinal)
        )
        return [str(i) for i in rows.scalars()]


@pytest.fixture
async def heaps(app: FastAPI, settings: Settings, seeded: None) -> dict[str, Any]:
    mods = await module_ids(app)
    document = await ingest_pdf(app, settings, mods["1.1.1"])
    ids = await figure_ids(app, document.id)
    assert len(ids) == 2
    return {"mods": mods, "document": document, "figures": ids}


async def test_student_gets_the_png_with_safe_headers(
    make_actor: ActorFactory, heaps: dict[str, Any]
) -> None:
    student = await make_actor(Role.STUDENT)
    response = await student.client.get(f"/api/v1/figures/{heaps['figures'][0]}")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert response.headers["cache-control"] == "private, no-cache"
    assert response.headers["content-disposition"] == "inline"
    etag = response.headers["etag"]
    again = await student.client.get(
        f"/api/v1/figures/{heaps['figures'][0]}", headers={"If-None-Match": etag}
    )
    assert again.status_code == 304
    assert again.content == b""
    assert response.content.startswith(b"\x89PNG")
    assert int(response.headers["content-length"]) == len(response.content)


async def test_every_account_role_can_read_figures(
    make_actor: ActorFactory, heaps: dict[str, Any]
) -> None:
    for role in (Role.ADMIN, Role.FACULTY, Role.STUDENT):
        actor = await make_actor(role)
        assert (await actor.client.get(f"/api/v1/figures/{heaps['figures'][1]}")).status_code == 200


async def test_anonymous_is_401_and_unknown_id_is_404(
    client: AsyncClient, make_actor: ActorFactory, heaps: dict[str, Any]
) -> None:
    assert (await client.get(f"/api/v1/figures/{heaps['figures'][0]}")).status_code == 401
    student = await make_actor(Role.STUDENT)
    missing = await student.client.get("/api/v1/figures/" + "0" * 32)
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"


async def test_guest_reads_figures_of_its_own_module_only(
    app: FastAPI, settings: Settings, heaps: dict[str, Any]
) -> None:
    mods = heaps["mods"]
    other = await ingest_pdf(app, settings, mods["1.1.2"])
    other_ids = await figure_ids(app, other.id)
    teacher = await insert_user(app, email="teacher@example.edu", role=Role.FACULTY)
    _, plain = await make_code(app, teacher, mods["1.1.1"])
    client = await new_client(app)
    try:
        assert (await post_guest(client, plain)).status_code == 200
        own = await client.get(f"/api/v1/figures/{heaps['figures'][0]}")
        assert own.status_code == 200 and own.content.startswith(b"\x89PNG")
        foreign = await client.get(f"/api/v1/figures/{other_ids[0]}")
        assert foreign.status_code == 404
    finally:
        await client.aclose()


async def test_ended_guest_code_stops_figures(app: FastAPI, heaps: dict[str, Any]) -> None:
    teacher = await insert_user(app, email="teacher2@example.edu", role=Role.FACULTY)
    code, plain = await make_code(app, teacher, heaps["mods"]["1.1.1"])
    client = await new_client(app)
    try:
        assert (await post_guest(client, plain)).status_code == 200
        async with app.state.database.session() as db:
            from app.db.base import utcnow
            from app.models import AccessCode

            row = await db.get(AccessCode, code.id)
            assert row is not None
            row.revoked_at = utcnow()
            await db.commit()
        assert (await client.get(f"/api/v1/figures/{heaps['figures'][0]}")).status_code == 401
    finally:
        await client.aclose()


async def test_hidden_year_figures_are_404(
    app: FastAPI, settings: Settings, make_actor: ActorFactory, heaps: dict[str, Any]
) -> None:
    year_two = await ingest_pdf(app, settings, heaps["mods"]["2.1.1"])
    hidden = (await figure_ids(app, year_two.id))[0]
    student = await make_actor(Role.STUDENT)
    assert (await student.client.get(f"/api/v1/figures/{hidden}")).status_code == 200
    app.state.settings = settings.model_copy(update={"visible_years": [1]})
    assert (await student.client.get(f"/api/v1/figures/{hidden}")).status_code == 404
    assert (await student.client.get(f"/api/v1/figures/{heaps['figures'][0]}")).status_code == 200


async def test_figures_switched_off_are_404(
    app: FastAPI, settings: Settings, make_actor: ActorFactory, heaps: dict[str, Any]
) -> None:
    student = await make_actor(Role.STUDENT)
    app.state.settings = settings.model_copy(update={"figures_enabled": False})
    assert (await student.client.get(f"/api/v1/figures/{heaps['figures'][0]}")).status_code == 404


async def test_not_ready_documents_hide_their_figures(
    app: FastAPI, make_actor: ActorFactory, heaps: dict[str, Any]
) -> None:
    student = await make_actor(Role.STUDENT)
    for status in (DocumentStatus.PROCESSING, DocumentStatus.DELETING, DocumentStatus.FAILED):
        async with app.state.database.session() as db:
            row = await db.get(Document, heaps["document"].id)
            assert row is not None
            row.status = status
            await db.commit()
        response = await student.client.get(f"/api/v1/figures/{heaps['figures'][0]}")
        assert response.status_code == 404, status


async def chunk_id_of(app: FastAPI, document_id: str) -> str:
    from app.models import Chunk

    async with app.state.database.read_session() as db:
        rows = await db.execute(
            select(Chunk.id).where(Chunk.document_id == document_id).order_by(Chunk.ordinal)
        )
        return str(rows.scalars().first())


async def test_passage_lists_its_figures(
    app: FastAPI, make_actor: ActorFactory, heaps: dict[str, Any]
) -> None:
    student = await make_actor(Role.STUDENT)
    chunk_id = await chunk_id_of(app, heaps["document"].id)
    response = await student.client.get(f"/api/v1/chunks/{chunk_id}")
    assert response.status_code == 200
    figures = response.json()["figures"]
    assert [f["id"] for f in figures] == heaps["figures"]
    first = figures[0]
    assert first["url"] == f"/api/v1/figures/{first['id']}"
    assert first["page"] == 1 and first["slide_number"] is None
    assert first["caption"].startswith("Figure 1")
    assert first["width"] == 300 and first["height"] == 200


async def test_passage_has_no_figures_when_switched_off(
    app: FastAPI, settings: Settings, make_actor: ActorFactory, heaps: dict[str, Any]
) -> None:
    student = await make_actor(Role.STUDENT)
    chunk_id = await chunk_id_of(app, heaps["document"].id)
    app.state.settings = settings.model_copy(update={"figures_enabled": False})
    assert (await student.client.get(f"/api/v1/chunks/{chunk_id}")).json()["figures"] == []


async def test_chat_citations_carry_figures_and_are_stored(
    app: FastAPI, make_actor: ActorFactory, heaps: dict[str, Any], llms: Llms
) -> None:
    llms.main.responder = lambda m: "A heap keeps the largest item at the root [C1]."
    student = await make_actor(Role.STUDENT)
    response = await student.client.post(
        "/api/v1/chat",
        json={"message": QUESTION, "module_id": heaps["mods"]["1.1.1"]},
        headers=student.headers,
    )
    events = dict(sse_of(response))
    (citation,) = events["citations"]["citations"]
    assert [f["id"] for f in citation["figures"]] == heaps["figures"]
    assert citation["figures"][0]["url"].startswith("/api/v1/figures/")
    assert citation["marker"] == "C1" and citation["document_title"] == "Heaps"  # unchanged fields

    async with app.state.database.read_session() as db:
        stored = (await db.execute(select(Message).where(Message.role == "assistant"))).scalar_one()
        conversation = await db.get(Conversation, stored.conversation_id)
    assert conversation is not None
    assert [f["id"] for f in stored.citations[0]["figures"]] == heaps["figures"]
    detail = (await student.client.get(f"/api/v1/conversations/{conversation.id}")).json()
    assistant = next(m for m in detail["messages"] if m["role"] == "assistant")
    assert [f["id"] for f in assistant["citations"][0]["figures"]] == heaps["figures"]


async def test_chat_citations_have_no_figures_key_when_switched_off(
    app: FastAPI,
    settings: Settings,
    make_actor: ActorFactory,
    heaps: dict[str, Any],
    llms: Llms,
) -> None:
    app.state.settings = settings.model_copy(update={"figures_enabled": False})
    llms.main.responder = lambda m: "A heap keeps the largest item at the root [C1]."
    student = await make_actor(Role.STUDENT)
    response = await student.client.post(
        "/api/v1/chat",
        json={"message": QUESTION, "module_id": heaps["mods"]["1.1.1"]},
        headers=student.headers,
    )
    (citation,) = dict(sse_of(response))["citations"]["citations"]
    assert "figures" not in citation


async def test_guest_chat_citations_carry_figures(
    app: FastAPI, heaps: dict[str, Any], llms: Llms
) -> None:
    llms.main.responder = lambda m: "A heap keeps the largest item at the root [C1]."
    teacher = await insert_user(app, email="teacher3@example.edu", role=Role.FACULTY)
    _, plain = await make_code(app, teacher, heaps["mods"]["1.1.1"])
    client = await new_client(app)
    try:
        login = await post_guest(client, plain)
        csrf = login.json()["csrf_token"]
        response = await client.post(
            "/api/v1/chat",
            json={"message": QUESTION, "module_id": heaps["mods"]["1.1.1"]},
            headers={"X-CSRF-Token": csrf},
        )
        (citation,) = dict(sse_of(response))["citations"]["citations"]
        assert [f["id"] for f in citation["figures"]] == heaps["figures"]
    finally:
        await client.aclose()


async def test_prompt_mentions_figures_only_when_enabled(
    app: FastAPI, settings: Settings, make_actor: ActorFactory, heaps: dict[str, Any], llms: Llms
) -> None:
    from app.agent.prompts import PROMPT_VERSION

    assert PROMPT_VERSION == "chat-2026-11-28.3"
    student = await make_actor(Role.STUDENT)
    body = {"message": QUESTION, "module_id": heaps["mods"]["1.1.1"]}
    await student.client.post("/api/v1/chat", json=body, headers=student.headers)
    assert "shown to the student automatically" in str(llms.main.calls[-1][0].content)
    app.state.settings = settings.model_copy(update={"figures_enabled": False})
    await student.client.post("/api/v1/chat", json=body, headers=student.headers)
    assert "shown to the student automatically" not in str(llms.main.calls[-1][0].content)
