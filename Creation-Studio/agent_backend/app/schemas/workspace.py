"""Pydantic schemas for workspace files, knowledge collections, plugins, and skills."""

from pydantic import BaseModel, Field


class KnowledgeInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default='', max_length=1000)


class PluginInput(BaseModel):
    kind: str
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default='', max_length=1000)
    enabled: bool = True
    config: dict = Field(default_factory=dict)


class SkillInstallInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default='', max_length=1000)
    content: str = Field(min_length=1)
    enabled: bool = True


class OpenWorkspaceFile(BaseModel):
    relative_path: str = Field(max_length=2000)


class RegisterFileInput(BaseModel):
    session_id: str
    path: str
    origin: str = 'input'


class CatalogRollbackRequest(BaseModel):
    version: int = Field(ge=1)
