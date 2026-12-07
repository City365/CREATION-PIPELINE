"""文件与命令工具：受三档权限约束的本地操作能力。

这些工具让智能体真的能「把文件移动到指定目录」「按指定路径读写」「跑一条命令」，
而权限档位（仅查看 / 工作区权限 / 完全权限）由 permissions.py 统一裁决：
- 仅查看：只能读，写和命令一律拒绝；
- 工作区权限：写和命令限制在允许的根目录内；
- 完全权限：放开全盘（系统目录除外），高危命令仍然强制阻断。
"""

import fnmatch
import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from fastapi import HTTPException
from langchain_core.tools import tool

from app import permissions as perms
from app import project_files, workspace_catalog

MAX_TEXT_CHARS = 300000
MAX_READ_BYTES = 2000000
MAX_LIST_ENTRIES = 200
MAX_OUTPUT = 30000
SKIP_DIRS = {'.git', 'node_modules', '.venv', 'venv', '__pycache__', '.workspace', '.cache', '.回收站', '_trash'}

# 发布交付文件与登记来源时的线程锁（支持只读工具并发执行）
_PUBLISH_LOCK = threading.Lock()
_SOURCES_LOCK = threading.Lock()


def _fail(message, **extra):
    return {'ok': False, 'error': message, **extra}


def _denied_write(mode):
    return _fail(
        '当前是「' + perms.MODES[mode]['label'] + '」模式，不能写文件或移动文件；'
        '需要这类操作请让用户在输入框把权限切到「工作区权限」或「完全权限」'
    )


def _denied_delete(mode):
    if mode == 'readonly':
        return _fail('当前是「仅查看」模式，不能删除文件；删除需要「工作区权限」或「完全权限」')
    return None


def _looks_binary(data):
    if b'\0' in data[:4096]:
        return True
    try:
        data[:4096].decode('utf-8')
        return False
    except UnicodeDecodeError:
        return True


def _decode(data):
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode('utf-8', 'replace')


def _entry(path):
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


