"""VISIBLE_YEARS is a scope rule inside the retrieval SQL (hybrid.where_clause), for every scope
level: chunks of hidden years are never produced, whatever the caller asks for."""

import pytest

from app.retrieval.access import AccessContext
from app.retrieval.hybrid import (
    SearchFilters,
    SearchScope,
    get_passage,
    hybrid_search,
    search_tiered,
    where_clause,
)
from tests.ingest_support import Env
from tests.search_support import Corpus, build_corpus

QUERIES = {
    "Heaps": "binary heap root of the tree",
    "Graphs": "Dijkstra shortest path priority queue",
    "Plants": "chloroplasts sunlight glucose",
    "Ledgers": "double entry bookkeeping debit credit",
}


@pytest.fixture
async def corpus(ingest_env: Env) -> Corpus:
    return await build_corpus(ingest_env)


async def titles(
    corpus: Corpus, query: str, scope: SearchScope, years: tuple[int, ...]
) -> list[str]:
    vector = await corpus.env.embedder.embed_query(query)
    async with corpus.env.database.read_session() as db:
        hits = await hybrid_search(
            db,
            access=corpus.access,
            scope=scope,
            query=query,
            query_vector=vector,
            filters=SearchFilters(visible_years=years),
            top_k=8,
        )
    return [h.document_title for h in hits]


def test_where_clause_adds_the_year_restriction_only_when_set() -> None:
    access = AccessContext(user_id="u", is_active=True)
    plain, _ = where_clause(SearchScope("all"), access, SearchFilters())
    limited, _ = where_clause(SearchScope("all"), access, SearchFilters(visible_years=(3,)))
    assert "years" not in plain
    assert "c.year_id IN (SELECT y.id FROM years y WHERE y.number IN (3))" in limited


async def test_all_scope_ignores_hidden_years(corpus: Corpus) -> None:
    assert "Ledgers" in await titles(corpus, QUERIES["Ledgers"], SearchScope("all"), ())
    assert "Ledgers" not in await titles(corpus, QUERIES["Ledgers"], SearchScope("all"), (1,))
    assert "Heaps" in await titles(corpus, QUERIES["Heaps"], SearchScope("all"), (1,))
    # year 2 only: year-1 material is hidden instead
    assert "Heaps" not in await titles(corpus, QUERIES["Heaps"], SearchScope("all"), (2,))


async def test_module_and_block_scope_return_nothing_in_a_hidden_year(corpus: Corpus) -> None:
    module_scope = SearchScope("module", corpus.same_module)
    block_scope = SearchScope("block", corpus.block_id)
    assert "Heaps" in await titles(corpus, QUERIES["Heaps"], module_scope, ())
    assert await titles(corpus, QUERIES["Heaps"], module_scope, (2,)) == []
    assert await titles(corpus, QUERIES["Graphs"], block_scope, (2,)) == []
    assert "Graphs" in await titles(corpus, QUERIES["Graphs"], block_scope, (1,))


async def test_tiered_widening_stays_inside_the_visible_years(corpus: Corpus) -> None:
    vector = await corpus.env.embedder.embed_query(QUERIES["Ledgers"])
    async with corpus.env.database.read_session() as db:
        tiers = await search_tiered(
            db,
            access=corpus.access,
            start=SearchScope("module", corpus.same_module),
            query=QUERIES["Ledgers"],
            query_vector=vector,
            filters=SearchFilters(visible_years=(1,)),
            top_k=8,
            min_hits=100,  # never sufficient: every tier is searched
        )
    assert [t.scope.level for t in tiers] == ["module", "block", "all"]
    assert all("Ledgers" not in [c.document_title for c in t.chunks] for t in tiers)


async def test_passage_of_a_hidden_year_is_not_readable(corpus: Corpus) -> None:
    from sqlalchemy import text

    async with corpus.env.database.read_session() as db:
        chunk_id = str(
            (
                await db.execute(
                    text("SELECT id FROM chunks WHERE document_id = :d"),
                    {"d": corpus.docs["Ledgers"]},
                )
            )
            .scalars()
            .first()
        )
        assert await get_passage(db, access=corpus.access, chunk_id=chunk_id) is not None
        assert (
            await get_passage(db, access=corpus.access, chunk_id=chunk_id, visible_years=(1,))
            is None
        )
