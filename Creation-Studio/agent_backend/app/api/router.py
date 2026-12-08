"""Central FastAPI router aggregator mounting all agent HTTP endpoints."""

from fastapi import APIRouter

from app.api.chat import router as chat_router
from app.api.health import router as health_router
from app.api.oneclick import router as oneclick_router
from app.api.permissions import router as permissions_router
from app.api.runs import router as runs_router
from app.api.sessions import router as sessions_router
from app.api.workspace import router as workspace_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(permissions_router)
api_router.include_router(sessions_router)
api_router.include_router(runs_router)
api_router.include_router(chat_router)
api_router.include_router(workspace_router)
api_router.include_router(oneclick_router)
