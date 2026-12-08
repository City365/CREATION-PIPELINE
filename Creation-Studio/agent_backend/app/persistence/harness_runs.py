"""Durable harness run ownership, events, checkpoints, and write-tool tracking."""

import json
import time
import uuid
from contextlib import closing

from app.persistence.engine import connect

TERMINAL = {'succeeded', 'partial', 'blocked', 'failed', 'cancelled', 'budget_exceeded', 'interrupted'}


class Conflict(Exception):
    def __init__(self, message, run_id=None):
        super().__init__(message)
        self.run_id = run_id


def now() -> int:
    return int(time.time() * 1000)


def _expired(db) -> None:
    rows = db.execute(
        'SELECT project,id,payload FROM harness_runs WHERE lease_until>0 AND lease_until<?',
        (now(),),
    ).fetchall()
    for project, rid, raw in rows:
        payload = json.loads(raw)
        payload.update(
            status='interrupted',
            outcome='interrupted',
            reason_code='lease_expired',
            finished_at=now(),
        )
        if payload.get('execution'):
            payload['execution'].update(
                status='interrupted',
                outcome='interrupted',
                reason_code='lease_expired',
                finished_at=payload['finished_at'],
            )
        db.execute(
            'UPDATE harness_runs SET status=?,lease_until=0,payload=? WHERE project=? AND id=?',
            ('interrupted', json.dumps(payload, ensure_ascii=False), project, rid),
        )


