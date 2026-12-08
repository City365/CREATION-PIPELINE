"""Pydantic schemas for conversation sessions, compaction, and trajectory responses."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class Conversation(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    title: str = Field(max_length=200)
    pinned: bool = False
    updated: int
    messages: list[dict] = Field(default_factory=list, max_length=1000)


class SessionResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    id: str
    title: str = ''
    pinned: bool = False
    updated: int = 0
    messages: list[dict[str, Any]] = Field(default_factory=list)


class OkResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    ok: bool = True


class TrajectoryResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    session_id: str
    items: list[dict[str, Any]] = Field(default_factory=list)
    total: int = 0
    offset: int = 0
    previous_offset: int | None = None
    next_offset: int | None = None


class CompactResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    ok: bool = True
    messages: int = 0
    summary_chars: int = 0
    message: dict[str, Any] | None = None
    run_id: str | None = None


class SessionRunStatusResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    active: bool
    run_id: str | None = None
    started_at: int | float | None = None
    sequence: int | None = None
