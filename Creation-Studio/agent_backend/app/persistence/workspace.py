"""SQLite persistence for workspace files, FTS5 file_index, knowledge collections, and plugins."""

import json
from contextlib import closing

from app.persistence.engine import connect

FILE_COLUMNS = (
    'id',
    'project',
    'session_id',
    'collection_id',
    'name',
    'suffix',
    'size',
    'digest',
    'status',
    'text',
    'error',
    'created',
    'source',
)


def row_file(row) -> dict:
    return dict(zip(FILE_COLUMNS, row))


def file_meta(row) -> dict:
    item = row_file(row)
    item.pop('text', None)
    return item


def get_file_row(project: str, file_id: str):
    with closing(connect()) as db:
        return db.execute('SELECT * FROM workspace_files WHERE project=? AND id=?', (project, file_id)).fetchone()


def list_files(project: str, session_id: str | None = None, collection_id: str | None = None) -> list[dict]:
    sql = (
        'SELECT id,project,session_id,collection_id,name,suffix,size,digest,status,NULL,error,created,source '
        'FROM workspace_files WHERE project=?'
    )
    params = [project]
    if session_id:
        sql += ' AND session_id=?'
        params.append(session_id)
    if collection_id:
        sql += ' AND collection_id=?'
        params.append(collection_id)
    with closing(connect()) as db:
        return [file_meta(row) for row in db.execute(sql + ' ORDER BY created DESC', params).fetchall()]


def knowledge_exists(project: str, collection_id: str) -> bool:
    with closing(connect()) as db:
        return bool(db.execute('SELECT 1 FROM knowledge WHERE id=? AND project=?', (collection_id, project)).fetchone())


def find_duplicate_upload(project: str, session_id: str | None, collection_id: str | None, name: str, digest: str):
    with closing(connect()) as db:
        return db.execute(
            'SELECT id FROM workspace_files '
            'WHERE project=? AND session_id IS ? AND collection_id IS ? AND name=? AND digest=?',
            (project, session_id, collection_id, name, digest),
        ).fetchone()


def insert_file_and_index(
    file_id: str,
    project: str,
    session_id: str | None,
    collection_id: str | None,
    name: str,
    suffix: str,
    size: int,
    digest: str,
    status: str,
    text: str,
    error: str,
    created: int,
    source: str | None,
) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'INSERT OR IGNORE INTO workspace_files '
            '(id,project,session_id,collection_id,name,suffix,size,digest,status,text,error,created,source) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                file_id,
                project,
                session_id,
                collection_id,
                name,
                suffix,
                size,
                digest,
                status,
                text,
                error,
                created,
                source,
            ),
        )
        chunks = [text[i : i + 3000] for i in range(0, len(text), 2800)] or ['文件名：' + name]
        if db.execute('SELECT changes()').fetchone()[0]:
            for i, chunk in enumerate(chunks):
                db.execute(
                    'INSERT INTO file_index (text,project,file_id,part) VALUES (?,?,?,?)',
                    (name + '\n' + chunk, project, file_id, i),
                )


def update_file_and_reindex(
    project: str, file_id: str, name: str, text: str, status: str, error: str, size: int, digest: str
) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'UPDATE workspace_files SET text=?,status=?,error=?,size=?,digest=? WHERE id=? AND project=?',
            (text, status, error, size, digest, file_id, project),
        )
        db.execute('DELETE FROM file_index WHERE file_id=?', (file_id,))
        for i, start in enumerate(range(0, len(text), 2800)):
            db.execute(
                'INSERT INTO file_index VALUES(?,?,?,?)',
                (name + '\n' + text[start : start + 3000], project, file_id, i),
            )


def update_recognized_text(project: str, file_id: str, name: str, text: str) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'UPDATE workspace_files SET text=?,status=?,error=? WHERE id=? AND project=?',
            (text, 'indexed', '', file_id, project),
        )
        db.execute('DELETE FROM file_index WHERE file_id=? AND project=?', (file_id, project))
        parts = [text[i : i + 3000] for i in range(0, len(text), 2800)] or [text[:3000]]
        for i, chunk in enumerate(parts):
            db.execute(
                'INSERT INTO file_index (text,project,file_id,part) VALUES (?,?,?,?)',
                (name + '\n' + chunk, project, file_id, i),
            )


def mark_recognition_failed(project: str, file_id: str, error: str) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'UPDATE workspace_files SET status=?,error=? WHERE id=? AND project=?',
            ('recognition_failed', error[:200], file_id, project),
        )