def claim(project, sid, request_id, input_hash, seconds=180, principal=None):
    with closing(connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        _expired(db)
        row = db.execute(
            'SELECT input_hash,payload FROM harness_runs WHERE project=? AND session_id=? AND request_id=?',
            (project, sid, request_id),
        ).fetchone()
        if row:
            payload = json.loads(row[1])
            if row[0] != input_hash:
                raise Conflict('同一请求编号不能用于不同内容', payload['id'])
            return payload, False
        row = db.execute(
            'SELECT id FROM harness_runs WHERE project=? AND session_id=? AND lease_until>0',
            (project, sid),
        ).fetchone()
        if row:
            raise Conflict('当前会话正在执行任务', row[0])
        if db.execute('SELECT COUNT(*) FROM harness_runs WHERE lease_until>0').fetchone()[0] >= 8:
            raise Conflict('智能体全局并发已达上限')
        if (
            db.execute('SELECT COUNT(*) FROM harness_runs WHERE project=? AND lease_until>0', (project,)).fetchone()[0]
            >= 4
        ):
            raise Conflict('当前项目并发已达上限')
        user_id = (principal or {}).get('user_id')
        if (
            user_id
            and user_id != 'development-local'
            and db.execute(
                "SELECT COUNT(*) FROM harness_runs WHERE lease_until>0 AND json_extract(payload,'$.user_id')=?",
                (user_id,),
            ).fetchone()[0]
            >= 2
        ):
            raise Conflict('当前用户并发已达上限')
        rid = str(uuid.uuid4())
        ts = now()
        payload = {
            'id': rid,
            'run_id': rid,
            'session_id': sid,
            'project_id': project,
            'client_request_id': request_id,
            'input_hash': input_hash,
            'user_id': user_id,
            'security_mode': (principal or {}).get('security_mode', 'development'),
            'engine_version': 'harness/2.0',
            'policy_version': 'runtime/2',
            'status': 'accepted',
            'phase': 'accepted',
            'revision': 1,
            'started_at': ts,
            'cancel_requested_at': None,
        }
        db.execute(
            'INSERT INTO harness_runs VALUES (?,?,?,?,?,?,?,?)',
            (
                project,
                rid,
                sid,
                request_id,
                input_hash,
                'accepted',
                ts + int((seconds + 30) * 1000),
                json.dumps(payload, ensure_ascii=False),
            ),
        )
        return payload, True


def get(project, rid):
    with closing(connect()) as db, db:
        _expired(db)
        row = db.execute('SELECT payload FROM harness_runs WHERE project=? AND id=?', (project, rid)).fetchone()
        return json.loads(row[0]) if row else None


def busy(project, sid) -> bool:
    with closing(connect()) as db, db:
        _expired(db)
        return bool(
            db.execute(
                'SELECT 1 FROM harness_runs WHERE project=? AND session_id=? AND lease_until>0',
                (project, sid),
            ).fetchone()
        )


def update(project, rid, **changes):
    with closing(connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT payload,status FROM harness_runs WHERE project=? AND id=?', (project, rid)).fetchone()
        if not row:
            return None
        item = json.loads(row[0])
        if row[1] in TERMINAL:
            return item
        item.update(changes)
        item['revision'] += 1
        lease = (
            0
            if item['status'] in TERMINAL
            else db.execute('SELECT lease_until FROM harness_runs WHERE project=? AND id=?', (project, rid)).fetchone()[
                0
            ]
        )
        db.execute(
            'UPDATE harness_runs SET payload=?,status=?,lease_until=? WHERE project=? AND id=?',
            (json.dumps(item, ensure_ascii=False), item['status'], lease, project, rid),
        )
        return item


def cancel(project, rid):
    return update(project, rid, cancel_requested_at=now())


def renew(project, rid, seconds=180) -> bool:
    """给还在跑的运行续租。"""
    with closing(connect()) as db, db:
        row = db.execute('SELECT status FROM harness_runs WHERE project=? AND id=?', (project, rid)).fetchone()
        if not row or row[0] in TERMINAL:
            return False
        db.execute(
            'UPDATE harness_runs SET lease_until=? WHERE project=? AND id=?',
            (now() + int((max(30, seconds) + 30) * 1000), project, rid),
        )
        return True


def append_event(project, rid, event):
    with closing(connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        seq = db.execute(
            'SELECT COALESCE(MAX(seq),0)+1 FROM harness_events WHERE project=? AND run_id=?',
            (project, rid),
        ).fetchone()[0]
        result = {
            **event,
            'run_id': rid,
            'sequence': seq,
            'event_id': rid + ':' + str(seq),
            'schema_version': 'run-event/1.0',
            'timestamp': now(),
        }
        db.execute(
            'INSERT INTO harness_events VALUES (?,?,?,?)',
            (project, rid, seq, json.dumps(result, ensure_ascii=False)),
        )
        return result


def events(project, rid, after=0, limit=100):
    with closing(connect()) as db:
        return [
            json.loads(r[0])
            for r in db.execute(
                'SELECT payload FROM harness_events WHERE project=? AND run_id=? AND seq>? ORDER BY seq LIMIT ?',
                (project, rid, after, limit),
            )
        ]


def find_request(project, sid, request_id):
    with closing(connect()) as db:
        row = db.execute(
            'SELECT id FROM harness_runs WHERE project=? AND session_id=? AND request_id=?',
            (project, sid, request_id),
        ).fetchone()
        return get(project, row[0]) if row else None


def sweep() -> None:
    with closing(connect()) as db, db:
        _expired(db)


def save_tool_state(project: str, run_id: str, call_key: str, name: str, is_write: bool, status: str) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'INSERT INTO harness_tool_calls VALUES (?,?,?,?,?,?) '
            'ON CONFLICT(project,run_id,call_key) DO UPDATE SET status=excluded.status',
            (project, run_id, call_key, name, int(is_write), status),
        )


def list_uncertain_writes(project: str, run_id: str) -> list[dict]:
    with closing(connect()) as db:
        return [
            {'call_key': r[0], 'name': r[1], 'status': r[2]}
            for r in db.execute(
                'SELECT call_key,name,status FROM harness_tool_calls '
                "WHERE project=? AND run_id=? AND is_write=1 AND status!='succeeded'",
                (project, run_id),
            )
        ]


def save_checkpoint(project: str, run_id: str, raw_payload: str) -> None:
    with closing(connect()) as db, db:
        db.execute(
            'INSERT INTO harness_checkpoints VALUES (?,?,?) '
            'ON CONFLICT(project,run_id) DO UPDATE SET payload=excluded.payload',
            (project, run_id, raw_payload),
        )


def get_checkpoint(project: str, run_id: str) -> dict | None:
    with closing(connect()) as db:
        row = db.execute(
            'SELECT payload FROM harness_checkpoints WHERE project=? AND run_id=?',
            (project, run_id),
        ).fetchone()
        return json.loads(row[0]) if row else None
