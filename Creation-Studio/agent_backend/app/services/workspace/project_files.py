"""Project-owned physical files. Global DB only resolves stable legacy file IDs.

All paths in the portable project index are relative to a controller-validated root.
No fallback write into the application's private workspace is permitted.
"""

import hashlib
import json
import re
import shutil
import threading
import uuid
from contextlib import closing
from pathlib import Path

from fastapi import HTTPException

from app.core import storage as core_storage
from app.persistence import conversations as store
from app.persistence import engine as db_engine
from app.persistence import project_files as project_files_db
from app.persistence import workspace_catalog

LOCK = threading.RLock()
BOUND_ROOTS = core_storage.BOUND_ROOTS
AGENT_FOLDER = '智能体工作区'
SCRIPT_SUFFIXES = {'.py', '.js', '.cjs', '.mjs', '.ts', '.sh', '.css', '.sql', '.yaml', '.yml'}


def project_root(project):
    bound = BOUND_ROOTS.get().get(project)
    if bound is not None:
        if not bound.is_dir():
            raise HTTPException(409, '本次运行绑定的项目目录不可用')
        return bound
    from urllib.parse import quote

    from app.agent.tools.create_tools import _http

    if not project:
        raise HTTPException(422, '请先选择项目，再创建工作区文件')
    try:
        item = _http('GET', '/api/internal/projects/' + quote(project, safe=''), timeout=10)
        raw = (item or {}).get('dir')
        if not raw:
            raise ValueError('项目未注册工作目录')
        root = Path(raw).resolve(strict=True)
        if not root.is_dir():
            raise ValueError('项目目录不存在')
        return root
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(409, '项目工作目录不可用，请检查项目位置；未回退到后端目录') from exc


def inside(root, path):
    root, path = Path(root).resolve(), Path(path).resolve()
    if path != root and root not in path.parents:
        raise HTTPException(403, '文件不在当前项目工作区内')
    return path


def slug(value):
    text = re.sub(r'[\\/*?:"<>|\r\n\t]', '_', str(value or '')).strip(' .')[:60]
    if not text or re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', text, re.I):
        text = '文件'
    return text


def connect():
    return db_engine.connect()


def location(file_id):
    return project_files_db.get_location(file_id)


def resolve(item):
    loc = location(item['id'])
    if not loc:
        return None
    root = project_root(item['project'])
    indexed = workspace_catalog.lookup(item['project'], root, file_id=item['id'])
    if indexed:
        return workspace_catalog.address(root, indexed['relative_path'])
    if loc['project'] != item['project']:
        raise HTTPException(403, '文件不属于当前项目')
    return inside(root, root / loc['relative_path'])


def session_dir(project, session_id, root=None):
    root = Path(root) if root is not None else project_root(project)
    # Stable ID, not mutable title; renaming a conversation does not rename its files.
    sid = slug(session_id or '项目资料')
    folder = inside(root, root / AGENT_FOLDER / ('对话' if session_id else '项目资料') / sid)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def destination(project, session_id, name, suffix, origin, collection_id=None):
    root = project_root(project)
    folder = session_dir(project, session_id, root)
    category = '输入' if origin == 'input' else '脚本' if suffix in SCRIPT_SUFFIXES else '文档'
    if collection_id:
        folder = inside(root, root / AGENT_FOLDER / '知识库' / slug(collection_id))
    folder = inside(root, folder / category)
    folder.mkdir(parents=True, exist_ok=True)
    target = inside(root, folder / slug(name))
    if target.exists():
        target = inside(root, folder / (target.stem[:45] + '-' + uuid.uuid4().hex[:8] + suffix))
    return root, target, category


def enrich(item):
    loc = location(item['id'])
    return {**item, **(loc or {}), 'storage': 'project' if loc else 'legacy'}


