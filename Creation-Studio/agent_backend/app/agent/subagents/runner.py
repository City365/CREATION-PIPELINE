"""子智能体：把一个独立子任务拆成自己的 run。

之前只有一条线：一次用户提交 = 一个 run = 一个 agent，多件事只能排队做。
DSH 的 `dsh-subagent` 让子任务成为独立 run，父 run 只留引用。

这里落地的形态：
- 子 run 有自己的 run_id、自己的 receipt、自己的事件流（同一张 run_events 表）
- 父 run 只在自己的事件流里追加一条 `subagents[]` 记录（run_id + label + 结果摘要）
- 子 agent 的工具集继承父 run，但**去掉 spawn_subagent 本身**，只允许一层嵌套

父 run 不因为子 run 变大而变大：子 run 的 26 个字段、几百条事件全在自己的
run_id 下，需要细节就查 `/agent/executions/{sub_run_id}`。
"""

import asyncio
import os
import time
import uuid
from contextlib import suppress

from langchain_core.tools import tool

from app.agent.runtime import registry, runtime
from app.agent.runtime.budget import BudgetLedger
from app.agent.runtime.tool_gateway import ToolGateway
from app.agent.tools.tool_guard import ToolGuard
from app.core.logging import bind_log_context, get_logger
from app.persistence import conversations as store

logger = get_logger(__name__)

MAX_DEPTH = 1
PARALLEL_LIMIT = 6
DEFAULT_TIMEOUT = 600
SUMMARY_CHARS = 4000


class SubRuntime:
    """子智能体轻量运行时：独立预算、级联父取消、撞上限直接收尾返错给父 Agent（绝不抢弹用户决策卡）。"""

    def __init__(self, project, run_id, receipt, *, parent_ctx=None, timeout=DEFAULT_TIMEOUT):
        self.project = project
        self.run_id = run_id
        self.receipt = receipt
        self.parent_ctx = parent_ctx
        self.authorization = getattr(parent_ctx, 'authorization', None)
        self.skill_manifest = list(getattr(parent_ctx, 'skill_manifest', []) or [])
        self.active_skills = set(getattr(parent_ctx, 'active_skills', set()) or set())
        self.seconds = float(timeout or DEFAULT_TIMEOUT)
        self.deadline = time.monotonic() + self.seconds
        self.hard_deadline = self.deadline + 30.0
        self.reason = None
        self.paused = False
        self.decision = None
        self.round = 1
        self.round_limit = 1
        self.budget = BudgetLedger(
            self,
            model_calls=int(os.getenv('WMD_SUBAGENT_MODEL_CALLS', '24')),
            tool_calls=int(os.getenv('WMD_SUBAGENT_TOOL_CALLS', '40')),
            output_tokens=int(os.getenv('WMD_OUTPUT_TOKENS', '72000')),
            total_tokens=int(getattr(parent_ctx, 'context_window', 256000) or 256000),
        )

    def check(self):
        if self.reason:
            raise runtime.RunStopped(self.reason)
        if time.monotonic() >= self.hard_deadline:
            self.reason = 'deadline_exceeded'
            raise runtime.RunStopped(self.reason)
        if self.parent_ctx is not None:
            try:
                self.parent_ctx.check()
            except runtime.RunStopped as exc:
                self.reason = exc.reason or 'parent_stopped'
                raise runtime.RunStopped(self.reason) from exc

    async def on_budget_pause(self, pause):
        # 子智能体在后台运行，不抢弹用户决策卡；撞上限直接返回结构化错误交由父 Agent 决策。
        self.reason = pause.reason
        raise runtime.RunStopped(self.reason)

    async def guarded(self, awaitable):
        task = asyncio.ensure_future(awaitable)
        try:
            while True:
                self.check()
                remaining = max(0.02, self.hard_deadline - time.monotonic())
                done, _ = await asyncio.wait({task}, timeout=min(0.15, remaining))
                if done:
                    result = task.result()
                    self.check()
                    return result
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task


