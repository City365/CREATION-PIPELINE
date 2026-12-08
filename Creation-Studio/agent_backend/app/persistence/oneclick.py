"""SQLite persistence for One-Click short-drama production databases (project/production.sqlite)."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

from app.core import storage as core_storage
from app.persistence import workspace_catalog
from app.persistence.schema import PRODUCTION_DOCUMENT_FILES_SCHEMA, PRODUCTION_SCHEMA

DOCS = {'script': '剧本.md', 'board': '分镜.md', 'prompts': '视频提示词.md', 'json': '视频任务参数.json'}


class ProductionConnection(sqlite3.Connection):
    project_id: str
    project_root: Path
    catalog_enabled: bool


@contextmanager
def database(project: str):
    root = core_storage.project_root(project).resolve(strict=True)
    folder = root / 'project'
    if folder.is_symlink():
        raise HTTPException(403, '项目目录不可用')
    folder.mkdir(exist_ok=True)
    file = folder / 'production.sqlite'
    if file.is_symlink():
        raise HTTPException(403, '数据库路径不可用')
    for suffix in ('-wal', '-shm'):
        if Path(str(file) + suffix).is_symlink():
            raise HTTPException(403, '数据库附件路径不可用')
    db = sqlite3.connect(file, timeout=10, factory=ProductionConnection)
    db.project_id = project
    db.project_root = root
    db.catalog_enabled = workspace_catalog.address(root, '.workspace/catalog.sqlite', internal=True).is_file()
    db.row_factory = sqlite3.Row
    try:
        db.executescript(PRODUCTION_SCHEMA)
        if db.catalog_enabled:
            db.execute(PRODUCTION_DOCUMENT_FILES_SCHEMA)
        with db:
            yield db
    finally:
        db.close()


def task(db, cid: str) -> dict:
    row = db.execute('SELECT * FROM production_tasks WHERE id=? AND deleted_at IS NULL', (cid,)).fetchone()
    if not row:
        raise HTTPException(404, '任务不存在或已删除')
    return dict(row)


def episode(db, cid: str, eid: str) -> dict:
    task(db, cid)
    row = db.execute('SELECT * FROM production_episodes WHERE task_id=? AND episode_id=?', (cid, eid)).fetchone()
    if not row:
        raise HTTPException(404, '剧集不存在')
    return dict(row)


def state_of(db, cid: str) -> dict:
    info = task(db, cid)
    rows = [
        dict(r)
        for r in db.execute(
            'SELECT episode_id AS id,title FROM production_episodes '
            'WHERE task_id=? ORDER BY CAST(substr(episode_id,3) AS INTEGER)',
            (cid,),
        )
    ]
    return {
        'exists': True,
        'info': {
            'title': info['title'],
            'summary': info['summary'],
            'cover': info['cover'],
            'chapterCount': info['chapter_count'],
            'mode': info['mode'],
        },
        'series': {'title': info['title'], 'episodes': rows},
        'parameters': json.loads(info['parameters']),
    }


def save_document(db, cid: str, eid: str, name: str, text: str) -> None:
    if db.catalog_enabled:
        if name == DOCS['json']:
            relative = f'assets/任务/{cid}/{eid}/{name}'
        elif name in (DOCS['board'], DOCS['prompts']):
            relative = f'assets/分镜/{cid}/{eid}/{name}'
        else:
            relative = f'project/series/{cid}/剧集/{eid}/{name}'
        link = db.execute(
            'SELECT file_id FROM production_document_files WHERE task_id=? AND episode_id=? AND name=?',
            (cid, eid, name),
        ).fetchone()
        if link:
            indexed = workspace_catalog.lookup(db.project_id, db.project_root, file_id=link['file_id'])
            if not indexed:
                raise HTTPException(409, '正式文档未在项目索引中登记')
            relative = indexed['relative_path']
        if text or link:
            row = workspace_catalog.write_document(db.project_id, db.project_root, relative, text)
            db.execute(
                'INSERT OR REPLACE INTO production_document_files VALUES(?,?,?,?)',
                (cid, eid, name, row['file_id']),
            )
            text = ''
    db.execute('INSERT OR REPLACE INTO production_documents VALUES(?,?,?,?)', (cid, eid, name, text))


def episode_documents(db, cid: str, eid: str) -> tuple[dict, dict]:
    docs = {
        row['name']: row['content']
        for row in db.execute(
            'SELECT name,content FROM production_documents WHERE task_id=? AND episode_id=?',
            (cid, eid),
        )
    }
    refs = {}
    if db.catalog_enabled:
        for ref in db.execute(
            'SELECT name,file_id FROM production_document_files WHERE task_id=? AND episode_id=?',
            (cid, eid),
        ):
            row = workspace_catalog.lookup(db.project_id, db.project_root, file_id=ref['file_id'])
            if not row:
                raise HTTPException(409, '正式文档未在项目索引中登记')
            target = workspace_catalog.address(db.project_root, row['relative_path'])
            if not target.is_file():
                raise HTTPException(409, '正式文档在项目目录中缺失')
            docs[ref['name']] = target.read_text(encoding='utf-8-sig')
            refs[ref['name']] = row
    return docs, refs


def workflow_of(db, cid: str, eid: str) -> dict:
    ep = episode(db, cid, eid)
    values = {
        r['stage']: json.loads(r['payload'])
        for r in db.execute(
            'SELECT stage,payload FROM production_steps WHERE task_id=? AND episode_id=? ORDER BY stage',
            (cid, eid),
        )
    }
    docs, refs = episode_documents(db, cid, eid)
    documents = {key: docs[name] for key, name in DOCS.items() if name in docs}
    raw = json.dumps([values, documents], ensure_ascii=False, sort_keys=True).encode()
    return {
        'values': values,
        'version': hashlib.sha256(raw).hexdigest(),
        'source': ep['source'],
        'documents': documents,
        'documentFiles': refs,
    }


def list_projects(db) -> list[dict]:
    items = []
    for r in db.execute('SELECT * FROM production_tasks WHERE deleted_at IS NULL ORDER BY updated_at DESC'):
        item = dict(r)
        cid = item['id']
        count = db.execute('SELECT COUNT(*) FROM production_episodes WHERE task_id=?', (cid,)).fetchone()[0]
        counts = {
            r['name']: r['n']
            for r in db.execute(
                'SELECT name,COUNT(*) AS n FROM production_documents '
                'WHERE task_id=? AND length(trim(content))>0 GROUP BY name',
                (cid,),
            )
        }
        if db.catalog_enabled:
            for row in db.execute(
                'SELECT name,COUNT(*) AS n FROM production_document_files WHERE task_id=? GROUP BY name',
                (cid,),
            ):
                counts[row['name']] = db.execute(
                    """SELECT COUNT(*) FROM production_documents d
                    WHERE d.task_id=? AND d.name=? AND (length(trim(d.content))>0 OR EXISTS(
                      SELECT 1 FROM production_document_files f
                      WHERE f.task_id=d.task_id AND f.episode_id=d.episode_id AND f.name=d.name))""",
                    (cid, row['name']),
                ).fetchone()[0]
        items.append(
            {
                'id': cid,
                'title': item['title'],
                'summary': item['summary'],
                'cover': item['cover'],
                'chapterCount': item['chapter_count'],
                'mode': item['mode'],
                'parameters': json.loads(item['parameters']),
                'episodeCount': count,
                'scriptCount': counts.get('剧本.md', 0),
                'boardCount': counts.get('分镜.md', 0),
                'promptCount': counts.get('视频提示词.md', 0),
                'updatedAt': item['updated_at'],
            }
        )
    return items
