"""Pydantic schemas for run recovery, decision controls, execution state, and events."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ResumeRequest(BaseModel):
    client_request_id: str = Field(min_length=1, max_length=100)


class DecisionRequest(BaseModel):
    action: str = Field(default='extend', min_length=1, max_length=32)
    note: str | None = Field(default=None, max_length=200)


class SupplementResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    ok: bool | None = None


class SupplementSnapshotResponse(BaseModel):
    model_config = ConfigDict(extra='allow')


class ExecutionResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    id: str | None = None
    status: str | None = None


class ExecutionEventsResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    run_id: str
    after: int = 0
    total: int = 0
    items: list[dict[str, Any]] = Field(default_factory=list)


class ExecutionProjectionResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    run_id: str
    events: int = 0
    tracked: bool = False
    identical: bool | None = None
    diff: list[str] = Field(default_factory=list)
    projection: dict[str, Any] | None = None


class ActiveRunItem(BaseModel):
    model_config = ConfigDict(extra='allow')

    session_id: str
    run_id: str
    started_at: int | float
    sequence: int = 0


class ActiveRunsResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    items: list[ActiveRunItem] = Field(default_factory=list)


class RunStatusResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    id: str | None = None
    status: str | None = None


class RunEventsResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    items: list[dict[str, Any]] = Field(default_factory=list)
    next_after: int = 0
    finished: bool | None = None


class RecoveryStatusResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    checkpoint_available: bool
    created_at: int | float | None = None
    uncertain_writes: list[dict[str, Any]] = Field(default_factory=list)


class RunDecisionResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    ok: bool = True
    decision: dict[str, Any] | None = None
    status: str | None = None
    already: bool | None = None
    limits: dict[str, Any] | None = None
