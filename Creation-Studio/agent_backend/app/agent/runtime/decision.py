"""Interactive budget/permission decision cards, grant application, and suspension loop."""

import asyncio
import time
import uuid

from app.persistence import harness_runs as run_store

from .exceptions import RunStopped


def build_decision_payload(ctx, kind, detail):
    detail = detail or {}
    used = ctx.budget.used_counts()
    limits = ctx.budget.limits
    kept = ctx.progress_note()
    if kind in ('model_calls', 'tool_calls'):
        name = '模型调用' if kind == 'model_calls' else '工具调用'
        limit = int(limits.get(kind) or 0)
        title = '本轮的' + name + '次数用完了'
        message = (
            '上限是 ' + str(limit) + ' 次，已经用完。' + kept + '。现在停在这一步，还没结束——接着做还是收工，你说了算。'
        )
        options = [
            {
                'action': 'extend',
                'label': '再给 ' + str(max(8, limit)) + ' 次，继续做完',
                'hint': '额度翻倍；历史、计划、已落盘文件全部沿用，从当前这一步接着走，不重跑',
                'recommended': True,
            },
            {
                'action': 'unlimited',
                'label': '本轮不再限制' + name + '次数',
                'hint': '只放开这一轮；下次提交仍按新上限开始',
            },
            {
                'action': 'stop',
                'label': '停下，保存成果',
                'hint': '计划、已完成步骤和文件都保留，之后可以从这里继续',
            },
        ]
    elif kind == 'rounds':
        rounds = int(ctx.round_limit or 1)
        extra = max(2, rounds)
        if ctx.stall >= 2:
            title = '连续几轮都没有新的进展'
            message = (
                '已经自动换到第 ' + str(ctx.round) + ' 轮，但最近两轮没多完成一步、也没多落一个文件——'
                '问题多半出在每轮额度太小（'
                + str(limits.get('model_calls'))
                + ' 次模型调用），换轮解决不了。'
                + kept
                + '。'
            )
            options = [
                {
                    'action': 'extend',
                    'label': '再给 ' + str(extra) + ' 轮试试',
                    'hint': '每轮拿回完整额度；计划和已完成步骤沿用',
                    'recommended': True,
                },
                {'action': 'unlimited', 'label': '这条任务不再限制轮次', 'hint': '跑到做完为止；随时可以点停止'},
                {'action': 'stop', 'label': '停下，保存成果', 'hint': '产出都保留，之后可以换个做法继续'},
            ]
            return {
                'id': str(uuid.uuid4()),
                'kind': kind,
                'reason': str(detail.get('reason') or 'rounds_stalled'),
                'title': title,
                'message': message,
                'used': used,
                'limit': {k: int(v) for k, v in limits.items() if isinstance(v, (int, float))},
                'elapsed_ms': run_store.now() - int(ctx.payload.get('started_at') or run_store.now()),
                'options': options,
                'state': 'pending',
                'created_at': run_store.now(),
            }
        title = '已经连续跑了 ' + str(ctx.round) + ' 轮，轮次用满了'
        message = (
            '为了不反复打断你，我一直在自动换轮接着做：现在到第 ' + str(ctx.round) + '/' + str(rounds) + ' 轮，'
            '每轮的最大额度也用完了。' + kept + '。再给几轮就能接着往下做。'
        )
        options = [
            {
                'action': 'extend',
                'label': '再给 ' + str(extra) + ' 轮，继续做完',
                'hint': '每轮重新拿满额度；计划和已完成步骤一路沿用',
                'recommended': True,
            },
            {'action': 'unlimited', 'label': '这条任务不再限制轮次', 'hint': '跑到做完为止；随时可以点停止'},
            {
                'action': 'stop',
                'label': '停下，保存成果',
                'hint': '计划、已完成步骤和文件都保留，之后可以从这里继续',
            },
        ]
    elif kind == 'command_permission':
        cmd = str(detail.get('command') or '')
        prefix = str(detail.get('prefix') or '')
        cwd = str(detail.get('cwd') or '')
        title = '工作区权限下需要审批一条命令'
        message = (
            '智能体请求在工作区执行命令：`'
            + cmd[:240]
            + '`'
            + (('（目录：' + cwd + '）') if cwd else '')
            + '。高危规则与路径边界已校验通过。'
        )
        options = [
            {
                'action': 'allow_once',
                'label': '仅本次允许执行',
                'hint': '只放行这一条命令，不改变当前权限档位',
                'recommended': True,
            },
        ]
        if prefix:
            options.append(
                {
                    'action': 'allow_prefix',
                    'label': '记住前缀「' + prefix + '」并执行',
                    'hint': '后续工作区内的单条 ' + prefix + ' 命令免确认（链式命令仍需确认）',
                }
            )
        options.append({'action': 'deny', 'label': '拒绝执行', 'hint': '不执行该命令，让智能体改用其他方式继续'})
    elif kind in ('deadline', 'seconds'):
        title = '本轮的运行时长用完了'
        minutes = int(round(ctx.seconds / 60)) or 1
        message = '这一轮已经跑了 ' + str(minutes) + ' 分钟。' + kept + '。要不要再加时间？'
        options = [
            {
                'action': 'extend',
                'label': '再跑 ' + str(minutes) + ' 分钟',
                'hint': '从当前进度接着做，不重跑',
                'recommended': True,
            },
            {'action': 'unlimited', 'label': '本轮不再限制时长', 'hint': '跑到做完为止；随时可以点停止'},
            {
                'action': 'stop',
                'label': '停下，保存成果',
                'hint': '计划、已完成步骤和文件都保留，之后可以从这里继续',
            },
        ]
    else:
        title = '单次请求的上下文超出模型窗口'
        message = (
            '这一次请求的输入加上输出已经贴到模型窗口上限，再往后模型会直接报错。' + kept + '。'
            '要么放宽窗口继续，要么压缩历史后再继续。'
        )
        options = [
            {
                'action': 'extend',
                'label': '放宽窗口，继续',
                'hint': '把单次请求的上下文上限翻一倍，接着做',
                'recommended': True,
            },
            {'action': 'unlimited', 'label': '本轮不再检查窗口', 'hint': '交给上游报错兜底；只在这一轮生效'},
            {'action': 'stop', 'label': '停下，保存成果', 'hint': '产出都保留，之后压缩历史再继续'},
        ]
    return {
        'id': str(uuid.uuid4()),
        'kind': kind,
        'reason': str(detail.get('reason') or kind + '_exceeded'),
        'title': title,
        'message': message,
        'used': used,
        'detail': detail,
        'limit': {k: int(v) for k, v in limits.items() if isinstance(v, (int, float))},
        'elapsed_ms': run_store.now() - int(ctx.payload.get('started_at') or run_store.now()),
        'options': options,
        'state': 'pending',
        'created_at': run_store.now(),
    }


