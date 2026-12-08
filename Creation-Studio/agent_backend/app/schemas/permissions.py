"""Pydantic schemas for filesystem/command permission roots and responses."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class PermissionRoots(BaseModel):
    roots: list[str] = Field(default_factory=list, max_length=50)


class PermissionInfoResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    modes: list[dict[str, Any]] = Field(default_factory=list)
    default: str
    roots: list[str] = Field(default_factory=list)
    settings_roots: list[str] = Field(default_factory=list)
    project_dir: str | None = None
    blocked: list[dict[str, Any]] = Field(default_factory=list)


class PermissionUpdateResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    ok: bool = True
    roots: list[str] = Field(default_factory=list)
    effective: list[str] = Field(default_factory=list)
