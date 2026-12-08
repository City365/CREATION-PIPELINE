"""Mutating filesystem tools and artifact publishing (edit, write, mkdir, move, copy, delete, publish)."""

import shutil
from pathlib import Path

from fastapi import HTTPException
from langchain_core.tools import tool

from app.agent.permissions import policy as perms
from app.persistence import workspace_catalog
from app.services.workspace import project_files

from .fs_common import (
    MAX_READ_BYTES,
    MAX_TEXT_CHARS,
    PUBLISH_LOCK,
    SOURCES_LOCK,
    LocalToolContext,
    decode_bytes,
    denied_delete,
    denied_write,
    fail,
    looks_binary,
)


def build_write_tools(ctx: LocalToolContext) -> list:
    @tool
    def edit_file(path: str, target: str, replacement: str, replace_all: bool = False) -> dict:
        """精确局部编辑已有文本文件：把文件中与 target 完全一致的片段替换为 replacement，不必重写整份文件。默认要求 target 在文件中唯一匹配，避免改错位置；传 replace_all=True 时替换全部匹配项。修改前会自动备份旧文件。"""
        if not perms.MODES[ctx.key]['write']:
            return denied_write(ctx.key)
        try:
            file_target = ctx.resolve(path)
        except PermissionError as exc:
            return fail(str(exc))
        if not file_target.exists():
            return fail('文件不存在：' + str(file_target))
        if file_target.is_dir():
            return fail('目标是目录，不能编辑：' + str(file_target))
        if not isinstance(target, str) or not target:
            return fail('target 不能为空')
        size = file_target.stat().st_size
        if size > MAX_READ_BYTES:
            return fail('文件过大（超过 2 MB），请拆分后再编辑')
        try:
            data = file_target.read_bytes()
        except OSError as exc:
            return fail('读取失败：' + str(exc))
        if looks_binary(data):
            return fail('这是二进制文件，不能使用 edit_file')
        text = decode_bytes(data)
        matches = text.count(target)
        if matches == 0:
            return fail('未在文件中找到完全匹配的 target 片段，请先用 read_file 核对原文（含空格与换行）')
        if matches > 1 and not replace_all:
            return fail(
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
            return fail('替换后内容太长（上限 30 万字符），请拆分后分批编辑')
        try:
            backup = ctx.persist_text(file_target, new_body, append=False)
        except (OSError, HTTPException) as exc:
            return fail('写入失败：' + str(exc))
        result = {
            'ok': True,
            **perms.public(file_target),
            'bytes': file_target.stat().st_size,
            'replacements': matches if replace_all else 1,
            'backup': backup,
        }
        from app.agent.tools import validators

        prompt_warnings = validators.validate_prompt_file(file_target, new_body)
        if prompt_warnings:
            result['warnings'] = prompt_warnings
        sid = ctx.record_source(file_target, excerpt=new_body)
        if sid:
            result['source_id'] = sid
        return ctx.register_written(file_target, result)

    @tool
    def write_file(path: str, content: str, mode: str = 'overwrite') -> dict:
        """把文本写入指定路径（自动创建父目录）。mode 为 overwrite 覆盖或 append 追加；覆盖前旧文件会自动备份。"""
        if not perms.MODES[ctx.key]['write']:
            return denied_write(ctx.key)
        try:
            output_path = path
            if ctx.project and Path(path).name == path:
                output_path = str(
                    Path('脚本' if Path(path).suffix.lower() in project_files.SCRIPT_SUFFIXES else '文档') / path
                )
            target = ctx.resolve(output_path)
        except PermissionError as exc:
            return fail(str(exc))
        body = str(content or '')
        if not body:
            return fail('内容为空，没有写入')
        if len(body) > MAX_TEXT_CHARS:
            return fail('内容太长（上限 30 万字符），请拆分后分批写')
        if target.exists() and target.is_dir():
            return fail('目标是目录，请给出文件名：' + str(target))
        try:
            backup = ctx.persist_text(target, body, append=(str(mode).lower() == 'append'))
        except (OSError, HTTPException) as exc:
            return fail('写入失败：' + str(exc))
        result = {
            'ok': True,
            **perms.public(target),
            'bytes': target.stat().st_size,
            'appended': str(mode).lower() == 'append',
            'backup': backup,
        }
        from app.agent.tools import validators

        full_body = body
        if str(mode).lower() == 'append':
            try:
                full_body = decode_bytes(target.read_bytes())
            except OSError:
                full_body = body
        prompt_warnings = validators.validate_prompt_file(target, full_body)
        if prompt_warnings:
            result['warnings'] = prompt_warnings
        sid = ctx.record_source(target, excerpt=body)
        if sid:
            result['source_id'] = sid
        return ctx.register_written(target, result)

    @tool
    def make_dir(path: str) -> dict:
        """创建目录（含父级目录）。已存在时直接返回成功。"""
        if not perms.MODES[ctx.key]['write']:
            return denied_write(ctx.key)
        try:
            target = ctx.resolve(path)
        except PermissionError as exc:
            return fail(str(exc))
        try:
            existed = target.is_dir()
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return fail('创建目录失败：' + str(exc))
        return {'ok': True, **perms.public(target), 'existed': existed}

    @tool
    def move_file(src: str, dst: str) -> dict:
        """把文件或目录移动到目标位置。dst 是已存在的目录时移入该目录并保留原名；同名文件会先备份再覆盖。"""
        if not perms.MODES[ctx.key]['write']:
            return denied_write(ctx.key)
        try:
            source = ctx.resolve(src)
            target = ctx.resolve(dst)
        except PermissionError as exc:
            return fail(str(exc))
        if not source.exists():
            return fail('源路径不存在：' + str(source))
        if target.is_dir():
            target = target / source.name
        if str(source) == str(target):
            return fail('源和目标是同一个位置')
        try:
            if ctx.project:
                project_files.move_records(ctx.project, source, target)
            target.parent.mkdir(parents=True, exist_ok=True)
            backup = (
                perms.park(
                    target,
                    root=(ctx.frozen_root / project_files.AGENT_FOLDER / '.回收站')
                    if ctx.project and ctx.frozen_root is not None
                    else None,
                )
                if target.exists()
                else ''
            )
            shutil.move(str(source), str(target))
            if ctx.project:
                project_files.move_records(ctx.project, source, target, apply=True)
        except (OSError, HTTPException) as exc:
            return fail('移动失败：' + str(exc))
        return {'ok': True, 'from': str(source), **perms.public(target), 'backup': backup}

    @tool
    def copy_file(src: str, dst: str) -> dict:
        """复制文件或目录到目标位置，保留原名。dst 是已存在的目录时复制进去；同名文件先备份再覆盖。"""
        if not perms.MODES[ctx.key]['write']:
            return denied_write(ctx.key)
        try:
            source = ctx.resolve(src)
            target = ctx.resolve(dst)
        except PermissionError as exc:
            return fail(str(exc))
        if not source.exists():
            return fail('源路径不存在：' + str(source))
        if target.is_dir():
            target = target / source.name
        if str(source) == str(target):
            return fail('源和目标是同一个位置')
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            backup = (
                perms.park(
                    target,
                    root=(ctx.frozen_root / project_files.AGENT_FOLDER / '.回收站')
                    if ctx.project and ctx.frozen_root is not None
                    else None,
                )
                if target.is_file()
                else ''
            )
            if source.is_dir():
                shutil.copytree(str(source), str(target), dirs_exist_ok=True)
            else:
                shutil.copy2(str(source), str(target))
        except OSError as exc:
            return fail('复制失败：' + str(exc))
        return {
            'ok': True,
            'from': str(source),
            **perms.public(target),
            'bytes': target.stat().st_size if target.is_file() else 0,
            'backup': backup,
        }

    @tool
    def delete_file(path: str) -> dict:
        """删除文件或空目录。删除前自动备份到回收站；受项目正式索引（.workspace/catalog.sqlite）托管的正式文档与系统目录禁止直接删除。"""
        denied = denied_delete(ctx.key)
        if denied:
            return denied
        try:
            target = ctx.resolve(path)
        except PermissionError as exc:
            return fail(str(exc))
        if not target.exists():
            return fail('路径不存在：' + str(target))
        if ctx.is_protected_system_path(target):
            return fail('系统保留目录受保护，禁止删除：' + str(target))
        if (
            ctx.project
            and ctx.frozen_root
            and target.resolve().is_relative_to(ctx.frozen_root.resolve())
            and (ctx.frozen_root / '.workspace/catalog.sqlite').is_file()
        ):
            rel = target.resolve().relative_to(ctx.frozen_root.resolve()).as_posix()
            try:
                if target.is_file() and workspace_catalog.lookup(ctx.project, ctx.frozen_root, relative=rel):
                    return fail(
                        '该文件由项目正式文档索引（.workspace/catalog.sqlite）托管，禁止绕过索引直接删除以免引发 409 版本冲突：'
                        + rel
                    )
                if target.is_dir():
                    with workspace_catalog.connection(ctx.project, ctx.frozen_root) as db:
                        if (
                            db is not None
                            and db.execute(
                                'SELECT 1 FROM files WHERE relative_path LIKE ? LIMIT 1', (rel + '/%',)
                            ).fetchone()
                        ):
                            return fail('该目录包含受项目文档索引托管的正式文档，禁止直接删除：' + rel)
            except HTTPException as exc:
                return fail(str(exc.detail))
        try:
            if target.is_dir():
                if any(target.iterdir()):
                    return fail('目录不为空，先清理里面的文件再删：' + str(target))
                target.rmdir()
                return {'ok': True, 'path': str(target), 'kind': 'dir', 'backup': ''}
            backup = perms.park(
                target,
                root=(ctx.frozen_root / project_files.AGENT_FOLDER / '.回收站')
                if ctx.project and ctx.frozen_root is not None
                else None,
            )
            target.unlink()
        except OSError as exc:
            return fail('删除失败：' + str(exc))
        return {
            'ok': True,
            'path': str(target),
            'kind': 'file',
            'backup': backup,
            'note': '文件已删除，副本在 ' + (backup or '（备份失败，无法恢复）'),
        }

    return [edit_file, write_file, make_dir, move_file, copy_file, delete_file]


def build_publish_tool(ctx: LocalToolContext):
    if ctx.publish is None or ctx.receipt is None:
        return None

    @tool
    def publish_artifact(path: str, name: str = '', format: str = '') -> dict:
        """把已经用脚本或命令写好、已经落在磁盘上的文件挂到当前对话里，前端会显示可预览可下载的文件卡片。
        path 用绝对路径；name 省略时用文件名；format 省略时按后缀判断，支持 txt、md、html、csv、json、xlsx。
        只登记项目内原文件，不复制或重建内容。只要是本轮要交付给用户的文件，都要调用它。"""
        if not perms.MODES[ctx.key]['write']:
            return denied_write(ctx.key)
        try:
            target = ctx.resolve(path)
        except PermissionError as exc:
            return fail(str(exc))
        if not target.is_file():
            return fail('文件不存在：' + str(target))
        suffix = (format or target.suffix or '').lower().strip('.')
        from app.services.workspace.files import EXTENSIONS

        if '.' + suffix not in EXTENSIONS:
            return fail('只支持发布文档、脚本、图片、音频和视频；当前后缀为「' + suffix + '」')
        label = (name or target.name)[:120]
        with PUBLISH_LOCK:
            if len(ctx.receipt.get('artifacts', [])) >= 6:
                return fail('每轮最多发布 6 个文件')
            try:
                artifact = project_files.register_existing(
                    ctx.project, ctx.session_id, target, name=label, suffix='.' + suffix
                )
                artifact.pop('text', None)
            except (ValueError, HTTPException) as exc:
                return fail(str(exc) if isinstance(exc, ValueError) else str(exc.detail))
            artifacts = ctx.receipt.setdefault('artifacts', [])
            if not any(a['id'] == artifact['id'] for a in artifacts):
                artifacts.append(artifact)
            ctx.publish({'type': 'artifact', 'file': artifact})
        sid = ''
        if ctx.available_sources is not None:
            sid = 'artifact:' + artifact['id']
            with SOURCES_LOCK:
                ctx.available_sources[sid] = {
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

    return publish_artifact
