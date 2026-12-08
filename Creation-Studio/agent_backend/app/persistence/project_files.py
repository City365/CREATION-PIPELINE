"""SQLite persistence for project workspace file locations, links, versions, and portable mirror."""

import sqlite3
from contextlib import closing
from pathlib import Path

from app.persistence.engine import connect
from app.persistence.schema import init_mirror_schema


def get_location(file_id: str) -> dict | None:
    with closing(connect()) as db:
        row = db.execute(
            'SELECT project,relative_path,origin,category,version FROM workspace_locations WHERE file_id=?',
            (file_id,),
        ).fetchone()
    return dict(zip(('project', 'relative_path', 'origin', 'category', 'version'), row)) if row else None


def find_location_by_path(project: str, relative: str) -> tuple | None:
    with closing(connect()) as db:
        return db.execute(
            'SELECT file_id,version FROM workspace_locations WHERE project=? AND relative_path=?',
            (project, relative),
        ).fetchone()


def upsert_location_and_link(
    file_id: str,
    project: str,
    session_id: str | None,
    relative: str,
    origin: str,
    category: str,
) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'INSERT INTO workspace_locations(file_id,project,relative_path,origin,category) '
            'VALUES(?,?,?,?,?) ON CONFLICT(file_id) DO UPDATE SET '
            'relative_path=excluded.relative_path,'
            "origin=CASE WHEN excluded.origin='input' THEN workspace_locations.origin ELSE excluded.origin END,"
            'category=excluded.category',
            (file_id, project, relative, origin, category),
        )
        if session_id:
            db.execute(
                'INSERT INTO workspace_links(project,session_id,file_id,role) VALUES(?,?,?,?) '
                'ON CONFLICT(project,session_id,file_id) DO UPDATE SET role=excluded.role',
                (project, session_id, file_id, origin),
            )


def is_shared(project: str, session_id: str, file_id: str) -> bool:
    with closing(connect()) as db:
        return bool(
            db.execute(
                'SELECT 1 FROM workspace_links WHERE project=? AND session_id=? AND file_id=?',
                (project, session_id, file_id),
            ).fetchone()
        )


def record_version_and_bump(file_id: str, version: int, relative_archive: str, digest: str) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'INSERT OR IGNORE INTO workspace_versions VALUES(?,?,?,?)',
            (file_id, version, relative_archive, digest),
        )
        db.execute('UPDATE workspace_locations SET version=version+1 WHERE file_id=?', (file_id,))


def load_mirror_rows(project: str) -> tuple[list, list, list]:
    with closing(connect()) as db:
        files = db.execute(
            'SELECT l.file_id,l.relative_path,l.origin,l.category,l.version,f.name,f.digest '
            'FROM workspace_locations l JOIN workspace_files f ON f.id=l.file_id WHERE l.project=?',
            (project,),
        ).fetchall()
        links = db.execute('SELECT session_id,file_id,role FROM workspace_links WHERE project=?', (project,)).fetchall()
        versions = db.execute(
            'SELECT v.file_id,v.version,v.relative_path,v.digest '
            'FROM workspace_versions v JOIN workspace_locations l ON l.file_id=v.file_id '
            'WHERE l.project=?',
            (project,),
        ).fetchall()
    return files, links, versions


def write_mirror_db(mirror_path: Path, files: list, links: list, versions: list) -> None:
    with closing(sqlite3.connect(mirror_path, timeout=10)) as db, db:
        init_mirror_schema(db)
        for table in ('files', 'links', 'versions'):
            db.execute('DELETE FROM ' + table)
        db.executemany('INSERT INTO files VALUES(?,?,?,?,?,?,?)', files)
        db.executemany('INSERT INTO links VALUES(?,?,?)', links)
        db.executemany('INSERT INTO versions VALUES(?,?,?,?)', versions)


def delete_migrated_file_records(file_ids: list[str]) -> None:
    with closing(connect()) as db, db:
        for fid in file_ids:
            db.execute('DELETE FROM workspace_links WHERE file_id=?', (fid,))
            db.execute('DELETE FROM workspace_locations WHERE file_id=?', (fid,))