def open_run(project, parent_run_id, task, label='', model='', depth=0):
    """开一个子 run 并落一条初始回执。"""
    run_id = str(uuid.uuid4())
    receipt = {
        'schema_version': 'agent-run/2.0',
        'id': run_id,
        'parent_run_id': parent_run_id,
        'kind': 'subagent',
        'session_id': '',
        'label': label or task[:40],
        'task': task,
        'model': model,
        'depth': depth,
        'status': 'running',
        'started_at': int(time.time() * 1000),
        'evidence_scope': '父 run 继承的工具集与权限档位',
        'steps': [],
        'tools': [],
        'subagents': [],
        'summary': '',
    }
    store.save_run(project, receipt)
    return run_id, receipt


def finish_run(project, receipt, *, status, text, usage=None, error='', artifacts=None):
    receipt['status'] = status
    receipt['finished_at'] = int(time.time() * 1000)
    receipt['duration_ms'] = receipt['finished_at'] - receipt['started_at']
    receipt['summary'] = str(text or '')[:SUMMARY_CHARS]
    if usage:
        receipt['usage'] = {k: usage[k] for k in ('input_tokens', 'output_tokens', 'total_tokens') if k in usage}
    if error:
        receipt['error'] = error
    if artifacts:
        receipt['artifacts'] = artifacts
    store.save_run(project, receipt)
    return receipt


def _text_of(result):
    """把内层 agent 的最终消息压成文本。"""
    messages = []
    if isinstance(result, dict):
        messages = result.get('messages') or []
    elif hasattr(result, 'messages'):
        messages = result.messages or []
    for message in reversed(list(messages)):
        if getattr(message, 'type', '') != 'ai':
            continue
        content = getattr(message, 'content', '')
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [part.get('text', '') for part in content if isinstance(part, dict) and part.get('type') == 'text']
            if parts:
                return ''.join(parts)
    return ''


