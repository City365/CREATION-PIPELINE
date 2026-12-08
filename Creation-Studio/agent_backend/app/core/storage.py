"""Core low-level storage primitives shared across persistence and services without upward imports."""

import contextvars
import os
import uuid
from collections.abc import Callable
from pathlib import Path

from fastapi import HTTPException

BOUND_ROOTS: contextvars.ContextVar[dict[str, Path]] = contextvars.ContextVar('project_file_roots', default={})
_root_resolver: Callable[[str], Path] | None = None


def register_project_root_resolver(resolver: Callable[[str], Path]) -> None:
    """Register the active project-root resolution strategy (Dependency Inversion)."""
    global _root_resolver
    _root_resolver = resolver


def project_root(project: str) -> Path:
    """Resolve the controller-validated root directory for a project."""
    bound = BOUND_ROOTS.get().get(project)
    if bound is not None:
        if not bound.is_dir():
            raise HTTPException(409, '本次运行绑定的项目目录不可用')
        return bound
    if _root_resolver is not None:
        return _root_resolver(project)
    raise HTTPException(409, '项目工作目录解析器尚未初始化')


def atomic_write(path: Path | str, data: bytes) -> None:
    """Atomically write bytes to disk via a sibling temp file and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name('.' + target.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temp.write_bytes(data)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
