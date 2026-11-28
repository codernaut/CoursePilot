from fastapi import APIRouter

from app.api import (
    access_codes,
    admin,
    auth,
    chat,
    documents,
    figures,
    health,
    search,
    structure,
    users,
)

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(structure.router)
api_router.include_router(documents.router)
api_router.include_router(figures.router)
api_router.include_router(search.router)
api_router.include_router(chat.router)
api_router.include_router(access_codes.router)
api_router.include_router(admin.router)
