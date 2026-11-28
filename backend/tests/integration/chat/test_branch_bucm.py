"""PathAssistant.BUCM branch, phase 1: APP_NAME, VISIBLE_YEARS, DOCUMENT_DOWNLOADS_ENABLED,
CITATION_STYLE and the list/format prompt rules. The settings here are the branch defaults, set
explicitly (the shared test settings use neutral values so the rest of the suite is unchanged)."""

import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select

from app.agent.prompts import PROMPT_VERSION
from app.core.config import Settings
from app.models import Chunk, Document
from app.models.enums import Role
from app.services import access_codes, auth
from app.services.auth import LoginThrottle
from tests.conftest import Actor, insert_user, make_settings
from tests.ingest_support import DIM, MODEL, configure_fake_index
from tests.integration.chat.conftest import Llms, sse_of
from tests.integration.search.conftest import ingest_markdown

ActorFactory = Callable[..., Awaitable[Actor]]
LEDGERS = (
    "# Ledgers\n\nDouble entry bookkeeping records every transaction as a debit and a credit.\n"
)
LEDGER_Q = "double entry bookkeeping debit credit"
HEAP_Q = "binary heap root of the tree"


@pytest.fixture
def settings(tmp_path: Path, template_db: Path) -> Settings:
    shutil.copyfile(template_db, tmp_path / "test.db")
    configure_fake_index(tmp_path / "test.db")
    return make_settings(
        tmp_path,
        embedding_provider="fake",
        embedding_model=MODEL,
        embedding_dim=DIM,
        app_name="PathAssistant.BUCM",
        visible_years=[1],
        document_downloads_enabled=False,
        citation_style="summary",
        retrieval_llm_chars=2500,
        llm_max_output_tokens=2048,
    )


@pytest.fixture
async def hidden(app: FastAPI, settings: Settings, corpus: dict[str, Any]) -> dict[str, Any]:
    """A document in Year 2 (hidden by VISIBLE_YEARS=1)."""
    mods = corpus["mods"]
    doc = await ingest_markdown(
        app, settings, module_id=mods["2.1.1"], title="Ledgers", body=LEDGERS
    )
    return {"module_id": mods["2.1.1"], "doc": doc}


async def chunk_id_of(app: FastAPI, document_id: str) -> str:
    async with app.state.database.read_session() as db:
        return str(
            (await db.execute(select(Chunk.id).where(Chunk.document_id == document_id)))
            .scalars()
            .first()
        )


def test_branch_defaults() -> None:
    s = Settings(_env_file=None)
    assert s.app_name == "PathAssistant.BUCM"
    assert s.visible_years == [3]
    assert s.document_downloads_enabled is False
    assert s.citation_style == "summary"
    assert s.retrieval_llm_chars == 2500
    assert s.llm_max_output_tokens == 2048


def test_visible_years_parsing_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VISIBLE_YEARS", "")
    assert Settings(_env_file=None).visible_years == []
    monkeypatch.setenv("VISIBLE_YEARS", "3, 2")
    assert Settings(_env_file=None).visible_years == [2, 3]
    monkeypatch.setenv("VISIBLE_YEARS", "4")
    with pytest.raises(ValueError, match="VISIBLE_YEARS"):
        Settings(_env_file=None)
    monkeypatch.setenv("VISIBLE_YEARS", "0")
    with pytest.raises(ValueError, match="VISIBLE_YEARS"):
        Settings(_env_file=None)


def test_prompt_version_was_bumped_and_prompt_has_the_new_rules() -> None:
    from app.agent import prompts

    assert PROMPT_VERSION != "chat-2026-11-17.1"
    summary = prompts.build_system_prompt(
        None, app_name="PathAssistant.BUCM", citation_style="summary"
    )
    assert "You are PathAssistant.BUCM" in summary and "CoursePilot" not in summary
    assert "at most ONE citation marker group per paragraph" in summary
    assert "```flowchart" in summary and "pipe tables" in summary
    assert "reproduce ALL the items" in summary and "cut off" in summary
    inline = prompts.build_system_prompt(None, citation_style="inline")
    assert "at most ONE citation marker" not in inline
    assert "Cite every factual claim" in inline
    assert "reproduce ALL the items" in inline  # the list rule applies in both styles


# -- app name ------------------------------------------------------------------------------


