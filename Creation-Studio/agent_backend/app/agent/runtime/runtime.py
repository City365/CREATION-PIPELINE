"""Request lifecycle owner; delegates exceptions, decision cards, and round execution."""

import asyncio
import contextvars
import os
import time
from collections import deque
from contextlib import asynccontextmanager, suppress

from app.core.logging import configure_logging, get_logger
from app.persistence import harness_runs as run_store

from .decision import apply_grant as _apply_grant
from .decision import await_decision as _await_decision
from .decision import build_decision_payload as _build_decision_payload
from .decision import resolve_decision as _resolve_decision
from .exceptions import (
    CONTINUABLE,
    KEPT_REASONS,
    REASON_TEXT,
    BudgetPaused,
    PermissionPaused,
    Rollover,
    RunStopped,
    encode,
    reason_text,
)
from .executor import _open_round, execute, operation, rollover_prompt

logger = get_logger(__name__)

current = contextvars.ContextVar('harness_runtime', default=None)

# 进程内的活动运行表：决策接口按 (project, run_id) 找回挂起中的 ctx。
# 单 uvicorn 进程，同一时刻一条运行只有一个 owner，不需要跨进程共享。
ACTIVE = {}


def enabled(project):
    """harness 现在是产品的默认引擎，legacy 退成兼容路径。

    规则：
    - `HARNESS_RUNTIME_ENABLED=0` → 整体退回 legacy（应急开关）
    - `HARNESS_PROJECT_DENYLIST=a,b` → 点名排除个别项目
    - `HARNESS_PROJECT_ALLOWLIST=a,b` → 显式列了就只走列表（保留旧行为，测试用）
    - 都不设 → 所有项目走 harness
    """
    if os.getenv('HARNESS_RUNTIME_ENABLED', 'true').lower() not in ('1', 'true'):
        return False
    denied = [item.strip() for item in os.getenv('HARNESS_PROJECT_DENYLIST', '').split(',') if item.strip()]
    if project in denied:
        return False
    allowed = [item.strip() for item in os.getenv('HARNESS_PROJECT_ALLOWLIST', '').split(',') if item.strip()]
    if allowed:
        return project in allowed
    return True


