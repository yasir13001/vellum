"""API router aggregation."""

from fastapi import APIRouter

from app.api.routes import admin, auth

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(admin.router)

__all__ = ["api_router"]
