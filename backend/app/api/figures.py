"""Figure images: ``GET /figures/{id}`` (accounts and guests, same access rule as passages)."""

from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from app.api.deps import CurrentMember, DbDep, SettingsDep, StorageDep
from app.core.errors import not_found
from app.retrieval.access import AccessContext
from app.services import figures

router = APIRouter(tags=["figures"])

# The image is inert: a re-encoded PNG, nosniff, and a policy that forbids everything if it were
# ever rendered as a document.
FIGURE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; default-src 'none'",
    "Cache-Control": "private, no-cache",
    "Content-Disposition": "inline",
}


@router.get(
    "/figures/{figure_id}",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"image/png": {}}},
        404: {"description": "Not found, not allowed, or figures are switched off"},
    },
)
async def get_figure(
    figure_id: str,
    request: Request,
    db: DbDep,
    storage: StorageDep,
    settings: SettingsDep,
    ctx: CurrentMember,
) -> Response:
    figure = await figures.get_readable_figure(
        db, access=AccessContext.from_user(ctx.user), figure_id=figure_id, settings=settings
    )
    key, size = figure.storage_key, figure.size_bytes
    # no-cache: the browser must ask every time, so revocation and logout apply at once; the ETag
    # (the PNG's sha256) lets an unchanged image answer 304 after the access check above.
    etag = f'"{figure.sha256}"'
    if request.headers.get("if-none-match") == etag:
        await db.rollback()
        return Response(status_code=304, headers={**FIGURE_HEADERS, "ETag": etag})
    if not await storage.exists(key):
        raise not_found("Figure not found.")
    await db.rollback()  # do not hold a read snapshot while the image streams
    return StreamingResponse(
        storage.read(key),
        media_type="image/png",
        headers={**FIGURE_HEADERS, "ETag": etag, "Content-Length": str(size)},
    )
