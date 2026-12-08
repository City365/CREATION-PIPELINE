"""Persistence CRUD for conversations, executions, trajectories, compactions, run events, and goals."""

import json
from collections.abc import Callable
from contextlib import closing

from app.core.logging import get_logger
from app.persistence.engine import connect

logger = get_logger(__name__)
_on_save_hooks: list[Callable[[str, dict], None]] = []


def register_on_save(hook: Callable[[str, dict], None]) -> None:
    """Register a post-save hook (e.g. project workspace session export) via Dependency Inversion."""
    if hook not in _on_save_hooks:
        _on_save_hooks.append(hook)


def list_sessions(project: str) -> list[dict]:
    with closing(connect()) as db:
        return sorted(
            [json.loads(r[0]) for r in db.execute('SELECT payload FROM conversations WHERE project=?', (project,))],
            key=lambda c: c['updated'],
            reverse=True,
        )


def get_session(project: str, sid: str) -> dict | None:
    with closing(connect()) as db:
        r = db.execute('SELECT payload FROM conversations WHERE project=? AND id=?', (project, sid)).fetchone()
        return json.loads(r[0]) if r else None


def save(project: str, c: dict) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'INSERT INTO conversations VALUES (?,?,?) ON CONFLICT(project,id) DO UPDATE SET payload=excluded.payload',
            (project, c['id'], json.dumps(c, ensure_ascii=False)),
        )
    for hook in list(_on_save_hooks):
        try:
            hook(project, c)
        except Exception as exc:
            logger.warning('项目会话导出待恢复：%s', exc)


def delete(project: str, sid: str) -> None:
    with closing(connect()) as db, db:
        db.execute('DELETE FROM conversations WHERE project=? AND id=?', (project, sid))


def save_run(project: str, payload: dict) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'INSERT INTO executions VALUES (?,?,?) ON CONFLICT(project,id) DO UPDATE SET payload=excluded.payload',
            (project, payload['id'], json.dumps(payload, ensure_ascii=False)),
        )


def get_run(project: str, run_id: str) -> dict | None:
    with closing(connect()) as db:
        row = db.execute('SELECT payload FROM executions WHERE project=? AND id=?', (project, run_id)).fetchone()
        return json.loads(row[0]) if row else None


def append_trajectory(project: str, sid: str, run_id: str, seq: int, payload: dict) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'INSERT INTO trajectory_events VALUES (?,?,?,?,?)',
            (project, sid, run_id, seq, json.dumps(payload, ensure_ascii=False)),
        )


def session_trajectory(project: str, sid: str, offset: int | None = None, limit: int = 50) -> dict:
    with closing(connect()) as db:
        total = db.execute(
            'SELECT COUNT(*) FROM trajectory_events WHERE project=? AND session_id=?',
            (project, sid),
        ).fetchone()[0]
        if offset is None:
            offset = max(total - limit, 0)
        rows = db.execute(
            'SELECT payload FROM trajectory_events WHERE project=? AND session_id=? ORDER BY rowid LIMIT ? OFFSET ?',
            (project, sid, limit, offset),
        ).fetchall()
        items = [{**json.loads(row[0]), 'position': offset + i} for i, row in enumerate(rows)]
        return {
            'items': items,
            'total': total,
            'offset': offset,
            'previous_offset': max(offset - limit, 0) if offset else None,
            'next_offset': offset + len(items) if offset + len(items) < total else None,
        }


def run_trajectory(project: str, sid: str, run_id: str, offset: int = 0, limit: int = 50) -> dict:
    with closing(connect()) as db:
        args = (project, sid, run_id)
        total = db.execute(
            'SELECT COUNT(*) FROM trajectory_events WHERE project=? AND session_id=? AND run_id=?',
            args,
        ).fetchone()[0]
        rows = db.execute(
            'SELECT payload FROM trajectory_events WHERE project=? AND session_id=? AND run_id=? '
            'ORDER BY seq LIMIT ? OFFSET ?',
            (*args, limit, offset),
        ).fetchall()
        items = [{**json.loads(row[0]), 'position': offset + i} for i, row in enumerate(rows)]
        return {
            'items': items,
            'total': total,
            'offset': offset,
            'next_offset': offset + len(items) if offset + len(items) < total else None,
        }


def get_compaction(project: str, sid: str) -> dict | None:
    with closing(connect()) as db:
        row = db.execute('SELECT payload FROM compactions WHERE project=? AND session_id=?', (project, sid)).fetchone()
        return json.loads(row[0]) if row else None


def save_compaction(project: str, sid: str, payload: dict) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'INSERT INTO compactions VALUES (?,?,?) '
            'ON CONFLICT(project,session_id) DO UPDATE SET payload=excluded.payload',
            (project, sid, json.dumps(payload, ensure_ascii=False)),
        )


def append_run_events(project: str, run_id: str, events: list[dict]) -> int:
    if not events:
        return 0
    with closing(connect()) as db, db:
        db.executemany(
            'INSERT OR REPLACE INTO run_events VALUES (?,?,?,?)',
            [
                (project, run_id, int(e.get('seq') or i + 1), json.dumps(e, ensure_ascii=False))
                for i, e in enumerate(events)
            ],
        )
    return len(events)


def run_events_of(project: str, run_id: str, after: int = 0, limit: int = 20000) -> dict:
    with closing(connect()) as db:
        total = db.execute(
            'SELECT COUNT(*) FROM run_events WHERE project=? AND run_id=?', (project, run_id)
        ).fetchone()[0]
        rows = db.execute(
            'SELECT payload FROM run_events WHERE project=? AND run_id=? AND seq>? ORDER BY seq LIMIT ?',
            (project, run_id, int(after), int(limit)),
        ).fetchall()
        return {'items': [json.loads(r[0]) for r in rows], 'total': total}


def load_goal(project: str, session_id: str) -> dict | None:
    with closing(connect()) as db:
        row = db.execute('SELECT payload FROM goals WHERE project=? AND session_id=?', (project, session_id)).fetchone()
        return json.loads(row[0]) if row else None


def save_goal(project: str, session_id: str, payload: dict) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'INSERT INTO goals VALUES (?,?,?) ON CONFLICT(project,session_id) DO UPDATE SET payload=excluded.payload',
            (project, session_id, json.dumps(payload, ensure_ascii=False)),
        )