def _usage_of(result):
    messages = []
    if isinstance(result, dict):
        messages = result.get('messages') or []
    elif hasattr(result, 'messages'):
        messages = result.messages or []
    total = {'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0}
    found = False
    for message in messages:
        usage = getattr(message, 'usage_metadata', None) or {}
        if not usage:
            continue
        found = True
        for key in total:
            total[key] += int(usage.get(key) or 0)
    return total if found else None


_FORBIDDEN_SUBAGENT_TOOLS = frozenset({'spawn_subagent', 'run_parallel_subagents', 'ask_choice'})
_MUTATING_PLAN_TOOLS = frozenset(
    {'create_task_plan', 'record_step_result', 'set_goal', 'add_goal_progress', 'complete_goal'}
)
_WRITE_NAME_PREFIXES = (
    'write_',
    'edit_',
    'delete_',
    'move_',
    'copy_',
    'make_',
    'run_',
    'create_',
    'publish_',
    'submit_',
    'generate_',
    'extract_',
    'bind_',
    'update_',
    'assign_',
    'call_mcp_',
)


def _filter_tools(tools, *, read_only=False):
    out = []
    for item in tools or []:
        name = str(getattr(item, 'name', '') or '')
        if not name or name in _FORBIDDEN_SUBAGENT_TOOLS:
            continue
        if read_only:
            if name in _MUTATING_PLAN_TOOLS:
                continue
            if registry.is_capable(name):
                if registry.risk_of(name) != 'read_or_plan':
                    continue
            elif name.startswith(_WRITE_NAME_PREFIXES):
                continue
        out.append(item)
    return out


def _missing_sections(text, expect_sections):
    required = []
    for raw in expect_sections or []:
        sec = str(raw or '').strip()
        if sec and sec not in required:
            required.append(sec)
    if not required:
        return []
    body = str(text or '').lower()
    return [sec for sec in required if sec.lower() not in body]


def _emit_progress(parent_ctx, publish, payload):
    if parent_ctx is not None and hasattr(parent_ctx, 'emit'):
        try:
            parent_ctx.emit(payload)
            return
        except Exception:
            pass
    if callable(publish):
        try:
            publish(payload)
        except Exception:
            pass


async def execute(
    *,
    project,
    parent_run_id,
    task,
    model,
    tools,
    system_prompt,
    label='',
    depth=0,
    timeout=DEFAULT_TIMEOUT,
    create_agent=None,
    read_only=False,
    expect_sections=None,
):
    """跑一个子 run。返回给父 agent 看的结果，附 run_id 供追溯。"""
    from app.agent.mcp import client as mcp  # noqa: F401  确保异常类型可读

    run_id, receipt = open_run(
        project,
        parent_run_id,
        task,
        label=label,
        depth=depth,
        model=getattr(model, 'model_name', '') or getattr(model, 'model', ''),
    )
    receipt['read_only'] = bool(read_only)
    sub_prompt = _prompt(system_prompt, task, depth, read_only=read_only)
    # 不管调用方传了什么，子 run 里一律拿掉递归派发与面向用户的交互面板工具；
    # read_only=True 时进一步移除所有写工具与计划变更工具，避免并行写冲突与 catalog 409。
    usable = _filter_tools(tools, read_only=read_only)
    parent_ctx = runtime.current.get()
    sub_ctx = SubRuntime(project, run_id, receipt, parent_ctx=parent_ctx, timeout=timeout)
    if usable and all(registry.is_capable(getattr(item, 'name', '')) for item in usable):
        middlewares = [ToolGateway(sub_ctx, usable)]
    else:
        middlewares = [ToolGuard(project=project, run_id=run_id)]
    try:
        with bind_log_context(project_id=project, run_id=run_id):
            sub_ctx.check()
            graph = create_agent(model=model, tools=usable, middleware=middlewares, system_prompt=sub_prompt)
            result = await sub_ctx.guarded(
                asyncio.wait_for(
                    graph.ainvoke({'messages': [{'role': 'user', 'content': task}]}),
                    timeout=timeout,
                )
            )
    except asyncio.TimeoutError:
        logger.warning('Subagent timed out run_id=%s timeout=%ss', run_id, timeout)
        finish_run(project, receipt, status='failed', text='', error='子任务超时（' + str(timeout) + ' 秒）')
        return {'ok': False, 'run_id': run_id, 'error': '子任务超时（' + str(timeout) + ' 秒）'}
    except asyncio.CancelledError:
        finish_run(project, receipt, status='cancelled', text='', error='子任务已取消')
        raise
    except runtime.RunStopped as exc:
        logger.warning('Subagent stopped run_id=%s reason=%s', run_id, exc.reason)
        status = 'cancelled' if 'cancel' in str(exc.reason) else 'failed'
        finish_run(project, receipt, status=status, text='', error='子任务已停止：' + str(exc.reason))
        return {'ok': False, 'run_id': run_id, 'error': '子任务已停止：' + str(exc.reason)}
    except Exception as exc:
        logger.warning('Subagent failed run_id=%s err=%s: %s', run_id, type(exc).__name__, exc)
        finish_run(project, receipt, status='failed', text='', error=type(exc).__name__ + ': ' + str(exc))
        return {'ok': False, 'run_id': run_id, 'error': str(exc)}
    text = _text_of(result)
    usage = _usage_of(result)
    missing = _missing_sections(text, expect_sections)
    if missing:
        receipt['missing_sections'] = missing
    finish_run(
        project,
        receipt,
        status='completed' if text else 'failed',
        text=text,
        usage=usage,
        error='' if text else '子任务没有产出文本',
    )
    outcome = {
        'ok': bool(text),
        'run_id': run_id,
        'label': label or task[:40],
        'summary': text[:SUMMARY_CHARS],
        'usage': usage,
        'duration_ms': receipt['duration_ms'],
        'read_only': bool(read_only),
        'note': '子任务的完整轨迹在 /agent/executions/' + run_id + '，这里只给结论。',
    }
    if missing:
        outcome['missing_sections'] = missing
    return outcome


def _strip_ui_policies(base):
    """子智能体只向父智能体回报纯文本结论，去掉父提示词里的 GenUI 与 ask_choice 面板指令，避免指令打架。"""
    text = str(base or '')
    if not text:
        return ''
    try:
        from app.agent.app_packs import creation_studio as cs

        for block in (getattr(cs, 'GENUI', ''), getattr(cs, 'ASK_CHOICE', '')):
            if block and block in text:
                text = text.replace(block, '')
    except Exception:
        pass
    return text


def _prompt(base, task, depth, read_only=False):
    cleaned = _strip_ui_policies(base)
    extra = (
        '\n【子任务】你是一个独立子智能体，只负责下面这一件事，完成后直接给出可用的纯文本结果，不要向用户提问，不要输出交互组件标签。'
        '\n不要重新规划父任务，也不要处理这件事之外的内容。'
    )
    if read_only:
        extra += '\n当前为只读并发模式：禁止改写磁盘或媒体资产，请直接返回完整、可直接落盘的草稿或审核结论，由父智能体统一写入。'
    if depth + 1 >= MAX_DEPTH:
        extra += '\n你不能再派出子智能体，需要拆分的部分自己顺序完成。'
    return cleaned + extra


def build_tools(
    *,
    project,
    parent_run_id,
    model,
    tools,
    system_prompt,
    depth=0,
    create_agent,
    timeout=DEFAULT_TIMEOUT,
    model_factory=None,
    publish=None,
):
    """生成 spawn_subagent / run_parallel_subagents；到深度上限时返回空列表。"""
    if depth >= MAX_DEPTH:
        return []
    usable = _filter_tools(tools, read_only=False)

    def fresh_model():
        # 并行时每个子 run 要自己的模型实例：同一个实例被多个协程同时用，
        # 请求级状态（思考强度、重试计数）会互相污染。
        factory = model_factory or (lambda: model)
        try:
            return factory()
        except Exception:
            return model

    @tool
    async def spawn_subagent(
        task: str, label: str = '', read_only: bool = False, expect_sections: list[str] = []
    ) -> dict:
        """把一个边界清晰的独立子任务交给子智能体完成。

        适合：批量处理同一类文件、多个互不依赖的分析、需要长时间跑又不该占住
        主对话的活儿。任务是独立的一轮，子智能体看不到本轮对话历史，所以 task
        里要写全必要背景。read_only=True 时以只读模式运行；expect_sections 可选，
        用于提醒检查输出是否包含关键小节。返回子任务的结论与 run_id；细节去 run_id 查。
        """
        parent_ctx = runtime.current.get()
        title = label or task[:40]
        _emit_progress(
            parent_ctx,
            publish,
            {
                'type': 'subagent_progress',
                'label': title,
                'total': 1,
                'done': 0,
                'succeeded': 0,
                'failed': 0,
                'current': title,
                'status': 'running',
                'time': int(time.time() * 1000),
            },
        )
        outcome = await execute(
            project=project,
            parent_run_id=parent_run_id,
            task=task,
            model=fresh_model(),
            tools=usable,
            system_prompt=system_prompt,
            label=label,
            depth=depth + 1,
            timeout=timeout,
            create_agent=create_agent,
            read_only=bool(read_only),
            expect_sections=expect_sections,
        )
        ok = bool(outcome.get('ok'))
        _emit_progress(
            parent_ctx,
            publish,
            {
                'type': 'subagent_progress',
                'label': title,
                'total': 1,
                'done': 1,
                'succeeded': 1 if ok else 0,
                'failed': 0 if ok else 1,
                'current': title,
                'status': 'completed' if ok else 'failed',
                'sub_run_id': outcome.get('run_id') or '',
                'time': int(time.time() * 1000),
            },
        )
        return outcome

    @tool
    async def run_parallel_subagents(
        tasks: list, label: str = '', read_only: bool = True, expect_sections: list[str] = []
    ) -> dict:
        """把多个互不依赖的子任务同时交给多个子智能体并行完成。

        tasks 是字符串数组，每项是一条完整、自包含的任务说明（子智能体看不到
        本轮对话）。一次最多 6 个。默认 read_only=True（只读并发，返回结论由父智能体
        统一落盘，避免并发写冲突与 catalog 409）；确需并行写入时才显式传 read_only=False。
        expect_sections 可选，用于软检查每项产出是否包含必需章节。某一项失败不影响其它项。
        """
        items = [str(item).strip() for item in (tasks or []) if str(item).strip()]
        if not items:
            return {'ok': False, 'error': 'tasks 不能为空'}
        if len(items) > PARALLEL_LIMIT:
            items = items[:PARALLEL_LIMIT]
        parent_ctx = runtime.current.get()
        total = len(items)
        group_label = str(label or '').strip()
        state = {'done': 0, 'succeeded': 0, 'failed': 0}
        _emit_progress(
            parent_ctx,
            publish,
            {
                'type': 'subagent_progress',
                'label': group_label or '并行子任务',
                'total': total,
                'done': 0,
                'succeeded': 0,
                'failed': 0,
                'current': '',
                'status': 'running',
                'time': int(time.time() * 1000),
            },
        )

        async def _run_one(index, task):
            item_label = (group_label + ' ' + str(index + 1)).strip()
            try:
                outcome = await execute(
                    project=project,
                    parent_run_id=parent_run_id,
                    task=task,
                    model=fresh_model(),
                    tools=usable,
                    system_prompt=system_prompt,
                    label=item_label,
                    depth=depth + 1,
                    timeout=timeout,
                    create_agent=create_agent,
                    read_only=bool(read_only),
                    expect_sections=expect_sections,
                )
            except BaseException as exc:
                state['done'] += 1
                state['failed'] += 1
                _emit_progress(
                    parent_ctx,
                    publish,
                    {
                        'type': 'subagent_progress',
                        'label': group_label or '并行子任务',
                        'total': total,
                        'done': state['done'],
                        'succeeded': state['succeeded'],
                        'failed': state['failed'],
                        'current': item_label,
                        'status': 'failed',
                        'time': int(time.time() * 1000),
                    },
                )
                return exc
            ok = bool(outcome.get('ok'))
            state['done'] += 1
            if ok:
                state['succeeded'] += 1
            else:
                state['failed'] += 1
            _emit_progress(
                parent_ctx,
                publish,
                {
                    'type': 'subagent_progress',
                    'label': group_label or '并行子任务',
                    'total': total,
                    'done': state['done'],
                    'succeeded': state['succeeded'],
                    'failed': state['failed'],
                    'current': item_label,
                    'status': 'completed' if ok else 'failed',
                    'sub_run_id': outcome.get('run_id') or '',
                    'time': int(time.time() * 1000),
                },
            )
            return outcome

        runs = await asyncio.gather(
            *[_run_one(index, task) for index, task in enumerate(items)], return_exceptions=True
        )
        results = []
        for task, outcome in zip(items, runs):
            if isinstance(outcome, BaseException):
                results.append({'ok': False, 'task': task, 'error': type(outcome).__name__ + ': ' + str(outcome)})
            else:
                row = {
                    'ok': outcome.get('ok', False),
                    'task': task,
                    'run_id': outcome.get('run_id'),
                    'summary': outcome.get('summary'),
                    'error': outcome.get('error', ''),
                    'duration_ms': outcome.get('duration_ms'),
                }
                if outcome.get('missing_sections'):
                    row['missing_sections'] = outcome['missing_sections']
                results.append(row)
        return {
            'ok': any(item['ok'] for item in results),
            'count': len(results),
            'succeeded': sum(1 for item in results if item['ok']),
            'read_only': bool(read_only),
            'items': results,
            'note': '每个子任务的完整轨迹在 /agent/executions/<run_id>，这里只给结论。',
        }

    return [spawn_subagent, run_parallel_subagents]
