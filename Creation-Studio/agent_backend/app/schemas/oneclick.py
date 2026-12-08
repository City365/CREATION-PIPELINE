"""Pydantic schemas for the One-Click short-drama production workflow."""

import re

from fastapi import HTTPException
from pydantic import BaseModel, Field


class InputFile(BaseModel):
    name: str = Field(max_length=500)
    content: str = Field(max_length=2_000_000)


class TaskInfo(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    summary: str = Field(default='', max_length=5000)
    chapterCount: int = Field(default=1, ge=1, le=10000)
    cover: str = Field(default='', max_length=2000000)

    def checked(self) -> dict:
        if not self.title.strip():
            raise HTTPException(422, '请填写名称')
        if self.cover and not re.fullmatch(r'data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+', self.cover):
            raise HTTPException(422, '封面仅支持 PNG、JPEG、WebP 图片')
        return self.model_dump()


class Begin(BaseModel):
    title: str = Field(default='', max_length=80)
    summary: str = Field(default='', max_length=5000)
    chapterCount: int = Field(default=1, ge=1, le=10000)
    cover: str = Field(default='', max_length=2000000)
    mode: str = 'script'
    text: str = Field(default='', max_length=2_000_000)
    files: list[InputFile] = Field(default_factory=list, max_length=500)
    parameters: dict = Field(default_factory=dict)


class Edit(BaseModel):
    path: str = Field(max_length=500)
    content: str = Field(max_length=2_000_000)
    expectedVersion: str = Field(min_length=64, max_length=64)


class NewEpisode(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    source: str = Field(default='', max_length=2000000)


class WorkflowEdit(BaseModel):
    stage: str
    values: dict
    version: str = ''


class Convert(BaseModel):
    stage: str
    model: str = ''
    input: str = Field(max_length=200000)
    advice: str = Field(default='', max_length=20000)
    skill: str = Field(default='', max_length=30000)
    optimize: bool = False


class WorkflowConvert(Convert):
    prompt_group_ids: list[str] | None = Field(default=None, max_length=1000)
    prompt_draft: str = Field(default='', max_length=200000)