class Runtime:
    def __init__(self, project, payload, seconds=180):
        self.project = project
        self.run_id = payload['id']
        self.payload = payload
        self.seconds = seconds
        self.deadline = time.monotonic() + seconds
        self.reason = None
        # 硬期限晚于软期限：软期限到了先去问用户要不要续时间，硬期限才真的停。
        self.grace = float(os.getenv('WMD_DEADLINE_GRACE', '120'))
        self.hard_deadline = self.deadline + self.grace
        self.receipt = {
            'id': self.run_id,
            'session_id': payload['session_id'],
            'status': 'failed',
            'started_at': payload['started_at'],
            'steps': [],
            'plan': None,
            'summary': '',
            'model': '',
            'provider': '',
            'tool_count': 0,
            'history_count': 0,
            'skill': '',
            'evidence_scope': '准备阶段尚未取得分析结果',
            'input_hash': payload['input_hash'],
        }
        self.outbox = deque()
        self.paused = False
        self.decision = None
        self.decision_event = None
        self.decision_timeout = int(os.getenv('WMD_DECISION_TIMEOUT', '1800'))
        self.grants = []
        self._approved_commands = set()
        self.round = int(payload.get('round') or 1)
        self.round_limit = int(os.getenv('WMD_MAX_ROUNDS', '6'))
        self.carry_plan = None
        self.carry_artifacts = []
        self.rounds = []
        self.stall = 0
        self.progress_history = []
        self.input_budget_scale = 1.0
        from .budget import BudgetLedger

        self.budget = BudgetLedger(self)

    def check(self):
        if self.reason:
            raise RunStopped(self.reason)
        if time.monotonic() >= self.hard_deadline:
            self.reason = 'deadline_exceeded'
            raise RunStopped(self.reason)
        item = run_store.get(self.project, self.run_id)
        if not item or item['status'] in run_store.TERMINAL:
            self.reason = 'lease_expired'
            raise RunStopped(self.reason)
        if item.get('cancel_requested_at'):
            self.reason = 'user_cancelled'
            raise RunStopped(self.reason)

    def check_soft(self):
        """挂起期间用：只看取消/租约，不看期限——正在等用户回答，不能因为等得久就自己死掉。"""
        if self.reason:
            raise RunStopped(self.reason)
        item = run_store.get(self.project, self.run_id)
        if not item or item['status'] in run_store.TERMINAL:
            self.reason = 'lease_expired'
            raise RunStopped(self.reason)
        if item.get('cancel_requested_at'):
            self.reason = 'user_cancelled'
            raise RunStopped(self.reason)

    def emit(self, event):
        self.outbox.append(event)

    def drain(self):
        items = []
        while self.outbox:
            items.append(self.outbox.popleft())
        return items

    def progress_note(self):
        """「已经做到哪儿了」——决策卡上写清代价，用户知道停下不会丢产出。"""
        receipt = self.receipt or {}
        steps = (receipt.get('plan') or {}).get('steps') or []
        parts = []
        if steps:
            done = sum(1 for s in steps if s.get('status') in ('completed', 'blocked'))
            parts.append('已完成 ' + str(done) + '/' + str(len(steps)) + ' 步')
        arts = receipt.get('artifacts') or []
        if arts:
            size = sum(int(a.get('bytes') or a.get('size') or 0) for a in arts)
            parts.append(
                '产出 '
                + str(len(arts))
                + ' 份文件'
                + (('（' + str(max(1, round(size / 1024))) + ' KB）') if size else '')
            )
        used = self.budget.used_counts()
        if used.get('model_calls'):
            parts.append('已用 ' + str(used['model_calls']) + ' 次模型调用')
        if used.get('tool_calls'):
            parts.append(str(used['tool_calls']) + ' 次工具调用')
        return '，'.join(parts) or '这一步还没有可保留的产出'

    def decision_payload(self, kind, detail):
        return _build_decision_payload(self, kind, detail)

    def approve_command_once(self, command):
        key = ' '.join(str(command or '').split())
        if key:
            self._approved_commands.add(key)

    def is_command_approved_once(self, command):
        key = ' '.join(str(command or '').split())
        if key in self._approved_commands:
            self._approved_commands.discard(key)
            return True
        return False

    def apply_grant(self, kind, action):
        return _apply_grant(self, kind, action)

    def decide(self, action='continue', note=None):
        return _resolve_decision(self, action=action, note=note)

    def can_rollover(self):
        return self.round < self.round_limit

    def progress_sig(self):
        """「这一轮到底推进了什么」，用于防止额度过小导致无限空转换轮。"""
        receipt = self.receipt or {}
        steps = (receipt.get('plan') or {}).get('steps') or []
        done = sum(1 for s in steps if s.get('status') in ('completed', 'blocked'))
        return (done, len(receipt.get('artifacts') or []), int(receipt.get('tool_count') or 0))

    async def on_budget_pause(self, pause):
        """额度到顶时的分叉点：还能换轮就换轮，轮次也用满了才把决定交给用户。"""
        if pause.reason in CONTINUABLE:
            if self.can_rollover() and self.stall < 2:
                raise Rollover(pause.reason, pause.detail)
            await self.request_decision('rounds', pause.reason, pause.detail)
            return
        await self.request_decision(pause.kind, pause.reason, pause.detail)

    def round_summary(self):
        """交给下一轮/前端的一轮摘要：轮号、用掉多少、停在哪。"""
        receipt = self.receipt or {}
        used = self.budget.used_counts()
        return {
            'round': self.round,
            'run_id': self.run_id,
            'reason_code': self.reason,
            'reason_short': {
                'model_calls_exceeded': '模型调用次数用完',
                'tool_calls_exceeded': '工具调用次数用完',
                'deadline_exceeded': '这一轮时长用完',
                'total_tokens_exceeded': '上下文贴到窗口上限',
                'context_budget_exceeded': '上下文体积超预算',
            }.get(self.reason, self.reason),
            'model_calls': used.get('model_calls'),
            'tool_calls': used.get('tool_calls'),
            'output_tokens': self.budget.output,
            'status': receipt.get('status'),
            'plan': receipt.get('plan'),
            'artifacts': receipt.get('artifacts') or [],
            'duration_ms': (receipt.get('finished_at') or run_store.now())
            - (receipt.get('started_at') or run_store.now()),
        }

    async def request_decision(self, kind, reason=None, detail=None):
        return await _await_decision(self, kind, reason=reason, detail=detail)

    async def request_command_approval(self, command, cwd='', prefix=''):
        resolved = await self.request_decision(
            'command_permission',
            'command_permission_required',
            {'command': command, 'cwd': cwd, 'prefix': prefix},
        )
        approved = resolved.get('state') == 'resolved' and resolved.get('chosen') in ('allow_once', 'allow_prefix')
        return {'approved': approved, 'action': resolved.get('chosen', 'deny'), 'prefix': prefix}

    async def guarded(self, awaitable):
        task = asyncio.ensure_future(awaitable)
        try:
            while True:
                self.check()
                done, _ = await asyncio.wait(
                    {task}, timeout=min(0.15, max(0.02, self.hard_deadline - time.monotonic()))
                )
                if done:
                    result = task.result()
                    self.check()
                    return result
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task

    def receipt_status(self, receipt):
        if self.reason:
            if self.reason == 'output_tokens_exceeded':
                receipt['status'] = 'partial'
                receipt['output_limited'] = True
            elif self.reason in ('user_cancelled', 'client_disconnected'):
                receipt['status'] = 'cancelled'
            elif self.reason in ('user_stopped_at_decision', 'decision_timeout', 'decision_missing'):
                receipt['status'] = 'partial'
            elif receipt.get('rolled_over'):
                receipt['status'] = 'partial'
            elif self.reason.endswith('exceeded'):
                receipt['status'] = 'budget_exceeded'
            elif self.reason in ('resume_write_blocked', 'tool_not_allowed', 'skill_revoked'):
                receipt['status'] = 'blocked'
            else:
                receipt['status'] = 'interrupted'
        if self.decision:
            receipt['decision'] = self.decision
        if self.grants:
            receipt['decisions'] = list(self.grants)
        self.budget.publish()
        status = receipt.get('status', 'failed')
        if status == 'running':
            status = 'partial'
        receipt['status'] = status
        receipt['outcome'] = 'succeeded' if status == 'completed' else status
        receipt['reason_code'] = (
            self.reason
            or receipt.get('reason_code')
            or ('response_generated' if status == 'completed' else 'execution_failed')
        )
        receipt['finished_at'] = receipt.get('finished_at') or run_store.now()
        receipt['duration_ms'] = receipt['finished_at'] - receipt.get('started_at', self.payload['started_at'])
        receipt['engine_version'] = 'harness/2.0'
        return receipt

    def finish(self):
        ACTIVE.pop((self.project, self.run_id), None)
        receipt = self.receipt_status(self.receipt or {'status': 'failed'})
        payload = run_store.update(
            self.project,
            self.run_id,
            status=receipt['outcome'],
            phase='finished',
            outcome=receipt['outcome'],
            reason_code=receipt['reason_code'],
            finished_at=run_store.now(),
            execution=receipt,
        )
        return run_store.append_event(
            self.project,
            self.run_id,
            {
                'type': 'run_finished',
                'status': payload['status'],
                'reason_code': payload['reason_code'],
                'execution': receipt,
            },
        )

    def persist(self, event):
        return encode(run_store.append_event(self.project, self.run_id, event))


@asynccontextmanager
async def lifespan(app):
    from app.persistence import engine as db_engine

    configure_logging()
    db_engine.init_database()
    run_store.sweep()
    try:
        from app.agent.tools import spill

        spill.purge()
    except Exception as exc:  # 清理失败不能挡住启动
        logger.warning('启动清理 spill 临时目录失败：%s', exc)
    logger.info('Agent backend lifespan initialized')
    yield


__all__ = [
    'ACTIVE',
    'BudgetPaused',
    'CONTINUABLE',
    'KEPT_REASONS',
    'PermissionPaused',
    'REASON_TEXT',
    'Rollover',
    'RunStopped',
    'Runtime',
    '_open_round',
    'current',
    'enabled',
    'encode',
    'execute',
    'lifespan',
    'operation',
    'reason_text',
    'rollover_prompt',
]