def build_local_tools(
    project=None, session_id=None, mode=None, roots=None, publish=None, receipt=None, available_sources=None
):
    """按当前权限档位构建本地文件 / 命令工具。

    传入 publish / receipt 时额外提供 publish_artifact：把磁盘上已有的文件挂到对话里出卡片。
    传入 available_sources 时，read_file / grep_files / edit_file / write_file / publish_artifact
    会自动登记并返回 source_id，使本地文件操作结果可直接作为 record_step_result 的合法来源依据。
    """
    key = perms.normalize(mode)
    allowed = perms.allowed_roots(project, roots)
    base = allowed[0] if allowed else Path.cwd()
    frozen_root = project_files.project_root(project) if project else None
    if project:
        base = project_files.session_dir(project, session_id, frozen_root)
        # Project scope must not include the shared legacy backend directory.
        allowed = [frozen_root] + [p for p in allowed if p != perms.AGENT_WORKSPACE.resolve()]

    def _record_source(target, kind='workspace_file', excerpt=''):
        if available_sources is None:
            return ''
        resolved = Path(target).resolve()
        rel = ''
        if frozen_root:
            try:
                rel = resolved.relative_to(frozen_root.resolve()).as_posix()
            except ValueError:
                rel = ''
        ident = rel or str(resolved)
        sid = 'file:' + (rel if rel and len(rel) <= 80 else hashlib.sha256(ident.encode('utf-8')).hexdigest()[:12])
        with _SOURCES_LOCK:
            available_sources[sid] = {
                'id': sid,
                'kind': kind,
                'title': resolved.name,
                'path': str(resolved),
                'relative_path': rel,
                'content': str(excerpt or '')[:600],
            }
        return sid

    def resolve(value):
        return perms.resolve_path(value, allowed, key, base=base)

    @tool
    def read_permission() -> dict:
        """读取当前权限档位、可用根目录与高危命令阻断清单。仅在不确定当前目录范围或权限变更时按需调用，普通文件操作无需前置调用。"""
        return {
            'ok': True,
            'mode': key,
            'label': perms.MODES[key]['label'],
            'can_write': perms.MODES[key]['write'],
            'can_run': perms.MODES[key]['run'] and key != 'workspace',
            'hint': perms.MODES[key]['hint'],
            'roots': [str(item) for item in allowed],
            'project': project or '',
            'blocked_commands': perms.dangerous_summary(),
            'note': '高危命令（格式化、分区、关机、删系统目录、编码载荷等）在所有档位都被系统强制阻断，'
            '不要尝试改写命令绕过。',
        }

    @tool
    def list_dir(path: str = '', depth: int = 1) -> dict:
        """列出目录内容（名称、类型、大小、修改时间）。path 可留空表示当前项目目录；depth 1-2。"""
        try:
            target = resolve(path or str(base))
        except PermissionError as exc:
            return _fail(str(exc))
        if not target.is_dir():
            return _fail('不是目录：' + str(target))
        limit = 1 if int(depth or 1) <= 1 else 2
        items, truncated = [], False
        stack = [(target, 0)]
        while stack:
            current, level = stack.pop(0)
            try:
                children = sorted(current.iterdir(), key=lambda item: (item.is_file(), item.name.lower()))
            except OSError as exc:
                items.append({'name': current.name, 'type': 'error', 'size': 0, 'modified': 0, 'error': str(exc)})
                continue
            for child in children:
                if child.name.startswith('.'):
                    continue
                if len(items) >= MAX_LIST_ENTRIES:
                    truncated = True
                    break
                entry = _entry(child)
                entry['path'] = str(child)
                if level + 1 < limit and child.is_dir():
                    entry['child_count'] = len(list(child.iterdir())) if child.is_dir() else 0
                    stack.append((child, level + 1))
                items.append(entry)
            if truncated:
                break
        return {
            'ok': True,
            'path': str(target),
            'count': len(items),
            'items': items,
            'truncated': truncated or len(items) >= MAX_LIST_ENTRIES,
        }

    def _persist_text(target, body, append=False):
        backup = ''
        if project and target.is_relative_to(frozen_root) and (frozen_root / '.workspace/catalog.sqlite').is_file():
            relative = target.relative_to(frozen_root).as_posix()
            if append and target.exists():
                previous = target.read_text(encoding='utf-8')
                body = previous + body
            workspace_catalog.write_document(project, frozen_root, relative, body, actor='agent')
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            if project and target.is_relative_to(frozen_root):
                backup = project_files.before_write(project, target) or ''
            if target.exists() and not backup:
                backup = perms.park(
                    target, root=(frozen_root / project_files.AGENT_FOLDER / '.回收站') if project else None
                )
            with target.open('a' if append else 'w', encoding='utf-8', newline='') as handle:
                handle.write(body)
        return backup

    def _register_written(target, result):
        if (
            project
            and session_id
            and target.suffix.lower() in (__import__('app.workspace', fromlist=['EXTENSIONS']).EXTENSIONS)
        ):
            try:
                item = project_files.register_existing(project, session_id, target, origin='work')
                result['file_id'] = item['id']
                if publish:
                    publish({'type': 'workspace_file', 'file': {k: v for k, v in item.items() if k != 'text'}})
            except Exception as exc:
                result['registration_error'] = str(exc)
        return result

    @tool
    def read_file(path: str, start: int = 0, limit: int = 6000, start_line: int = 0, end_line: int = 0) -> dict:
        """按绝对路径读取文本文件（文本、代码、json、csv、md 等），支持按字符偏移（start/limit）或按行号区间（start_line/end_line，从 1 开始、含首尾）分页。二进制文件只返回元数据。"""
        try:
            target = resolve(path)
        except PermissionError as exc:
            return _fail(str(exc))
        if not target.exists():
            return _fail('文件不存在：' + str(target))
        if target.is_dir():
            return _fail('这是目录，请用 list_dir：' + str(target))
        size = target.stat().st_size
        try:
            with target.open('rb') as handle:
                data = handle.read(min(size, MAX_READ_BYTES))
        except OSError as exc:
            return _fail('读取失败：' + str(exc))
        if _looks_binary(data):
            return {
                'ok': False,
                'path': str(target),
                'name': target.name,
                'bytes': size,
                'error': '这是二进制文件，不能按文本读；图片用 describe_image，视频用 probe_video / extract_frames',
            }
        text = _decode(data)
        lines = text.splitlines(keepends=True)
        total_lines = len(lines)
        if int(start_line or 0) > 0 or int(end_line or 0) > 0:
            s_line = max(1, int(start_line or 1))
            e_line = int(end_line or 0)
            if e_line <= 0:
                e_line = min(total_lines, s_line + 199)
            else:
                e_line = min(total_lines, max(s_line, e_line))
            selected = lines[s_line - 1 : e_line] if total_lines and s_line <= total_lines else []
            size_limit = max(200, min(24000, int(limit or 12000)))
            chunk = ''.join(selected)
            line_clipped = False
            if len(chunk) > size_limit:
                chunk = chunk[:size_limit]
                line_clipped = True
            actual_end = s_line + len(selected) - 1 if selected else s_line - 1
            sid = _record_source(target, excerpt=chunk)
            payload = {
                'ok': True,
                'path': str(target),
                'name': target.name,
                'bytes': size,
                'characters': len(text),
                'total_lines': total_lines,
                'start_line': s_line,
                'end_line': actual_end,
                'content': chunk,
                'next_line': (actual_end + 1) if actual_end < total_lines else None,
                'truncated': size > MAX_READ_BYTES or line_clipped,
            }
            if sid:
                payload['source_id'] = sid
            return payload
        offset = max(0, int(start or 0))
        size_limit = max(200, min(12000, int(limit or 6000)))
        chunk = text[offset : offset + size_limit]
        sid = _record_source(target, excerpt=chunk)
        payload = {
            'ok': True,
            'path': str(target),
            'name': target.name,
            'bytes': size,
            'characters': len(text),
            'total_lines': total_lines,
            'content': chunk,
            'start': offset,
            'next_start': offset + len(chunk) if offset + len(chunk) < len(text) else None,
            'truncated': size > MAX_READ_BYTES,
        }
        if sid:
            payload['source_id'] = sid
        return payload

    @tool
    def edit_file(path: str, target: str, replacement: str, replace_all: bool = False) -> dict:
        """精确局部编辑已有文本文件：把文件中与 target 完全一致的片段替换为 replacement，不必重写整份文件。默认要求 target 在文件中唯一匹配，避免改错位置；传 replace_all=True 时替换全部匹配项。修改前会自动备份旧文件。"""
        if not perms.MODES[key]['write']:
            return _denied_write(key)
        try:
            file_target = resolve(path)
        except PermissionError as exc:
            return _fail(str(exc))
        if not file_target.exists():
            return _fail('文件不存在：' + str(file_target))
        if file_target.is_dir():
            return _fail('目标是目录，不能编辑：' + str(file_target))
        if not isinstance(target, str) or not target:
            return _fail('target 不能为空')
        size = file_target.stat().st_size
        if size > MAX_READ_BYTES:
            return _fail('文件过大（超过 2 MB），请拆分后再编辑')
        try:
            data = file_target.read_bytes()
        except OSError as exc:
            return _fail('读取失败：' + str(exc))
        if _looks_binary(data):
            return _fail('这是二进制文件，不能使用 edit_file')
        text = _decode(data)
        matches = text.count(target)
        if matches == 0:
            return _fail('未在文件中找到完全匹配的 target 片段，请先用 read_file 核对原文（含空格与换行）')
        if matches > 1 and not replace_all:
            return _fail(
                '文件中出现 '
                + str(matches)
                + ' 处相同的 target 片段；请扩大 target 上下文使其唯一，或传 replace_all=True 全部替换'
            )
        new_body = (
            text.replace(target, str(replacement or ''))
            if replace_all
            else text.replace(target, str(replacement or ''), 1)
        )
        if len(new_body) > MAX_TEXT_CHARS:
            return _fail('替换后内容太长（上限 30 万字符），请拆分后分批编辑')
        try:
            backup = _persist_text(file_target, new_body, append=False)
        except (OSError, HTTPException) as exc:
            return _fail('写入失败：' + str(exc))
        result = {
            'ok': True,
            **perms.public(file_target),
            'bytes': file_target.stat().st_size,
            'replacements': matches if replace_all else 1,
            'backup': backup,
        }
        from app import validators

        prompt_warnings = validators.validate_prompt_file(file_target, new_body)
        if prompt_warnings:
            result['warnings'] = prompt_warnings
        sid = _record_source(file_target, excerpt=new_body)
        if sid:
            result['source_id'] = sid
        return _register_written(file_target, result)

    @tool
    def write_file(path: str, content: str, mode: str = 'overwrite') -> dict:
        """把文本写入指定路径（自动创建父目录）。mode 为 overwrite 覆盖或 append 追加；覆盖前旧文件会自动备份。"""
        if not perms.MODES[key]['write']:
            return _denied_write(key)
        try:
            output_path = path
            if project and Path(path).name == path:
                output_path = str(
                    Path('脚本' if Path(path).suffix.lower() in project_files.SCRIPT_SUFFIXES else '文档') / path
                )
            target = resolve(output_path)
        except PermissionError as exc:
            return _fail(str(exc))
        body = str(content or '')
        if not body:
            return _fail('内容为空，没有写入')
        if len(body) > MAX_TEXT_CHARS:
            return _fail('内容太长（上限 30 万字符），请拆分后分批写')
        if target.exists() and target.is_dir():
            return _fail('目标是目录，请给出文件名：' + str(target))
        try:
            backup = _persist_text(target, body, append=(str(mode).lower() == 'append'))
        except (OSError, HTTPException) as exc:
            return _fail('写入失败：' + str(exc))
        result = {
            'ok': True,
            **perms.public(target),
            'bytes': target.stat().st_size,
            'appended': str(mode).lower() == 'append',
            'backup': backup,
        }
        from app import validators

        full_body = body
        if str(mode).lower() == 'append':
            try:
                full_body = _decode(target.read_bytes())
            except OSError:
                full_body = body
        prompt_warnings = validators.validate_prompt_file(target, full_body)
        if prompt_warnings:
            result['warnings'] = prompt_warnings
        sid = _record_source(target, excerpt=body)
        if sid:
            result['source_id'] = sid
        return _register_written(target, result)

    @tool
    def make_dir(path: str) -> dict:
        """创建目录（含父级目录）。已存在时直接返回成功。"""
        if not perms.MODES[key]['write']:
            return _denied_write(key)
        try:
            target = resolve(path)
        except PermissionError as exc:
            return _fail(str(exc))
        try:
            existed = target.is_dir()
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _fail('创建目录失败：' + str(exc))
        return {'ok': True, **perms.public(target), 'existed': existed}

    @tool
    def move_file(src: str, dst: str) -> dict:
        """把文件或目录移动到目标位置。dst 是已存在的目录时移入该目录并保留原名；同名文件会先备份再覆盖。"""
        if not perms.MODES[key]['write']:
            return _denied_write(key)
        try:
            source = resolve(src)
            target = resolve(dst)
        except PermissionError as exc:
            return _fail(str(exc))
        if not source.exists():
            return _fail('源路径不存在：' + str(source))
        if target.is_dir():
            target = target / source.name
        if str(source) == str(target):
            return _fail('源和目标是同一个位置')
        try:
            if project:
                project_files.move_records(project, source, target)
            target.parent.mkdir(parents=True, exist_ok=True)
            backup = (
                perms.park(target, root=(frozen_root / project_files.AGENT_FOLDER / '.回收站') if project else None)
                if target.exists()
                else ''
            )
            shutil.move(str(source), str(target))
            if project:
                project_files.move_records(project, source, target, apply=True)
        except (OSError, HTTPException) as exc:
            return _fail('移动失败：' + str(exc))
        return {'ok': True, 'from': str(source), **perms.public(target), 'backup': backup}

    @tool
    def copy_file(src: str, dst: str) -> dict:
        """复制文件或目录到目标位置，保留原名。dst 是已存在的目录时复制进去；同名文件先备份再覆盖。"""
        if not perms.MODES[key]['write']:
            return _denied_write(key)
        try:
            source = resolve(src)
            target = resolve(dst)
        except PermissionError as exc:
            return _fail(str(exc))
        if not source.exists():
            return _fail('源路径不存在：' + str(source))
        if target.is_dir():
            target = target / source.name
        if str(source) == str(target):
            return _fail('源和目标是同一个位置')
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            backup = (
                perms.park(target, root=(frozen_root / project_files.AGENT_FOLDER / '.回收站') if project else None)
                if target.is_file()
                else ''
            )
            if source.is_dir():
                shutil.copytree(str(source), str(target), dirs_exist_ok=True)
            else:
                shutil.copy2(str(source), str(target))
        except OSError as exc:
            return _fail('复制失败：' + str(exc))
        return {
            'ok': True,
            'from': str(source),
            **perms.public(target),
            'bytes': target.stat().st_size if target.is_file() else 0,
            'backup': backup,
        }

    def _is_protected_system_path(target):
        if not project or not frozen_root:
            return False
        try:
            rel = target.resolve().relative_to(frozen_root.resolve()).as_posix().lower()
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

    @tool
    def find_files(pattern: str = '*', path: str = '', max_results: int = 100) -> dict:
        """按通配符递归查找项目/目录中的文件（支持如 *.md、*分镜*、第1集/*.txt）。默认跳过 .git / node_modules / .workspace / .cache。"""
        try:
            root = resolve(path or str(base))
        except PermissionError as exc:
            return _fail(str(exc))
        if not root.is_dir():
            return _fail('不是目录：' + str(root))
        pat = str(pattern or '*').strip() or '*'
        cap = max(1, min(200, int(max_results or 100)))
        items, truncated = [], False
        pat_low = pat.lower()
        for current, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith('.'))
            cur_path = Path(current)
            for fname in sorted(files):
                if fname.startswith('.'):
                    continue
                fpath = cur_path / fname
                try:
                    rel = fpath.relative_to(root).as_posix()
                except ValueError:
                    rel = fname
                if fnmatch.fnmatch(fname.lower(), pat_low) or fnmatch.fnmatch(rel.lower(), pat_low):
                    if len(items) >= cap:
                        truncated = True
                        break
                    entry = _entry(fpath)
                    entry['path'] = str(fpath)
                    entry['relative_path'] = rel
                    items.append(entry)
            if truncated:
                break
        return {
            'ok': True,
            'root': str(root),
            'pattern': pat,
            'count': len(items),
            'truncated': truncated,
            'items': items,
        }

    @tool
    def grep_files(query: str, path: str = '', glob: str = '', regex: bool = False, max_matches: int = 80) -> dict:
        """在目录或单个文本文件中检索关键词或正则表达式，返回文件路径、行号（从 1 开始）与命中行内容。自动跳过二进制文件及 .git / node_modules / .workspace。"""
        needle = str(query or '')
        if not needle:
            return _fail('query 不能为空')
        try:
            root = resolve(path or str(base))
        except PermissionError as exc:
            return _fail(str(exc))
        if not root.exists():
            return _fail('路径不存在：' + str(root))
        matcher = None
        if regex:
            try:
                matcher = re.compile(needle, re.I)
            except re.error as exc:
                return _fail('正则表达式无效：' + str(exc))
        needle_low = needle.lower()
        glob_pat = str(glob or '').strip().lower()
        cap = max(1, min(200, int(max_matches or 80)))
        matches, truncated, scanned = [], False, 0

        def scan_one(fpath, rel):
            nonlocal truncated, scanned
            try:
                size = fpath.stat().st_size
                if size == 0 or size > MAX_READ_BYTES:
                    return
                data = fpath.read_bytes()
            except OSError:
                return
            if _looks_binary(data):
                return
            scanned += 1
            text = _decode(data)
            for lineno, line in enumerate(text.splitlines(), 1):
                hit = bool(matcher.search(line)) if matcher else (needle_low in line.lower())
                if hit:
                    if len(matches) >= cap:
                        truncated = True
                        return
                    sid = _record_source(fpath, excerpt=line.strip())
                    row = {'path': str(fpath), 'relative_path': rel, 'line': lineno, 'text': line.strip()[:300]}
                    if sid:
                        row['source_id'] = sid
                    matches.append(row)

        if root.is_file():
            scan_one(root, root.name)
        else:
            for current, dirs, files in os.walk(root):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith('.'))
                cur_path = Path(current)
                for fname in sorted(files):
                    if fname.startswith('.'):
                        continue
                    fpath = cur_path / fname
                    try:
                        rel = fpath.relative_to(root).as_posix()
                    except ValueError:
                        rel = fname
                    if glob_pat and not (
                        fnmatch.fnmatch(fname.lower(), glob_pat) or fnmatch.fnmatch(rel.lower(), glob_pat)
                    ):
                        continue
                    scan_one(fpath, rel)
                    if truncated:
                        break
                if truncated:
                    break
        return {
            'ok': True,
            'root': str(root),
            'query': needle,
            'scanned_files': scanned,
            'count': len(matches),
            'truncated': truncated,
            'matches': matches,
        }

    @tool
    def delete_file(path: str) -> dict:
        """删除文件或空目录。删除前自动备份到回收站；受项目正式索引（.workspace/catalog.sqlite）托管的正式文档与系统目录禁止直接删除。"""
        denied = _denied_delete(key)
        if denied:
            return denied
        try:
            target = resolve(path)
        except PermissionError as exc:
            return _fail(str(exc))
        if not target.exists():
            return _fail('路径不存在：' + str(target))
        if _is_protected_system_path(target):
            return _fail('系统保留目录受保护，禁止删除：' + str(target))
        if (
            project
            and frozen_root
            and target.resolve().is_relative_to(frozen_root.resolve())
            and (frozen_root / '.workspace/catalog.sqlite').is_file()
        ):
            rel = target.resolve().relative_to(frozen_root.resolve()).as_posix()
            try:
                if target.is_file() and workspace_catalog.lookup(project, frozen_root, relative=rel):
                    return _fail(
                        '该文件由项目正式文档索引（.workspace/catalog.sqlite）托管，禁止绕过索引直接删除以免引发 409 版本冲突：'
                        + rel
                    )
                if target.is_dir():
                    with workspace_catalog.connection(project, frozen_root) as db:
                        if (
                            db is not None
                            and db.execute(
                                'SELECT 1 FROM files WHERE relative_path LIKE ? LIMIT 1', (rel + '/%',)
                            ).fetchone()
                        ):
                            return _fail('该目录包含受项目文档索引托管的正式文档，禁止直接删除：' + rel)
            except HTTPException as exc:
                return _fail(str(exc.detail))
        try:
            if target.is_dir():
                if any(target.iterdir()):
                    return _fail('目录不为空，先清理里面的文件再删：' + str(target))
                target.rmdir()
                return {'ok': True, 'path': str(target), 'kind': 'dir', 'backup': ''}
            backup = perms.park(
                target, root=(frozen_root / project_files.AGENT_FOLDER / '.回收站') if project else None
            )
            target.unlink()
        except OSError as exc:
            return _fail('删除失败：' + str(exc))
        return {
            'ok': True,
            'path': str(target),
            'kind': 'file',
            'backup': backup,
            'note': '文件已删除，副本在 ' + (backup or '（备份失败，无法恢复）'),
        }

    @tool
    def run_command(command: str, cwd: str = '', timeout_seconds: int = 60) -> dict:
        """在 Git Bash 里执行一条命令，返回退出码和输出（超时自动结束整个进程树）。

        高危命令（格式化、分区、关机、删系统目录、编码载荷等）会被系统强制阻断；
        工作区权限下 cwd 和命令里的绝对路径都必须落在允许目录内。
        """
        try:
            text = perms.check_command(command, allowed, key, cwd)
        except PermissionError as exc:
            perms.audit(
                {
                    'tool': 'run_command',
                    'command': str(command or '')[:400],
                    'cwd': str(cwd or ''),
                    'mode': key,
                    'exit_code': None,
                    'blocked': True,
                    'reason': str(exc),
                }
            )
            return _fail(str(exc), blocked=True)
        if key == 'workspace':
            from app.harness import runtime as harness_runtime

            ctx = harness_runtime.current.get()
            if not perms.is_command_allowed(text):
                if ctx is not None and hasattr(ctx, 'request_command_approval'):
                    if not ctx.is_command_approved_once(text):
                        raise harness_runtime.PermissionPaused(text, cwd=cwd, prefix=perms.command_prefix(text))
                else:
                    return _fail('工作区权限只开放受路径校验的文件工具；执行任意脚本需明确切换完全权限', blocked=True)
        workdir = str(base)
        if cwd:
            try:
                workdir = str(resolve(cwd))
            except PermissionError as exc:
                return _fail(str(exc))
        if not Path(workdir).is_dir():
            return _fail('工作目录不存在：' + workdir)
        timeout = max(5, min(600, int(timeout_seconds or 60)))
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(('WMD_', 'AGENT_'))}
        # 把当前项目位置显式传给脚本：技能脚本据此找 assets/素材，不用再问用户路径。
        try:
            project_dir = str(perms.project_dir(project) or '') if project else ''
        except Exception:
            project_dir = ''
        if project_dir:
            env['WMD_PROJECT_DIR'] = project_dir
            env['WMD_ASSETS_DIR'] = str(Path(project_dir) / 'assets' / '素材')
        bash = os.getenv('WMD_GIT_BASH') or r'D:\notebook\software\git\Git\bin\bash.exe'
        if not Path(bash).is_file():
            return _fail('Git Bash 不可用：' + bash)
        argv = [bash, '--noprofile', '--norc', '-c', text]
        started = time.time()
        proc = subprocess.Popen(
            argv,
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            text=True,
            encoding='utf-8',
            errors='replace',
        )
        timed_out = False
        try:
            output, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)], capture_output=True, timeout=30)
            except Exception:
                pass
            try:
                output, _ = proc.communicate(timeout=15)
            except Exception:
                output = ''
        duration = int((time.time() - started) * 1000)
        text_out = str(output or '')
        clipped = len(text_out) > MAX_OUTPUT
        payload = {
            'ok': (not timed_out) and proc.returncode == 0,
            'command': text,
            'cwd': workdir,
            'exit_code': proc.returncode,
            'duration_ms': duration,
            'timed_out': timed_out,
            'output': text_out[:MAX_OUTPUT],
            'truncated': clipped,
        }
        if timed_out:
            payload['error'] = '命令超过 ' + str(timeout) + ' 秒，已结束进程树'
        perms.audit(
            {
                'tool': 'run_command',
                'session': session_id or '',
                'mode': key,
                'command': text[:400],
                'cwd': workdir,
                'exit_code': proc.returncode,
                'duration_ms': duration,
                'timed_out': timed_out,
                'blocked': False,
            }
        )
        return payload

    tools = [
        read_permission,
        list_dir,
        find_files,
        grep_files,
        read_file,
        edit_file,
        write_file,
        make_dir,
        move_file,
        copy_file,
        delete_file,
        run_command,
    ]

    if publish is not None and receipt is not None:

        @tool
        def publish_artifact(path: str, name: str = '', format: str = '') -> dict:
            """把已经用脚本或命令写好、已经落在磁盘上的文件挂到当前对话里，前端会显示可预览可下载的文件卡片。
            path 用绝对路径；name 省略时用文件名；format 省略时按后缀判断，支持 txt、md、html、csv、json、xlsx。
            只登记项目内原文件，不复制或重建内容。只要是本轮要交付给用户的文件，都要调用它。"""
            from fastapi import HTTPException

            if not perms.MODES[key]['write']:
                return _denied_write(key)
            try:
                target = resolve(path)
            except PermissionError as exc:
                return _fail(str(exc))
            if not target.is_file():
                return _fail('文件不存在：' + str(target))
            suffix = (format or target.suffix or '').lower().strip('.')
            from app.workspace import EXTENSIONS

            if '.' + suffix not in EXTENSIONS:
                return _fail('只支持发布文档、脚本、图片、音频和视频；当前后缀为「' + suffix + '」')
            label = (name or target.name)[:120]
            with _PUBLISH_LOCK:
                if len(receipt.get('artifacts', [])) >= 6:
                    return _fail('每轮最多发布 6 个文件')
                try:
                    artifact = project_files.register_existing(
                        project, session_id, target, name=label, suffix='.' + suffix
                    )
                    artifact.pop('text', None)
                except (ValueError, HTTPException) as exc:
                    return _fail(str(exc) if isinstance(exc, ValueError) else str(exc.detail))
                artifacts = receipt.setdefault('artifacts', [])
                if not any(a['id'] == artifact['id'] for a in artifacts):
                    artifacts.append(artifact)
                publish({'type': 'artifact', 'file': artifact})
            sid = ''
            if available_sources is not None:
                sid = 'artifact:' + artifact['id']
                with _SOURCES_LOCK:
                    available_sources[sid] = {
                        'id': sid,
                        'kind': 'artifact',
                        'title': artifact['name'],
                        'content': '已发布的本地文件交付物。',
                        'file_id': artifact['id'],
                    }
            payload = {
                'ok': True,
                'artifact': artifact,
                'source_path': str(target),
                'note': '文件已挂到当前对话，前端会自动显示可点击的预览卡片，不需要输出下载链接或重复正文',
            }
            if sid:
                payload['source_id'] = sid
            return payload

        tools.append(publish_artifact)

    note = (
        '\n【权限】当前档位：'
        + perms.MODES[key]['label']
        + '。'
        + perms.MODES[key]['hint']
        + (
            '可用根目录：' + '、'.join(str(item) for item in allowed[:6])
            if key != 'full'
            else '可写本机任意路径（系统目录除外）'
        )
        + '。高危命令在任何档位都被强制阻断。'
    )
    for item in tools:
        item.description = (item.description or '') + note
    return tools