def search_index(project: str, session_id: str | None, terms: list[str], limit: int) -> list[tuple]:
    scope = 'f.project=? AND (f.session_id=? OR f.collection_id IS NOT NULL OR f.session_id IS NULL)'
    with closing(connect()) as db:
        params = [project, session_id]
        condition = ' OR '.join('i.text LIKE ?' for _ in terms)
        params += ['%' + t + '%' for t in terms]
        rows = []
        full_terms = [t for t in terms if len(t) >= 3]
        if full_terms:
            try:
                rows = db.execute(
                    'SELECT f.id,f.name,f.status,i.part,i.text '
                    'FROM file_index i JOIN workspace_files f ON f.id=i.file_id WHERE '
                    + scope
                    + ' AND i.text MATCH ? LIMIT ?',
                    (project, session_id, ' OR '.join(chr(34) + t + chr(34) for t in full_terms), min(limit, 10)),
                ).fetchall()
            except Exception:
                pass
        if not rows:
            rows = db.execute(
                'SELECT f.id,f.name,f.status,i.part,i.text '
                'FROM file_index i JOIN workspace_files f ON f.id=i.file_id WHERE '
                + scope
                + ' AND ('
                + condition
                + ') LIMIT ?',
                (*params, min(limit, 10)),
            ).fetchall()
        return rows


def delete_file_registration(project: str, file_id: str) -> None:
    with closing(connect()) as db, db:
        db.execute('DELETE FROM file_index WHERE file_id=? AND project=?', (file_id, project))
        db.execute('DELETE FROM workspace_files WHERE id=? AND project=?', (file_id, project))
        db.execute('DELETE FROM workspace_links WHERE file_id=?', (file_id,))
        db.execute('DELETE FROM workspace_locations WHERE file_id=?', (file_id,))


def list_file_versions(file_id: str) -> list[dict]:
    with closing(connect()) as db:
        return [
            dict(zip(('version', 'relativePath', 'digest'), r))
            for r in db.execute(
                'SELECT version,relative_path,digest FROM workspace_versions WHERE file_id=? ORDER BY version DESC',
                (file_id,),
            )
        ]


def get_file_version_path(file_id: str, version: int) -> str | None:
    with closing(connect()) as db:
        row = db.execute(
            'SELECT relative_path FROM workspace_versions WHERE file_id=? AND version=?',
            (file_id, version),
        ).fetchone()
        return row[0] if row else None


def list_knowledge(project: str) -> list[dict]:
    with closing(connect()) as db:
        result = [json.loads(r[0]) for r in db.execute('SELECT payload FROM knowledge WHERE project=?', (project,))]
        for row in result:
            row['file_count'] = db.execute(
                'SELECT COUNT(*) FROM workspace_files WHERE project=? AND collection_id=?',
                (project, row['id']),
            ).fetchone()[0]
        return result


def insert_knowledge(project: str, item: dict) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'INSERT INTO knowledge VALUES (?,?,?)',
            (item['id'], project, json.dumps(item, ensure_ascii=False)),
        )


def get_knowledge(project: str, kid: str) -> dict | None:
    with closing(connect()) as db:
        row = db.execute('SELECT payload FROM knowledge WHERE id=? AND project=?', (kid, project)).fetchone()
        return json.loads(row[0]) if row else None


def update_knowledge(project: str, kid: str, item: dict) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'UPDATE knowledge SET payload=? WHERE id=? AND project=?',
            (json.dumps(item, ensure_ascii=False), kid, project),
        )


def count_knowledge_files(project: str, kid: str) -> int:
    with closing(connect()) as db:
        return db.execute(
            'SELECT COUNT(*) FROM workspace_files WHERE project=? AND collection_id=?', (project, kid)
        ).fetchone()[0]


def delete_knowledge(project: str, kid: str) -> None:
    with closing(connect()) as db, db:
        db.execute('DELETE FROM knowledge WHERE id=? AND project=?', (kid, project))


def list_plugin_rows(project: str, kind: str | None = None) -> list[dict]:
    with closing(connect()) as db:
        rows = db.execute(
            'SELECT payload FROM plugins WHERE project=?' + (' AND kind=?' if kind else ''),
            (project, kind) if kind else (project,),
        ).fetchall()
    return [json.loads(r[0]) for r in rows]


def insert_plugin(project: str, item: dict) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'INSERT INTO plugins VALUES (?,?,?,?)',
            (item['id'], project, item['kind'], json.dumps(item, ensure_ascii=False)),
        )


def get_plugin(project: str, pid: str) -> dict | None:
    with closing(connect()) as db:
        row = db.execute('SELECT payload FROM plugins WHERE project=? AND id=?', (project, pid)).fetchone()
        return json.loads(row[0]) if row else None


def update_plugin(project: str, pid: str, item: dict) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'UPDATE plugins SET payload=? WHERE project=? AND id=?',
            (json.dumps(item, ensure_ascii=False), project, pid),
        )


def delete_plugin(project: str, pid: str) -> None:
    with closing(connect()) as db, db:
        db.execute('DELETE FROM plugins WHERE project=? AND id=?', (project, pid))
