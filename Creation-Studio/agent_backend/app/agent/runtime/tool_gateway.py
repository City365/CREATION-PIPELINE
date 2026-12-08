"""Only tools frozen into this run may execute; plugin CRUD grants no authority."""

import asyncio
import hashlib
import json

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

from app.agent.tools.tool_policy import KEEP_HISTORY, is_cacheable, is_loop, loop_reason
from app.core import identity
from app.core.logging import get_logger
from app.persistence import harness_runs as run_store

from . import recovery, registry
from .runtime import BudgetPaused, PermissionPaused, RunStopped

logger = get_logger(__name__)

ALLOWED = set(registry.CAPABILITIES)
# 这些 read_or_plan 工具会修改会话计划或跨轮目标状态，仍按串行执行避免竞态；
# 其余纯只读观察工具（read_file/list_dir/search_workspace_documents/web_search/check_video_job 等）允许并发执行。
SERIAL_PLAN_TOOLS = {'create_task_plan', 'record_step_result', 'set_goal', 'add_goal_progress', 'complete_goal'}


async def begin_tool_call(ctx, name, args):
    """工具调用名额：用完先换轮接着做，轮次也用完才问用户。"""
    while True:
        try:
            ctx.budget.begin_tool(name, args)
            return
        except BudgetPaused as pause:
            await ctx.on_budget_pause(pause)


