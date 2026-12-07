"""Python access to the Studio-owned project catalog SQLite database (.workspace/catalog.sqlite)."""

import hashlib
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager

from fastapi import HTTPException


def address(root, relative, *, internal=False):
    parts = str(relative).replace(chr(92), '/').split('/')
    if any(
        not part
        or part in ('.', '..')
        or part.endswith(('.', ' '))
        or re.search(r'[<>:"|?*\x00-\x1f]', part)
        or re.match(r'^(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)', part, re.I)
        for part in parts
    ) or (not internal and parts[0].lower() in ('.workspace', '.cache')):
        raise HTTPException(400, '无效的项目文件地址')
    target = root
    for part in parts:
        target = target / part
        if target.is_symlink() or getattr(target, 'is_junction', lambda: False)():
            raise HTTPException(403, '项目文件地址不能经过链接')
    if not target.resolve().is_relative_to(root.resolve()):
        raise HTTPException(403, '文件不在项目工作区内')
    return target


@contextmanager
def connection(project, root, *, write=False):
    file = address(root, '.workspace/catalog.sqlite', internal=True)
    if not file.is_file():
        yield None
        return
    for suffix in ('-wal', '-shm', '-journal'):
        address(root, '.workspace/catalog.sqlite' + suffix, internal=True)
    with closing(
        sqlite3.connect(file.as_uri() + ('?mode=rw' if write else '?mode=ro'), uri=True, timeout=5)
    ) as db:
        db.row_factory = sqlite3.Row
        meta = db.execute('SELECT project_id,schema_version FROM meta').fetchone()
        if not meta or (meta['project_id'], meta['schema_version']) != (project, 1):
            raise HTTPException(409, '项目文件索引标识或版本不匹配')
        with db:
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db


def lookup(project, root, *, file_id=None, relative=None):
    with connection(project, root) as db:
        if db is None:
            return None
        row = (
            db.execute('SELECT * FROM files WHERE file_id=?', (file_id,)).fetchone()
            if file_id
            else db.execute('SELECT * FROM files WHERE relative_path=?', (relative,)).fetchone()
        )
        return dict(row) if row else None


def record(db, relative, data, actor, prior):
    digest = hashlib.sha256(data).hexdigest()
    if prior and digest == prior['digest']:
        return dict(prior)
    now = int(time.time() * 1000)
    fid = prior['file_id'] if prior else str(uuid.uuid4())
    if prior:
        db.execute(
            'UPDATE files SET digest=?,size=?,version=version+1 WHERE file_id=?',
            (digest, len(data), fid),
        )
    else:
        db.execute('INSERT INTO files VALUES (?,?,?,?,1,?)', (fid, relative, digest, len(data), now))
    db.execute(
        'INSERT INTO file_operations VALUES (?,?,?,?,?,?)',
        (str(uuid.uuid4()), 'revise' if prior else 'register', fid, relative, actor, now),
    )
    return dict(db.execute('SELECT * FROM files WHERE file_id=?', (fid,)).fetchone())


def register(project, root, relative, data):
    with connection(project, root, write=True) as db:
        if db is None:
            return None
        target = address(root, relative)
        if not target.is_file() or target.read_bytes() != data:
            raise HTTPException(409, '项目文件已变化，请重新读取')
        prior = db.execute('SELECT * FROM files WHERE relative_path=?', (relative,)).fetchone()
        if prior and prior['digest'] != hashlib.sha256(data).hexdigest():
            raise HTTPException(409, '项目文件正文与索引不一致')
        return record(db, relative, data, 'agent', prior)


def write_document(project, root, relative, text, *, actor='oneclick'):
    from app import project_files

    target = address(root, relative)
    data = text.encode('utf-8')
    previous = None
    changed = False
    try:
        with connection(project, root, write=True) as db:
            if db is None:
                raise HTTPException(409, '项目文件索引尚未初始化')
            prior = db.execute('SELECT * FROM files WHERE relative_path=?', (relative,)).fetchone()
            if target.exists():
                previous = target.read_bytes()
                if previous == data:
                    if prior and prior['digest'] != hashlib.sha256(data).hexdigest():
                        raise HTTPException(409, '项目文档已在外部修改，请先核对')
                    return record(db, relative, data, actor, prior)
                if not prior or hashlib.sha256(previous).hexdigest() != prior['digest']:
                    raise HTTPException(409, '项目文档已在外部修改，请先核对')
                archive = address(
                    root,
                    f".workspace/版本/{prior['file_id']}/{prior['version']}-{target.name}",
                    internal=True,
                )
                if archive.exists() and archive.read_bytes() != previous:
                    raise HTTPException(409, '正式文档历史版本内容冲突')
                if not archive.exists():
                    project_files.atomic(archive, previous)
                db.execute(
                    'CREATE TABLE IF NOT EXISTS file_versions ('
                    'file_id TEXT,version INTEGER,relative_path TEXT NOT NULL,digest TEXT NOT NULL,'
                    'PRIMARY KEY(file_id,version))'
                )
                db.execute(
                    'INSERT OR IGNORE INTO file_versions VALUES (?,?,?,?)',
                    (
                        prior['file_id'],
                        prior['version'],
                        archive.relative_to(root).as_posix(),
                        prior['digest'],
                    ),
                )
            elif prior:
                raise HTTPException(409, '索引中的正式文档已丢失')
            project_files.atomic(target, data)
            changed = True
            return record(db, relative, data, actor, prior)
    except Exception:
        if changed:
            if previous is None:
                target.unlink(missing_ok=True)
            else:
                project_files.atomic(target, previous)
        raise


def versions(project, root, file_id):
    with connection(project, root) as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_versions'"
            ).fetchone()
        ):
            return []
        return [
            dict(row)
            for row in db.execute(
                'SELECT version, relative_path AS relativePath, digest '
                'FROM file_versions WHERE file_id=? ORDER BY version DESC',
                (file_id,),
            )
        ]


def rollback(project, root, file_id, version, *, actor='user'):
    """把受 catalog 托管的正式文本文件安全回滚到指定历史版本（走 write_document，当前版会自动归档，可二次撤回）。"""
    target_version = int(version)
    current = lookup(project, root, file_id=file_id)
    if not current:
        raise HTTPException(404, '项目文档不存在')
    history = versions(project, root, file_id)
    hit = next((row for row in history if int(row.get('version') or 0) == target_version), None)
    if not hit:
        raise HTTPException(404, '指定的历史版本不存在')
    archive = address(root, hit['relativePath'], internal=True)
    if not archive.is_file():
        raise HTTPException(409, '历史版本归档文件已丢失')
    raw = archive.read_bytes()
    if hashlib.sha256(raw).hexdigest() != hit['digest']:
        raise HTTPException(409, '历史版本归档内容校验失败')
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise HTTPException(422, '仅支持文本类正式文档回滚') from exc
    updated = write_document(project, root, current['relative_path'], text, actor=actor)
    return {
        'ok': True,
        'file': updated,
        'rolled_back_to': target_version,
        'previous_version': int(current.get('version') or 0),
    }