async def test_pages_use_the_app_name(client: AsyncClient, make_actor: ActorFactory) -> None:
    login = (await client.get("/login")).text
    assert "PathAssistant.BUCM" in login and "CoursePilot" not in login
    student = await make_actor(Role.STUDENT)
    for path in ("/", "/chat", "/search", "/materials", "/structure"):
        html = (await student.client.get(path)).text
        assert "PathAssistant.BUCM" in html, path
        assert "CoursePilot" not in html, path


async def test_openapi_title_uses_the_app_name(app: FastAPI) -> None:
    assert app.title == "PathAssistant.BUCM API"


async def test_chat_prompt_names_the_app_and_uses_the_summary_rule(
    make_actor: ActorFactory, corpus: dict[str, Any], llms: Llms
) -> None:
    student = await make_actor(Role.STUDENT)
    response = await student.client.post(
        "/api/v1/chat", json={"message": HEAP_Q}, headers=student.headers
    )
    sse_of(response)
    system = str(llms.main.calls[0][0].content)
    assert "You are PathAssistant.BUCM" in system
    assert "at most ONE citation marker group per paragraph" in system


# -- VISIBLE_YEARS -------------------------------------------------------------------------


async def test_hidden_years_vanish_from_pages_and_structure_api(
    make_actor: ActorFactory, hidden: dict[str, Any]
) -> None:
    student = await make_actor(Role.STUDENT)
    tree = (await student.client.get("/api/v1/structure")).json()
    assert [y["number"] for y in tree["years"]] == [1]
    for path in ("/", "/materials", "/chat", "/search"):
        html = (await student.client.get(path)).text
        assert "Year 1" in html and "Year 2" not in html and "Year 3" not in html, path
    admin = await make_actor(Role.ADMIN)
    html = (await admin.client.get("/structure")).text
    assert "Year 1" in html and "Year 2" not in html


async def test_hidden_module_is_404_everywhere(
    make_actor: ActorFactory, hidden: dict[str, Any]
) -> None:
    module_id = hidden["module_id"]
    doc_id = hidden["doc"].id
    faculty = await make_actor(Role.FACULTY)
    c, h = faculty.client, faculty.headers
    assert (await c.get(f"/api/v1/modules/{module_id}")).status_code == 404
    assert (
        await c.patch(f"/api/v1/modules/{module_id}", json={"title": "x"}, headers=h)
    ).status_code == 404
    assert (await c.get(f"/api/v1/modules/{module_id}/documents")).status_code == 404
    assert (
        await c.post(
            f"/api/v1/modules/{module_id}/documents",
            files=[("file", ("a.md", b"# A\n\ntext\n", "text/markdown"))],
            headers=h,
        )
    ).status_code == 404
    assert (await c.get(f"/api/v1/documents/{doc_id}")).status_code == 404
    assert (
        await c.patch(f"/api/v1/documents/{doc_id}", json={"title": "x"}, headers=h)
    ).status_code == 404
    assert (await c.post(f"/api/v1/documents/{doc_id}/reindex", headers=h)).status_code == 404
    assert (await c.delete(f"/api/v1/documents/{doc_id}", headers=h)).status_code == 404
    assert (
        await c.post(
            f"/api/v1/modules/{module_id}/access-codes", json={"duration_hours": 2}, headers=h
        )
    ).status_code == 404
    assert (await c.get(f"/api/v1/modules/{module_id}/access-codes")).status_code == 404
    assert (await c.get(f"/modules/{module_id}/materials")).status_code == 404
    assert (await c.get(f"/materials?module_id={module_id}")).status_code == 404


async def test_hidden_block_and_year_rename_are_404(
    app: FastAPI, make_actor: ActorFactory, hidden: dict[str, Any]
) -> None:
    from app.models import Block, Year

    async with app.state.database.read_session() as db:
        year2 = (await db.execute(select(Year).where(Year.number == 2))).scalar_one()
        block2 = (
            (await db.execute(select(Block).where(Block.year_id == year2.id))).scalars().first()
        )
        assert block2 is not None
        year2_id, block2_id = year2.id, block2.id
    admin = await make_actor(Role.ADMIN)
    r = await admin.client.patch(
        f"/api/v1/years/{year2_id}", json={"title": "Hidden"}, headers=admin.headers
    )
    assert r.status_code == 404
    r = await admin.client.patch(
        f"/api/v1/blocks/{block2_id}", json={"title": "Hidden"}, headers=admin.headers
    )
    assert r.status_code == 404