class ToolGateway(AgentMiddleware):
    def __init__(self, ctx, tools):
        self.ctx = ctx
        self.registry = {t.name: t for t in tools}
        self.serial = asyncio.Lock()  # 写盘/命令/生成/计划变更类工具的执行串行锁（锁序：serial -> gate_lock）
        self.gate_lock = (
            asyncio.Lock()
        )  # 三段式门禁/记账锁：包住前置校验与 begin_tool_call（防并发 BudgetPaused 竞态），不跨只读 handler
        self.state_lock = self.gate_lock
        self.write_cache = {}
        self.read_timeout = 20
        self.write_timeout = 45
        # 循环检测：只有 write 类参与，和 legacy 的 ToolGuard 同一套语义
        self.recent = []
        self.loop_blocks = []
        if not all(registry.is_capable(name) for name in self.registry):
            raise ValueError('Unregistered runtime capability')
        manifest = [{'name': t.name, 'schema': t.args_schema.model_json_schema()} for t in tools]
        self.manifest_hash = hashlib.sha256(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        ctx.receipt['tool_manifest_hash'] = self.manifest_hash

    def _is_concurrent_read(self, name, risk, write, cacheable):
        return risk == 'read_or_plan' and not write and not cacheable and name not in SERIAL_PLAN_TOOLS

    async def _run_concurrent_read(self, request, handler, name, args, cid, risk):
        ctx = self.ctx
        # 阶段 1：前置门禁（串行）——含权限校验、预算名额与 BudgetPaused 决策挂起，避免并发读撞额度时重复发决策卡
        async with self.gate_lock:
            ctx.check()
            await identity.authorize(ctx.project, getattr(ctx, 'authorization', None))
            registry.verify(ctx, args.get('topic') if name == 'read_analysis_guidance' else None)
            await begin_tool_call(ctx, name, args)
            try:
                self.registry[name].args_schema.model_validate(args)
            except Exception as exc:
                logger.warning('Tool argument validation failed tool=%s err=%s', name, exc)
                ctx.budget.tool_failures += 1
                ctx.budget.publish()
                ctx.receipt.setdefault('tool_errors', {})[name] = 'invalid_arguments'
                return ToolMessage(
                    content=json.dumps({'ok': False, 'error': '工具参数不符合声明结构'}),
                    tool_call_id=cid,
                    name=name,
                    status='error',
                )
            call_key = cid + ':' + str(ctx.budget.tools)
            recovery.tool_state(ctx, call_key, name, False, 'running')
            run_store.update(ctx.project, ctx.run_id, phase='tool', budget=ctx.budget.publish())
            run_store.append_event(
                ctx.project,
                ctx.run_id,
                {
                    'type': 'tool_started',
                    'tool_call_id': cid,
                    'tool_name': name,
                    'arguments_hash': hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest(),
                    'risk': risk,
                },
            )
        # 阶段 2：执行段（释放 gate_lock，允许只读工具并发执行）
        try:
            timeout = registry.tool_timeout(name, args, self.read_timeout)
            result = await ctx.guarded(asyncio.wait_for(handler(request), timeout=timeout))
            content = getattr(result, 'content', '')
            failed = getattr(result, 'status', 'success') == 'error'
            if isinstance(content, str):
                try:
                    failed = failed or json.loads(content).get('ok') is False
                except (ValueError, AttributeError):
                    pass
                if len(content) > 32000:
                    from app.agent.tools import spill

                    result = result.model_copy(
                        update={'content': spill.write(content, project=ctx.project, run_id=ctx.run_id, tool=name)}
                    )
            # 阶段 3：后置记账（串行）
            async with self.gate_lock:
                if failed:
                    ctx.budget.tool_failures += 1
                    ctx.receipt.setdefault('tool_errors', {})[name] = 'tool_failed'
                else:
                    ctx.receipt.setdefault('tool_errors', {}).pop(name, None)
                recovery.tool_state(ctx, call_key, name, False, 'failed' if failed else 'succeeded')
                if not failed:
                    recovery.save(ctx)
                run_store.append_event(
                    ctx.project,
                    ctx.run_id,
                    {'type': 'tool_finished', 'tool_call_id': cid, 'tool_name': name, 'ok': not failed},
                )
            return result
        except asyncio.TimeoutError:
            async with self.gate_lock:
                recovery.tool_state(ctx, call_key, name, False, 'failed')
                ctx.reason = 'tool_timeout_exceeded'
            raise RunStopped(ctx.reason)
        except (asyncio.CancelledError, RunStopped):
            async with self.gate_lock:
                recovery.tool_state(ctx, call_key, name, False, 'failed')
            raise
        finally:
            async with self.gate_lock:
                ctx.budget.publish()
                run_store.update(ctx.project, ctx.run_id, budget=ctx.budget.publish())

    async def awrap_tool_call(self, request, handler):
        ctx = self.ctx
        call = request.tool_call
        name = call['name']
        args = call.get('args', {})
        cid = call.get('id', '')
        if name not in self.registry or request.tool is not self.registry[name]:
            async with self.serial:
                async with self.gate_lock:
                    ctx.check()
                    await identity.authorize(ctx.project, getattr(ctx, 'authorization', None))
                    ctx.reason = 'tool_not_allowed'
                    raise RunStopped(ctx.reason)
        risk = registry.risk_of(name)
        write = risk in ('workspace_write', 'media_write', 'fs_write', 'shell')
        cacheable = is_cacheable(name)
        if self._is_concurrent_read(name, risk, write, cacheable):
            return await self._run_concurrent_read(request, handler, name, args, cid, risk)
        async with self.serial:
            async with self.gate_lock:
                ctx.check()
                await identity.authorize(ctx.project, getattr(ctx, 'authorization', None))
                registry.verify(ctx, args.get('topic') if name == 'read_analysis_guidance' else None)
                await begin_tool_call(ctx, name, args)
                # Reject before the handler, preserving the tool's authoritative Pydantic schema.
                try:
                    self.registry[name].args_schema.model_validate(args)
                except Exception:
                    ctx.budget.tool_failures += 1
                    ctx.budget.publish()
                    ctx.receipt.setdefault('tool_errors', {})[name] = 'invalid_arguments'
                    return ToolMessage(
                        content=json.dumps({'ok': False, 'error': '工具参数不符合声明结构'}),
                        tool_call_id=cid,
                        name=name,
                        status='error',
                    )
                if (
                    name == 'create_task_plan'
                    and (getattr(ctx, 'resume_checkpoint', None) or getattr(ctx, 'carry_plan', None))
                    and ctx.receipt.get('plan')
                ):
                    run_store.append_event(
                        ctx.project, ctx.run_id, {'type': 'tool_reused', 'tool_call_id': cid, 'tool_name': name}
                    )
                    return ToolMessage(
                        content=json.dumps(
                            {
                                'ok': True,
                                'reused': True,
                                'plan': ctx.receipt['plan'],
                                'note': '沿用已有计划，请沿用原步骤编号，不重建计划',
                            },
                            ensure_ascii=False,
                        ),
                        tool_call_id=cid,
                        name=name,
                    )
                fingerprint = hashlib.sha256(json.dumps([name, args], sort_keys=True).encode()).hexdigest()
                # 只有 cacheable 类才复用旧结果。run_command / write_file 这类每次都真执行——
                # 改完脚本重跑同一条命令必须真的跑，不能拿上一次的输出冒充。
                if cacheable and fingerprint in self.write_cache:
                    run_store.append_event(
                        ctx.project, ctx.run_id, {'type': 'tool_reused', 'tool_call_id': cid, 'tool_name': name}
                    )
                    return self.write_cache[fingerprint].model_copy(update={'tool_call_id': cid})
                if write and not cacheable:
                    self.recent.append((name, fingerprint))
                    if len(self.recent) > KEEP_HISTORY * 5:
                        self.recent = self.recent[-KEEP_HISTORY * 5 :]
                    if is_loop(self.recent, name, fingerprint):
                        reason = loop_reason(name)
                        self.loop_blocks.append({'tool': name, 'reason': reason})
                        ctx.receipt['loop_guard'] = {'blocks': len(self.loop_blocks), 'blocked': self.loop_blocks[:5]}
                        run_store.append_event(
                            ctx.project,
                            ctx.run_id,
                            {'type': 'tool_blocked', 'tool_call_id': cid, 'tool_name': name, 'reason': 'loop'},
                        )
                        return ToolMessage(
                            content=json.dumps({'ok': False, 'error': reason}, ensure_ascii=False),
                            tool_call_id=cid,
                            name=name,
                            status='error',
                        )
                if write and getattr(ctx, 'resume_checkpoint', None):
                    ctx.reason = 'resume_write_blocked'
                    raise RunStopped(ctx.reason)
                call_key = cid + ':' + str(ctx.budget.tools)
                recovery.tool_state(ctx, call_key, name, write, 'running')
                run_store.update(ctx.project, ctx.run_id, phase='tool', budget=ctx.budget.publish())
                run_store.append_event(
                    ctx.project,
                    ctx.run_id,
                    {
                        'type': 'tool_started',
                        'tool_call_id': cid,
                        'tool_name': name,
                        'arguments_hash': hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest(),
                        'risk': risk,
                    },
                )
            try:
                timeout = registry.tool_timeout(name, args, self.write_timeout if write else self.read_timeout)
                try:
                    result = await ctx.guarded(asyncio.wait_for(handler(request), timeout=timeout))
                except PermissionPaused as perm_exc:
                    approval = await ctx.request_command_approval(
                        perm_exc.command, cwd=perm_exc.cwd, prefix=perm_exc.prefix
                    )
                    if not approval.get('approved'):
                        result = ToolMessage(
                            content=json.dumps(
                                {'ok': False, 'blocked': True, 'error': '用户拒绝在工作区权限下执行该命令'},
                                ensure_ascii=False,
                            ),
                            tool_call_id=cid,
                            name=name,
                            status='error',
                        )
                    else:
                        if approval.get('action') == 'allow_once':
                            ctx.approve_command_once(perm_exc.command)
                        result = await ctx.guarded(asyncio.wait_for(handler(request), timeout=timeout))
                content = getattr(result, 'content', '')
                failed = getattr(result, 'status', 'success') == 'error'
                if isinstance(content, str):
                    try:
                        failed = failed or json.loads(content).get('ok') is False
                    except (ValueError, AttributeError):
                        pass
                    if len(content) > 32000:
                        # 和 legacy 一致：超长输出落盘回读，不再一截了之
                        from app.agent.tools import spill

                        result = result.model_copy(
                            update={'content': spill.write(content, project=ctx.project, run_id=ctx.run_id, tool=name)}
                        )
                async with self.gate_lock:
                    if failed:
                        ctx.budget.tool_failures += 1
                        ctx.receipt.setdefault('tool_errors', {})[name] = 'tool_failed'
                    else:
                        ctx.receipt.setdefault('tool_errors', {}).pop(name, None)
                    if not failed and cacheable:
                        self.write_cache[fingerprint] = result
                    recovery.tool_state(
                        ctx,
                        call_key,
                        name,
                        write,
                        'unknown' if write and failed else 'failed' if failed else 'succeeded',
                    )
                    if not failed:
                        recovery.save(ctx)
                    run_store.append_event(
                        ctx.project,
                        ctx.run_id,
                        {'type': 'tool_finished', 'tool_call_id': cid, 'tool_name': name, 'ok': not failed},
                    )
                return result
            except asyncio.TimeoutError:
                async with self.gate_lock:
                    recovery.tool_state(ctx, call_key, name, write, 'unknown' if write else 'failed')
                    ctx.reason = 'tool_timeout_exceeded'
                    if write:
                        ctx.receipt['side_effects'] = risk + '_may_complete_after_stop'
                raise RunStopped(ctx.reason)
            except (asyncio.CancelledError, RunStopped):
                async with self.gate_lock:
                    recovery.tool_state(ctx, call_key, name, write, 'unknown' if write else 'failed')
                    if write:
                        ctx.receipt['side_effects'] = risk + '_may_complete_after_stop'
                raise
            finally:
                async with self.gate_lock:
                    ctx.budget.publish()
                    run_store.update(ctx.project, ctx.run_id, budget=ctx.budget.publish())