def mirror(project, root=None):
    """Portable relative-path manifest; primary content never lives in this index."""
    root = root or project_root(project)
    folder = inside(root, root / AGENT_FOLDER / '.索引')
    folder.mkdir(parents=True, exist_ok=True)
    files, links, versions = project_files_db.load_mirror_rows(project)
    project_files_db.write_mirror_db(folder / 'workspace.sqlite', files, links, versions)
    for sid in {row[0] for row in links if row[0]}:
        folder = session_dir(project, sid, root)
        ids = {fid for s, fid, role in links if s == sid}
        payload = {
            'schema_version': 1,
            'projectId': project,
            'sessionId': sid,
            'files': [
                dict(zip(('fileId', 'relativePath', 'origin', 'category', 'version', 'name', 'digest'), row))
                for row in files
                if row[0] in ids
            ],
        }
        atomic(folder / '文件清单.json', json.dumps(payload, ensure_ascii=False, indent=2).encode())


def atomic(path, data):
    core_storage.atomic_write(path, data)


def attach(file_id, project, session_id, path, origin, category, root=None):
    root = root or project_root(project)
    relative = inside(root, path).relative_to(root).as_posix()
    project_files_db.upsert_location_and_link(file_id, project, session_id, relative, origin, category)
    if not (root / '.workspace/catalog.sqlite').is_file():
        mirror(project, root)


def shared(project, session_id, file_id):
    return project_files_db.is_shared(project, session_id, file_id)


def register_existing(project, session_id, path, name='', suffix='', origin='generated'):
    from app.services.workspace import files as workspace

    root = project_root(project)
    target = inside(root, path)
    if not target.is_file():
        raise HTTPException(404, '文件不存在，不能登记为交付文件')
    suffix = suffix or target.suffix.lower()
    if suffix not in workspace.EXTENSIONS:
        raise HTTPException(400, '不支持登记该文件类型')
    if session_id and not store.get_session(project, session_id):
        raise HTTPException(404, '所属对话不存在')
    size = target.stat().st_size
    if not size or size > 256 * 1024 * 1024:
        raise HTTPException(400, '登记文件不能为空且不能超过 256 MB')
    data = target.read_bytes()
    if suffix == '.json':
        try:
            json.loads(data.decode('utf-8-sig'))
        except (ValueError, UnicodeError) as exc:
            raise HTTPException(400, '文件不是合法 JSON') from exc
    if suffix in {'.txt', '.md', '.csv', '.json'} | SCRIPT_SUFFIXES and not data.strip():
        raise HTTPException(400, '文件是空的，没有可发布内容')
    digest = hashlib.sha256(data).hexdigest()
    relative = target.relative_to(root).as_posix()
    if (root / '.workspace/catalog.sqlite').is_file():
        target = workspace_catalog.address(root, Path(path).absolute().relative_to(root).as_posix())
    with LOCK:
        with connect() as db:
            row = db.execute(
                'SELECT file_id FROM workspace_locations WHERE project=? AND relative_path=?', (project, relative)
            ).fetchone()
        if row:
            item = workspace.file_record(project, row[0])
            if origin == 'work' and item.get('origin') == 'generated':
                origin = 'generated'
            if (
                item.get('digest') == digest
                and shared(project, session_id, item['id'])
                and item.get('origin') == origin
            ):
                return {**item, 'path': str(target)}
            workspace_catalog.register(project, root, relative, data)
            if item.get('digest') != digest:
                workspace.reindex(item, data)
            attach(
                item['id'], project, session_id, target, origin, '脚本' if suffix in SCRIPT_SUFFIXES else '文件', root
            )
        else:
            item = workspace.save_upload(
                project,
                name or target.name,
                data,
                session_id=session_id,
                source=str(target),
                existing_path=target,
                origin=origin,
                recognize=bool(session_id),
            )
        return {**workspace.file_record(project, item['id']), 'origin': origin, 'path': str(target), 'digest': digest}


def before_write(project, path):
    root = project_root(project)
    target = inside(root, path)
    if not target.exists():
        return
    relative = target.relative_to(root).as_posix()
    row = project_files_db.find_location_by_path(project, relative)
    if not row:
        return
    file_id, version = row
    archive = inside(root, root / AGENT_FOLDER / '版本' / file_id / (str(version) + '-' + target.name))
    archive.parent.mkdir(parents=True, exist_ok=True)
    # Never overwrite a retained historical version.
    if not archive.exists():
        shutil.copy2(target, archive)
    project_files_db.record_version_and_bump(
        file_id,
        version,
        archive.relative_to(root).as_posix(),
        hashlib.sha256(archive.read_bytes()).hexdigest(),
    )
    return str(archive)