async def test_search_and_passages_never_reach_hidden_years(
    app: FastAPI, make_actor: ActorFactory, hidden: dict[str, Any]
) -> None:
    student = await make_actor(Role.STUDENT)
    for scope in ("all", None):
        params: dict[str, Any] = {"q": LEDGER_Q, "widen": "true"}
        if scope:
            params["scope"] = scope
        body = (await student.client.get("/api/v1/search", params=params)).json()
        assert "Ledgers" not in [h["document_title"] for h in body["hits"]]
    # a module scope on a hidden module is 404 ("does not exist")
    r = await student.client.get(
        "/api/v1/search", params={"q": LEDGER_Q, "module_id": hidden["module_id"]}
    )
    assert r.status_code == 404
    page = await student.client.get(
        "/search", params={"q": LEDGER_Q, "module_id": hidden["module_id"]}
    )
    assert page.status_code in (404, 200) and "Ledgers" not in page.text
    # the passage of a hidden-year document is 404, a visible one is readable
    assert (
        await student.client.get(f"/api/v1/chunks/{await chunk_id_of(app, hidden['doc'].id)}")
    ).status_code == 404


async def test_chat_on_hidden_module_is_404_and_all_material_ignores_hidden_years(
    make_actor: ActorFactory, hidden: dict[str, Any], llms: Llms
) -> None:
    student = await make_actor(Role.STUDENT)
    r = await student.client.post(
        "/api/v1/chat",
        json={"message": LEDGER_Q, "module_id": hidden["module_id"]},
        headers=student.headers,
    )
    assert r.status_code == 404
    r = await student.client.post(
        "/api/v1/chat", json={"message": LEDGER_Q}, headers=student.headers
    )
    events = sse_of(r)
    cited = [
        c["document_title"]
        for name, data in events
        if name == "citations"
        for c in data["citations"]
    ]
    assert "Ledgers" not in cited
    for call in llms.main.calls:  # the hidden text never reached the model
        assert "Double entry" not in " ".join(str(m.content) for m in call)


async def test_guest_of_a_visible_module_still_works_and_hidden_module_codes_are_refused(
    app: FastAPI, hidden: dict[str, Any], corpus: dict[str, Any], client: AsyncClient
) -> None:
    teacher = await insert_user(app, email="teacher@example.edu", role=Role.FACULTY)

    async def redeem(module_id: str, visible: tuple[int, ...]) -> AsyncClient:
        async with app.state.database.session() as db:
            _, plain = await access_codes.create_code(
                db, teacher, module_id, duration_hours=2, visible_years=visible
            )
        http = AsyncClient(
            transport=client._transport, base_url="http://test", headers={"Origin": "http://test"}
        )
        token = (await http.get("/api/v1/auth/csrf")).json()["csrf_token"]
        r = await http.post(
            "/api/v1/auth/guest",
            json={"code": plain, "name": "Gus"},
            headers={"X-CSRF-Token": token},
        )
        assert r.status_code == 200, r.text
        return http

    guest = await redeem(corpus["mods"]["1.1.1"], (1,))
    assert guest is not None
    hits = (await guest.get("/api/v1/search", params={"q": HEAP_Q})).json()["hits"]
    assert [h["document_title"] for h in hits] == ["Heaps"]
    await guest.aclose()
    # a code that predates the setting (created for a hidden module) is refused like an unknown
    # code: the same generic 401, no oracle
    async with app.state.database.session() as db:
        _, plain = await access_codes.create_code(
            db, teacher, hidden["module_id"], duration_hours=2, visible_years=()
        )
    http = AsyncClient(
        transport=client._transport, base_url="http://test", headers={"Origin": "http://test"}
    )
    token = (await http.get("/api/v1/auth/csrf")).json()["csrf_token"]
    refused = await http.post(
        "/api/v1/auth/guest",
        json={"code": plain, "name": "Gus"},
        headers={"X-CSRF-Token": token},
    )
    unknown = await http.post(
        "/api/v1/auth/guest",
        json={"code": "ZZZZZZZZZZZ", "name": "Gus"},
        headers={"X-CSRF-Token": token},
    )
    assert refused.status_code == unknown.status_code == 401
    assert refused.json() == unknown.json()
    await http.aclose()


