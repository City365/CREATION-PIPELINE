"""FastAPI application entrypoint for Creation-Studio Agent service.

Run from agent_backend: `uvicorn app.main:app --host 127.0.0.1 --port 17820`
"""

from fastapi import FastAPI
from langchain.agents import create_agent

from app.agent.llm.factory import create_chat_model, resolve_model, supports_tools
from app.agent.runtime import runtime
from app.api.chat import chat
from app.api.router import api_router
from app.core.deps import project_id
from app.core.state import BG_TASKS, LIVE_RUNS, RUN_ENDED, RUN_EVENTS, locks, prune_runs
from app.persistence import conversations as store
from app.schemas.chat import ChatRequest, CompactRequest, SupplementRequest
from app.schemas.permissions import PermissionRoots
from app.schemas.run import DecisionRequest, ResumeRequest
from app.schemas.session import Conversation
from app.services.chat.compaction import compact_session, compaction_card
from app.services.chat.orchestrator import (
    COMMANDS,
    RECURSION_LIMIT,
    ask_rounds,
    execute_chat,
    normalize_skill_request,
    skill_material,
    skill_materials,
    tool_detail,
    tool_result_detail,
)
from app.services.chat.orchestrator import (
    run_chat as _chat,
)
from app.services.sessions.service import canonical_session

app = FastAPI(title='Creation-Studio Agent', version='0.2.0', lifespan=runtime.lifespan)
app.include_router(api_router)

__all__ = [
    'BG_TASKS',
    'COMMANDS',
    'ChatRequest',
    'CompactRequest',
    'Conversation',
    'DecisionRequest',
    'LIVE_RUNS',
    'PermissionRoots',
    'RECURSION_LIMIT',
    'RUN_ENDED',
    'RUN_EVENTS',
    'ResumeRequest',
    'SupplementRequest',
    'app',
    '_chat',
    'ask_rounds',
    'canonical_session',
    'chat',
    'compact_session',
    'compaction_card',
    'create_agent',
    'create_chat_model',
    'execute_chat',
    'locks',
    'normalize_skill_request',
    'project_id',
    'prune_runs',
    'resolve_model',
    'skill_material',
    'skill_materials',
    'store',
    'supports_tools',
    'tool_detail',
    'tool_result_detail',
]
