"""Read-only filesystem inspection and search tools (read_permission, list_dir, find_files, grep_files, read_file)."""

import fnmatch
import os
import re
from pathlib import Path

from langchain_core.tools import tool

from app.agent.permissions import policy as perms

from .fs_common import (
    MAX_LIST_ENTRIES,
    MAX_READ_BYTES,
    SKIP_DIRS,
    LocalToolContext,
    decode_bytes,
    dir_entry,
    fail,
    looks_binary,
)


def build_read_tools(ctx: LocalToolContext) -> list:
    @tool
    def read_permission() -> dict:
        """读取当前权限档位、可用根目录与高危命令阻断清单。仅在不确定当前目录范围或权限变更时按需调用，普通文件操作无需前置调用。"""
        return {
            'ok': True,
            'mode': ctx.key,
            'label': perms.MODES[ctx.key]['label'],
            'can_write': perms.MODES[ctx.key]['write'],
            'can_run': perms.MODES[ctx.key]['run'] and ctx.key != 'workspace',
            'hint': perms.MODES[ctx.key]['hint'],
            'roots': [str(item) for item in ctx.allowed],
            'project': ctx.project or '',
            'blocked_commands': perms.dangerous_summary(),
            'note': '高危命令（格式化、分区、关机、删系统目录、编码载荷等）在所有档位都被系统强制阻断，'
            '不要尝试改写命令绕过。',
        }

    @tool
    def list_dir(path: str = '', depth: int = 1) -> dict:
        """列出目录内容（名称、类型、大小、修改时间）。path 可留空表示当前项目目录；depth 1-2。"""
        try:
            target = ctx.resolve(path or str(ctx.base))
        except PermissionError as exc:
            return fail(str(exc))
        if not target.is_dir():
            return fail('不是目录：' + str(target))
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
                entry = dir_entry(child)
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

    @tool
    def find_files(pattern: str = '*', path: str = '', max_results: int = 100) -> dict:
        """按通配符递归查找项目/目录中的文件（支持如 *.md、*分镜*、第1集/*.txt）。默认跳过 .git / node_modules / .workspace / .cache。"""
        try:
            root = ctx.resolve(path or str(ctx.base))
        except PermissionError as exc:
            return fail(str(exc))
        if not root.is_dir():
            return fail('不是目录：' + str(root))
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
                    entry = dir_entry(fpath)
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
            return fail('query 不能为空')
        try:
            root = ctx.resolve(path or str(ctx.base))
        except PermissionError as exc:
            return fail(str(exc))
        if not root.exists():
            return fail('路径不存在：' + str(root))
        matcher = None
        if regex:
            try:
                matcher = re.compile(needle, re.I)
            except re.error as exc:
                return fail('正则表达式无效：' + str(exc))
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
            if looks_binary(data):
                return
            scanned += 1
            text = decode_bytes(data)
            for lineno, line in enumerate(text.splitlines(), 1):
                hit = bool(matcher.search(line)) if matcher else (needle_low in line.lower())
                if hit:
                    if len(matches) >= cap:
                        truncated = True
                        return
                    sid = ctx.record_source(fpath, excerpt=line.strip())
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
    def read_file(path: str, start: int = 0, limit: int = 6000, start_line: int = 0, end_line: int = 0) -> dict:
        """按绝对路径读取文本文件（文本、代码、json、csv、md 等），支持按字符偏移（start/limit）或按行号区间（start_line/end_line，从 1 开始、含首尾）分页。二进制文件只返回元数据。"""
        try:
            target = ctx.resolve(path)
        except PermissionError as exc:
            return fail(str(exc))
        if not target.exists():
            return fail('文件不存在：' + str(target))
        if target.is_dir():
            return fail('这是目录，请用 list_dir：' + str(target))
        size = target.stat().st_size
        try:
            with target.open('rb') as handle:
                data = handle.read(min(size, MAX_READ_BYTES))
        except OSError as exc:
            return fail('读取失败：' + str(exc))
        if looks_binary(data):
            return {
                'ok': False,
                'path': str(target),
                'name': target.name,
                'bytes': size,
                'error': '这是二进制文件，不能按文本读；图片用 describe_image，视频用 probe_video / extract_frames',
            }
        text = decode_bytes(data)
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
            sid = ctx.record_source(target, excerpt=chunk)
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
        sid = ctx.record_source(target, excerpt=chunk)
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

    return [read_permission, list_dir, find_files, grep_files, read_file]