async def test_existing_guest_session_ends_when_its_module_becomes_hidden(
    app: FastAPI, settings: Settings, hidden: dict[str, Any]
) -> None:
    teacher = await insert_user(app, email="teacher2@example.edu", role=Role.FACULTY)
    open_settings = settings.model_copy(update={"visible_years": []})
    async with app.state.database.session() as db:
        _, plain = await access_codes.create_code(
            db, teacher, hidden["module_id"], duration_hours=2, visible_years=()
        )
        result = await access_codes.redeem(
            db,
            open_settings,
            LoginThrottle(10),
            code=plain,
            name="Gus",
            ip="127.0.0.1",
            user_agent=None,
        )
    async with app.state.database.read_session() as db:
        assert await auth.resolve_session(db, result.token, ()) is not None
        with pytest.raises(auth.GuestAccessEndedError):
            await auth.resolve_session(db, result.token, (1,))


# -- DOCUMENT_DOWNLOADS_ENABLED=false -----------------------------------------------------


async def test_downloads_are_off_for_everyone(
    app: FastAPI, make_actor: ActorFactory, corpus: dict[str, Any]
) -> None:
    doc_id = corpus["docs"]["heaps"].id
    for role in (Role.STUDENT, Role.FACULTY, Role.ADMIN):
        actor = await make_actor(role)
        assert (await actor.client.get(f"/api/v1/documents/{doc_id}/download")).status_code == 404
    faculty = await make_actor(Role.FACULTY)
    module_id = corpus["mods"]["1.1.1"]
    html = (await faculty.client.get(f"/modules/{module_id}/materials")).text
    assert "Heaps" in html and "/download" not in html
    fragment = (await faculty.client.get(f"/modules/{module_id}/materials/documents")).text
    assert "/download" not in fragment and "Re-index" in fragment
    chunk = await chunk_id_of(app, doc_id)
    body = (await faculty.client.get(f"/api/v1/chunks/{chunk}")).json()
    assert body["document_url"] == ""
    # search results carry no document links either
    page = (await faculty.client.get("/search", params={"q": HEAP_Q})).text
    assert "/download" not in page and "Heaps" in page


# -- static checks for the new JavaScript and CSS ------------------------------------------

STATIC = Path(__file__).resolve().parents[3] / "app" / "web" / "static"
FORBIDDEN_JS = (
    "innerHTML",
    "insertAdjacentHTML",
    "outerHTML",
    "document.write",
    "eval(",
    "new Function",
)


@pytest.mark.parametrize("name", ["markdown.js", "flowchart.js", "chat.js", "passage_panel.js"])
def test_js_never_parses_markup_or_sets_inline_styles(name: str) -> None:
    source = (STATIC / "js" / name).read_text(encoding="utf-8")
    for needle in FORBIDDEN_JS:
        assert needle not in source, f"{name} uses {needle}"
    assert ".style." not in source and 'setAttribute("style"' not in source, name
    assert "cssText" not in source, name


async def test_chat_page_loads_the_renderer_scripts_before_chat_js(
    make_actor: ActorFactory,
) -> None:
    student = await make_actor(Role.STUDENT)
    html = (await student.client.get("/chat")).text
    order = [html.index(f"js/{n}.js") for n in ("flowchart", "markdown", "chat")]
    assert order == sorted(order)
    assert 'data-citation-style="summary"' in html and 'data-app-name="PathAssistant.BUCM"' in html
    for name in ("markdown.js", "flowchart.js"):
        assert (await student.client.get(f"/static/js/{name}")).status_code == 200
    assert " style=" not in html


def test_css_has_the_renderer_rules_with_tokens_only() -> None:
    css = (STATIC / "css" / "app.css").read_text(encoding="utf-8")
    for selector in (".message-md", ".flowchart", ".flow-node", ".source-entry"):
        assert selector in css
    start = css.index("/* answers rendered as safe Markdown")
    end = css.index(".message-user {\n  align-self")
    block = css[start:end]
    assert "#" not in block.replace("/*", "")  # no hex colours outside the token blocks


async def test_documents_exist_in_the_hidden_year_but_are_kept(
    app: FastAPI, hidden: dict[str, Any]
) -> None:
    async with app.state.database.read_session() as db:
        assert await db.get(Document, hidden["doc"].id) is not None
