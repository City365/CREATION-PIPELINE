"""Pydantic response schemas for health, model catalog, app packs, MCP, and spill APIs."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    status: str
    model: str | None = None
    provider: str = ''
    workspace_search: bool = True
    web_search: bool = False
    web_fetch: bool = False
    planning: bool = True
    mcp_runtime: bool = False
    local_tools: bool = True
    permissions: list[str] = Field(default_factory=list)
    default_permission: str = ''
    harness_runtime: bool = True
    engine_version: str = ''


class ModelsResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    active: str = ''
    models: list[dict[str, Any]] = Field(default_factory=list)


class CommandsCatalogResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    items: list[dict[str, Any]] = Field(default_factory=list)


class AppPackResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    id: str
    name: str
    product: str
    available: list[str] = Field(default_factory=list)
    switch_note: str = ''
    prompt_chars: int = 0


class AppPackPromptResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    pack: dict[str, Any]
    chars: int
    retained_chars: int
    application_chars: int
    framework_chars: int
    segments: list[dict[str, Any]] = Field(default_factory=list)
    prompt: str
    compare: dict[str, Any] | None = None


class McpServersResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    items: list[dict[str, Any]] = Field(default_factory=list)
    count: int = 0
    available: int = 0


class SpillStatsResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    retention_days: int
    preview_chars: int


class CatalogResponse(BaseModel):
    model_config = ConfigDict(extra='allow')

    app_pack: dict[str, Any]
    layers: dict[str, Any]
    skills: list[dict[str, Any]] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    commands: list[dict[str, Any]] = Field(default_factory=list)
    mcp_servers: list[dict[str, Any]] = Field(default_factory=list)
    switch_notes: dict[str, str] = Field(default_factory=dict)
