"""Public task checkpoints only. Resume never replays an uncertain workspace write."""

import hashlib
import json
import os

from fastapi import HTTPException

from app.persistence import harness_runs as run_store


def tool_state(ctx, key, name, write, status):
    run_store.save_tool_state(ctx.project, ctx.run_id, key, name, bool(write), status)


def uncertain(project, rid):
    return run_store.list_uncertain_writes(project, rid)


def save(ctx):
    receipt = ctx.receipt or {}
    payload = {
        'schema_version': 'task-checkpoint/1',
        'created_at': run_store.now(),
        'plan': receipt.get('plan'),
        'artifacts': receipt.get('artifacts', []),
        'sources': getattr(ctx, 'sources', {}),
        'resource_hash': (receipt.get('resource_snapshot') or {}).get('snapshot_hash'),
        'skill_manifest': getattr(ctx, 'skill_manifest', []),
        'active_skills': sorted(getattr(ctx, 'active_skills', set())),
    }
    raw = json.dumps(payload, ensure_ascii=False)
    if len(raw.encode()) > 256000:
        return  # No truncated checkpoint is considered resumable.
    receipt['checkpoint_available'] = bool(payload['plan'])
    run_store.save_checkpoint(ctx.project, ctx.run_id, raw)


def get(project, rid):
    return run_store.get_checkpoint(project, rid)


def load(project, rid):
    if os.getenv('HARNESS_RESUME_ENABLED', '').lower() not in ('1', 'true'):
        raise HTTPException(409, '检查点恢复尚未启用')
    parent = run_store.get(project, rid)
    if not parent:
        raise HTTPException(404, '原运行不存在')
    if parent['status'] not in {'cancelled', 'interrupted', 'budget_exceeded', 'failed', 'partial'}:
        raise HTTPException(409, '仅中断或未完成任务可恢复')
    if uncertain(project, rid):
        raise HTTPException(409, '存在结果未知或失败的写入，需先核对工作空间；禁止自动重放')
    checkpoint = get(project, rid)
    if not checkpoint or not checkpoint.get('plan'):
        raise HTTPException(409, '没有可恢复的工具边界检查点，请重新发起任务')
    from app.services.workspace.files import file_path, file_record

    for item in checkpoint.get('artifacts', []):
        try:
            actual = file_record(project, item['id'], parent['session_id'])
            assert hashlib.sha256(file_path(actual).read_bytes()).hexdigest() == item['digest']
        except Exception:
            raise HTTPException(409, '检查点交付文件缺失或已改变，请重新配置任务')
    return parent, checkpoint
