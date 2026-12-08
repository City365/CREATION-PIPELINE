"""Shared FastAPI dependencies (project scoping and authorization)."""

from fastapi import Header, HTTPException

from app.core import identity


async def project_id(
    x_project_id: str = Header(...),
    authorization: str | None = Header(default=None),
) -> str:
    if not x_project_id.strip() or len(x_project_id) > 100:
        raise HTTPException(400, '无效项目 ID')
    identity.current.set(await identity.authorize(x_project_id, authorization))
    return x_project_id
