"""API router aggregation.

The JSON API lives under ``/api`` so the server-rendered UI can own the root
paths — ``/repositories/{id}`` is a page for a human, ``/api/repositories/{id}``
is JSON for a script.
"""

from fastapi import APIRouter

from app.api.routes import admin, auth, merges, repositories

api_router = APIRouter(prefix="/api")
api_router.include_router(auth.router)
api_router.include_router(admin.router)
api_router.include_router(repositories.router)
api_router.include_router(merges.router)

__all__ = ["api_router"]