def apply_grant(ctx, kind, action):
    """把用户的选择折算成新额度。返回改了哪几项，前端直接显示。"""
    led = ctx.budget
    grant = {}
    if action == 'stop':
        return grant
    now = time.monotonic()
    if action == 'unlimited':
        if kind == 'model_calls':
            led.limits['model_calls'] = 10**6
            grant['model_calls'] = led.limits['model_calls']
        elif kind == 'tool_calls':
            led.limits['tool_calls'] = 10**6
            grant['tool_calls'] = led.limits['tool_calls']
        elif kind == 'rounds':
            ctx.round_limit = 10**6
            grant['rounds'] = ctx.round_limit
        elif kind in ('deadline', 'seconds'):
            ctx.deadline = now + 86400
            ctx.hard_deadline = ctx.deadline + ctx.grace
            grant['seconds'] = 86400
        else:
            led.limits['total_tokens'] = 10**9
            grant['total_tokens'] = led.limits['total_tokens']
            ctx.input_budget_scale = 10**6
            led.window_full = 0
        return grant
    if kind == 'model_calls':
        # 至少再多给 8 次：上限被设成很小（或 0）时，翻倍等于没放开，会原地反复问。
        led.limits['model_calls'] = max(int(led.limits['model_calls']) * 2, int(led.limits['model_calls']) + 8)
        grant['model_calls'] = led.limits['model_calls']
    elif kind == 'rounds':
        # 「再加几轮」：不动当前轮额度（它已经用完了），只把轮次上限往上抬。
        ctx.round_limit = int(ctx.round_limit) + max(2, int(ctx.round_limit))
        grant['rounds'] = ctx.round_limit
        if isinstance(getattr(ctx, 'policy', None), dict):
            ctx.policy['rounds'] = ctx.round_limit
    elif kind == 'tool_calls':
        led.limits['tool_calls'] = max(int(led.limits['tool_calls']) * 2, int(led.limits['tool_calls']) + 8)
        grant['tool_calls'] = led.limits['tool_calls']
    elif kind in ('deadline', 'seconds'):
        ctx.deadline = now + ctx.seconds
        ctx.hard_deadline = ctx.deadline + ctx.grace
        grant['seconds'] = ctx.seconds
    else:
        led.limits['total_tokens'] = int(led.limits['total_tokens']) * 2
        grant['total_tokens'] = led.limits['total_tokens']
        ctx.input_budget_scale *= 2
        led.window_full = 0
    return grant


