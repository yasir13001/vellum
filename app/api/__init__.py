"""API router aggregation."""

from fastapi import APIRouter

from app.api.routes import admin, auth, merges, repositories

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(admin.router)
api_router.include_router(repositories.router)
api_router.include_router(merges.router)

__all__ = ["api_router"]
