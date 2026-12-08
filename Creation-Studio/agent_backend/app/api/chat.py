"""Chat streaming endpoint router."""

from fastapi import APIRouter, Depends, Header

from app.core.deps import project_id
from app.core.logging import bind_log_context
from app.schemas.chat import ChatRequest
from app.services.chat.orchestrator import _resolve_hook, execute_chat, normalize_skill_request

router = APIRouter(prefix='/agent', tags=['chat'])


@router.post('/chat')
async def chat(
    req: ChatRequest,
    project: str = Depends(project_id),
    authorization: str | None = Header(default=None),
):
    with bind_log_context(project_id=project, session_id=req.session_id):
        req, picks = normalize_skill_request(req, project)
        executor = _resolve_hook('execute_chat', execute_chat)
        return await executor(req, project, authorization, picks)