def resolve_decision(ctx, action='continue', note=None):
    """决策接口调用它。返回 None 表示「没有待决策的事项」，重复点击不会二次放额度。"""
    decision = ctx.decision
    if not decision or decision.get('state') != 'pending' or ctx.decision_event is None:
        return None
    action = str(action or 'extend').strip().lower()
    kind = decision.get('kind')
    if kind == 'command_permission':
        if action not in ('allow_once', 'allow_prefix', 'deny', 'stop'):
            action = 'deny'
        grant = {}
        if action == 'allow_once':
            grant = {'allow_once': True}
        elif action == 'allow_prefix':
            prefix = str((decision.get('detail') or {}).get('prefix') or '')
            if prefix:
                from app.agent.permissions import policy as perms

                perms.add_command_allowlist(prefix)
                grant = {'command_prefix': prefix}
            else:
                action = 'allow_once'
                grant = {'allow_once': True}
        state = 'denied' if action in ('deny', 'stop') else 'resolved'
        resolved = {
            **decision,
            'state': state,
            'chosen': action,
            'grant': grant,
            'note': (note or '')[:200],
            'resolved_at': run_store.now(),
        }
        ctx.decision = resolved
        ctx.grants.append({'kind': kind, 'action': action, 'grant': grant, 'at': resolved['resolved_at']})
        if ctx.receipt is not None:
            ctx.receipt['decisions'] = list(ctx.grants)
            ctx.receipt['decision'] = resolved
        ctx.budget.publish()
        run_store.update(ctx.project, ctx.run_id, status='running', phase='running', decision=resolved)
        ctx.decision_event.set()
        return resolved
    if action in ('continue', 'retry'):
        action = 'extend'
    if action not in ('extend', 'unlimited', 'stop'):
        action = 'extend'
    grant = ctx.apply_grant(kind, action)
    resolved = {
        **decision,
        'state': 'stopped' if action == 'stop' else 'resolved',
        'chosen': action,
        'grant': grant,
        'note': (note or '')[:200],
        'resolved_at': run_store.now(),
    }
    ctx.decision = resolved
    ctx.grants.append({'kind': resolved.get('kind'), 'action': action, 'grant': grant, 'at': resolved['resolved_at']})
    if ctx.receipt is not None:
        ctx.receipt['decisions'] = list(ctx.grants)
        ctx.receipt['decision'] = resolved
    ctx.budget.publish()
    if action != 'stop':
        run_store.update(ctx.project, ctx.run_id, status='running', phase='running', decision=resolved)
    else:
        run_store.update(ctx.project, ctx.run_id, decision=resolved)
    ctx.decision_event.set()
    return resolved


async def await_decision(ctx, kind, reason=None, detail=None):
    """挂起等一个决定。这是「不立即结束循环」的全部实现。"""
    if ctx.decision_event is None:
        ctx.decision_event = asyncio.Event()
    ctx.decision_event.clear()
    decision = ctx.decision_payload(kind, {**(detail or {}), 'reason': reason})
    ctx.decision = decision
    ctx.paused = True
    run_store.update(ctx.project, ctx.run_id, status='awaiting_decision', phase='awaiting_decision', decision=decision)
    run_store.renew(ctx.project, ctx.run_id, max(120, int(ctx.seconds)))
    ctx.emit({'type': 'budget_decision', 'decision': decision})
    started = time.monotonic()
    beats = 0
    try:
        while not ctx.decision_event.is_set():
            try:
                await asyncio.wait_for(ctx.decision_event.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass
            if ctx.decision_event.is_set():
                break
            beats += 1
            if beats % 15 == 0:
                run_store.renew(ctx.project, ctx.run_id, max(120, int(ctx.seconds)))
            ctx.check_soft()
            if time.monotonic() - started >= ctx.decision_timeout:
                ctx.decision = {**decision, 'state': 'timeout'}
                ctx.reason = 'decision_timeout'
                raise RunStopped(ctx.reason)
    finally:
        ctx.paused = False
    resolved = ctx.decision or {}
    if kind == 'command_permission' and resolved.get('state') == 'denied':
        ctx.emit({'type': 'budget_decision_resolved', 'decision': resolved})
        return resolved
    if resolved.get('state') == 'stopped':
        ctx.reason = 'user_stopped_at_decision'
        raise RunStopped(ctx.reason)
    if resolved.get('state') != 'resolved':
        ctx.reason = 'decision_missing'
        raise RunStopped(ctx.reason)
    ctx.emit({'type': 'budget_decision_resolved', 'decision': resolved})
    return resolved
