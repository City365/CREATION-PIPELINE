"""Shared context, safety helpers, and constants for local filesystem and shell tools."""

import hashlib
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.agent.permissions import policy as perms
from app.persistence import workspace_catalog
from app.services.workspace import project_files

MAX_TEXT_CHARS = 300000
MAX_READ_BYTES = 2000000
MAX_LIST_ENTRIES = 200
MAX_OUTPUT = 30000
SKIP_DIRS = {'.git', 'node_modules', '.venv', 'venv', '__pycache__', '.workspace', '.cache', '.回收站', '_trash'}

# 发布交付文件与登记来源时的线程锁（支持只读工具并发执行）
PUBLISH_LOCK = threading.Lock()
SOURCES_LOCK = threading.Lock()


def fail(message: str, **extra: Any) -> dict:
    return {'ok': False, 'error': message, **extra}


def denied_write(mode: str) -> dict:
    return fail(
        '当前是「' + perms.MODES[mode]['label'] + '」模式，不能写文件或移动文件；'
        '需要这类操作请让用户在输入框把权限切到「工作区权限」或「完全权限」'
    )


def denied_delete(mode: str) -> dict | None:
    if mode == 'readonly':
        return fail('当前是「仅查看」模式，不能删除文件；删除需要「工作区权限」或「完全权限」')
    return None


def looks_binary(data: bytes) -> bool:
    if b'\0' in data[:4096]:
        return True
    try:
        data[:4096].decode('utf-8')
        return False
    except UnicodeDecodeError:
        return True


def decode_bytes(data: bytes) -> str:
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode('utf-8', 'replace')


def dir_entry(path: Path) -> dict:
    try:
        stat = path.stat()
        return {
            'name': path.name,
            'type': 'dir' if path.is_dir() else 'file',
            'size': stat.st_size,
            'modified': int(stat.st_mtime * 1000),
        }
    except OSError:
        return {'name': path.name, 'type': 'unknown', 'size': 0, 'modified': 0}


@dataclass
class LocalToolContext:
    project: str | None
    session_id: str | None
    key: str
    allowed: list[Path]
    base: Path
    frozen_root: Path | None
    publish: Any = None
    receipt: dict | None = None
    available_sources: dict | None = None

    def resolve(self, value: str) -> Path:
        return perms.resolve_path(value, self.allowed, self.key, base=self.base)

    def record_source(self, target: Path, kind: str = 'workspace_file', excerpt: str = '') -> str:
        if self.available_sources is None:
            return ''
        resolved = Path(target).resolve()
        rel = ''
        if self.frozen_root:
            try:
                rel = resolved.relative_to(self.frozen_root.resolve()).as_posix()
            except ValueError:
                rel = ''
        ident = rel or str(resolved)
        sid = 'file:' + (rel if rel and len(rel) <= 80 else hashlib.sha256(ident.encode('utf-8')).hexdigest()[:12])
        with SOURCES_LOCK:
            self.available_sources[sid] = {
                'id': sid,
                'kind': kind,
                'title': resolved.name,
                'path': str(resolved),
                'relative_path': rel,
                'content': str(excerpt or '')[:600],
            }
        return sid

    def persist_text(self, target: Path, body: str, append: bool = False) -> str:
        backup = ''
        if (
            self.project
            and self.frozen_root is not None
            and target.is_relative_to(self.frozen_root)
            and (self.frozen_root / '.workspace/catalog.sqlite').is_file()
        ):
            relative = target.relative_to(self.frozen_root).as_posix()
            if append and target.exists():
                previous = target.read_text(encoding='utf-8')
                body = previous + body
            workspace_catalog.write_document(self.project, self.frozen_root, relative, body, actor='agent')
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            if self.project and self.frozen_root is not None and target.is_relative_to(self.frozen_root):
                backup = project_files.before_write(self.project, target) or ''
            if target.exists() and not backup:
                backup = perms.park(
                    target,
                    root=(self.frozen_root / project_files.AGENT_FOLDER / '.回收站')
                    if self.project and self.frozen_root is not None
                    else None,
                )
            with target.open('a' if append else 'w', encoding='utf-8', newline='') as handle:
                handle.write(body)
        return backup

    def register_written(self, target: Path, result: dict) -> dict:
        from app.services.workspace.files import EXTENSIONS

        if self.project and self.session_id and target.suffix.lower() in EXTENSIONS:
            try:
                item = project_files.register_existing(self.project, self.session_id, target, origin='work')
                result['file_id'] = item['id']
                if self.publish:
                    self.publish({'type': 'workspace_file', 'file': {k: v for k, v in item.items() if k != 'text'}})
            except Exception as exc:
                result['registration_error'] = str(exc)
        return result

    def is_protected_system_path(self, target: Path) -> bool:
        if not self.project or not self.frozen_root:
            return False
        try:
            rel = target.resolve().relative_to(self.frozen_root.resolve()).as_posix().lower()
        except ValueError:
            return False
        return (
            rel == '.workspace'
            or rel.startswith('.workspace/')
            or rel == '.cache'
            or rel.startswith('.cache/')
            or rel == 'assets/.版本'
            or rel.startswith('assets/.版本/')
        )
