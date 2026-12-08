"""Pydantic schemas for chat, compaction, and in-flight supplements."""

from typing import Literal

from pydantic import BaseModel, Field

ROUNDS_MIN, ROUNDS_MAX = 10, 400


class ChatRequest(BaseModel):
    client_request_id: str | None = Field(default=None, min_length=1, max_length=100)
    parent_run_id: str | None = Field(default=None, max_length=100)
    session_id: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=10000)
    skill: str = Field(default='', max_length=100)
    skill_id: str = Field(default='', max_length=80)
    skills: list[str] = Field(default_factory=list, max_length=8)
    style_prompt: str = Field(default='', max_length=8000)
    project_name: str = Field(default='', max_length=100)
    model_id: str | None = Field(default=None, max_length=200)
    reasoning_effort: Literal['none', 'low', 'high', 'max'] | None = None
    file_ids: list[str] = Field(default_factory=list, max_length=10)
    permission: str = Field(default='', max_length=20)
    web_search: bool = False
    max_rounds: int | None = Field(default=None, ge=ROUNDS_MIN, le=ROUNDS_MAX)


class SupplementRequest(BaseModel):
    text: str = Field(min_length=1, max_length=10000)


class CompactRequest(BaseModel):
    client_request_id: str | None = Field(default=None, min_length=1, max_length=100)
    model_id: str | None = None
    reasoning_effort: Literal['none', 'low', 'high', 'max'] | None = None