def export_session(project, conversation):
    root = project_root(project)
    folder = session_dir(project, conversation['id'], root)
    # Only visible conversation data; never dump configuration or private tool headers.
    messages = [
        {
            'id': m.get('id'),
            'role': m.get('role'),
            'text': m.get('text', ''),
            'time': m.get('time'),
            'files': m.get('files', []),
            'artifacts': (m.get('execution') or {}).get('artifacts', []),
        }
        for m in conversation.get('messages', [])
    ]
    payload = {
        'schema_version': 1,
        'projectId': project,
        'id': conversation['id'],
        'title': conversation.get('title', ''),
        'messages': messages,
    }
    atomic(folder / '会话记录.json', json.dumps(payload, ensure_ascii=False, indent=2).encode())
    text = (
        '# '
        + str(conversation.get('title') or '对话')
        + '\n\n'
        + '\n\n'.join('## ' + ('用户' if m['role'] == 'user' else '助手') + '\n\n' + str(m['text']) for m in messages)
    )
    atomic(folder / '会话记录.md', text.encode())


def _page(project, session_id, kind='output', page=1):
    from app.services.workspace import files as workspace

    with workspace.db_open() as db:
        connect().close()
        condition = 'f.project=? AND (f.session_id=? OR EXISTS(SELECT 1 FROM workspace_links l WHERE l.project=f.project AND l.session_id=? AND l.file_id=f.id))'
        args = [project, session_id, session_id]
        role = "COALESCE((SELECT l.role FROM workspace_links l WHERE l.project=f.project AND l.session_id=? AND l.file_id=f.id),p.origin,'input')"
        args.append(session_id)
        if kind == 'input':
            condition += ' AND ' + role + "='input'"
        else:
            condition += ' AND (' + role + "!='input' OR p.file_id IS NULL AND f.source IS NOT NULL)"
        query = ' FROM workspace_files f LEFT JOIN workspace_locations p ON p.file_id=f.id WHERE ' + condition
        total = db.execute('SELECT COUNT(*)' + query, args).fetchone()[0]
        page = max(1, min(int(page), max(1, (total + 9) // 10)))
        ids = db.execute(
            'SELECT f.id' + query + ' ORDER BY f.created DESC,f.id LIMIT 10 OFFSET ?', args + [(page - 1) * 10]
        ).fetchall()
    items = []
    for (fid,) in ids:
        item = workspace.file_record(project, fid)
        item.pop('text', None)
        try:
            path = workspace.file_path(item)
            item.update(path=str(path), missing=not path.is_file())
        except HTTPException:
            item.update(missing=True, path='')
        items.append(item)
    return {'items': items, 'total': total, 'page': page, 'pageSize': 10}


def scan_session(project, session_id):
    """Recover outputs written by scripts in this session only; bounded work, no whole-project crawl."""
    from app.services.workspace import files as workspace

    folder = session_dir(project, session_id)
    recovered = []
    errors = []
    for index, path in enumerate(folder.rglob('*')):
        if index >= 500:
            break
        if (
            not path.is_file()
            or path.name in {'会话记录.md', '会话记录.json', '文件清单.json'}
            or path.suffix.lower() not in workspace.EXTENSIONS
        ):
            continue
        if any(part.startswith('.') or part in {'输入', '临时', '版本'} for part in path.relative_to(folder).parts):
            continue
        try:
            item = register_existing(project, session_id, path, origin='work')
            recovered.append(item['id'])
        except Exception as exc:
            errors.append({'name': path.name, 'error': str(exc)})
    return {'files': recovered, 'errors': errors}


def page(project, session_id, kind='output', page=1):
    root = project_root(project)
    token = BOUND_ROOTS.set({**BOUND_ROOTS.get(), project: root})
    try:
        return _page(project, session_id, kind, page)
    finally:
        BOUND_ROOTS.reset(token)


def move_records(project, source, target, apply=False):
    root = project_root(project)
    source = inside(root, source)
    target = inside(root, target)
    old = source.relative_to(root).as_posix()
    new = target.relative_to(root).as_posix()
    with closing(connect()) as db, db:
        allrows = db.execute(
            'SELECT file_id,relative_path FROM workspace_locations WHERE project=?', (project,)
        ).fetchall()
        moving = [
            (fid, path, new + path[len(old) :]) for fid, path in allrows if path == old or path.startswith(old + '/')
        ]
        moved_ids = {fid for fid, _, _ in moving}
        if any(fid not in moved_ids and path in {n for _, _, n in moving} for fid, path in allrows):
            raise HTTPException(409, '目标已有登记文件，请使用新文件名避免覆盖其他产物')
        if apply:
            for fid, path, nextpath in moving:
                db.execute('UPDATE workspace_locations SET relative_path=? WHERE file_id=?', (nextpath, fid))
                db.execute('UPDATE workspace_files SET name=? WHERE id=?', (Path(nextpath).name, fid))
    if apply:
        mirror(project, root)
    return len(moving)


def directory(project, relative_path='', offset=0, limit=50):
    """List a single directory, never recursively walk the project or follow escaping links."""
    from app.services.workspace import files as workspace

    root = project_root(project)
    if Path(relative_path).is_absolute():
        raise HTTPException(400, '目录必须是项目相对路径')
    folder = inside(root, root / relative_path)
    if not folder.is_dir():
        raise HTTPException(404, '目录不存在')
    if any(part.startswith('.') for part in folder.relative_to(root).parts):
        raise HTTPException(403, '内部索引目录不可浏览')
    rows = []
    with closing(connect()) as db:
        registered = {
            path: fid
            for fid, path in db.execute(
                'SELECT file_id,relative_path FROM workspace_locations WHERE project=?', (project,)
            )
        }
    with workspace_catalog.connection(project, root) as catalog:
        if catalog is not None:
            registered.update(
                {
                    row['relative_path']: row['file_id']
                    for row in catalog.execute('SELECT relative_path,file_id FROM files')
                }
            )
    for child in folder.iterdir():
        if child.name.startswith('.'):
            continue
        try:
            resolved = inside(root, child)
            is_dir = resolved.is_dir()
            if not is_dir and not resolved.is_file():
                continue
            relative = child.relative_to(root).as_posix()
            rows.append(
                {
                    'name': child.name,
                    'relative_path': relative,
                    'kind': 'directory' if is_dir else 'file',
                    'id': registered.get(relative),
                    'size': 0 if is_dir else child.stat().st_size,
                    'previewable': not is_dir and child.suffix.lower() in workspace.EXTENSIONS,
                }
            )
        except (OSError, HTTPException):
            continue
    rows.sort(key=lambda x: (x['kind'] != 'directory', x['name'].casefold()))
    offset = max(0, int(offset))
    limit = max(1, min(100, int(limit)))
    return {
        'rootName': root.name,
        'relative_path': relative_path,
        'items': rows[offset : offset + limit],
        'total': len(rows),
        'offset': offset,
        'nextOffset': offset + limit if offset + limit < len(rows) else None,
    }


def open_relative(project, relative_path):
    from app.services.workspace import files as workspace

    root = project_root(project)
    if Path(relative_path).is_absolute():
        raise HTTPException(400, '文件必须是项目相对路径')
    path = inside(root, root / relative_path)
    if any(part.startswith('.') for part in path.relative_to(root).parts):
        raise HTTPException(403, '内部索引文件不可预览')
    if not path.is_file():
        raise HTTPException(404, '文件不存在')
    with closing(connect()) as db:
        row = db.execute(
            'SELECT file_id FROM workspace_locations WHERE project=? AND relative_path=?',
            (project, path.relative_to(root).as_posix()),
        ).fetchone()
    if row:
        if workspace_catalog.lookup(project, root, relative=path.relative_to(root).as_posix()):
            item = register_existing(project, None, path, origin='work')
        else:
            item = workspace.file_record(project, row[0])
        item.pop('text', None)
        return {**item, 'path': str(path)}
    # Browsing does not claim that the current conversation produced the file.
    item = register_existing(project, None, path, origin='work')
    item.pop('text', None)
    return item


# Register project-root resolution and session export via Dependency Inversion so
# core/persistence never import services.workspace.project_files directly.
core_storage.register_project_root_resolver(lambda project: project_root(project))
store.register_on_save(export_session)
