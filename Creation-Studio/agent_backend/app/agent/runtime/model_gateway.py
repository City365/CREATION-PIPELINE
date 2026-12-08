"""LangChain model boundary: one physical attempt per logical call, no hidden retries.

额度到顶不在这里终止：`begin_model` 抛 `BudgetPaused`，这一层挂起等用户决定。
挂起期间消息、工具结果、计划全在内存里原样保留，用户点「继续」就从同一个位置
发这次请求——这正是「不立即结束任务循环」的落点。
"""

import time

from langchain.agents.middleware import AgentMiddleware

from app.core import identity
from app.core.logging import get_logger
from app.persistence import harness_runs as run_store

from . import context, registry
from .runtime import BudgetPaused

logger = get_logger(__name__)


async def begin_call(ctx):
    """拿一次模型调用的名额；到顶了先换轮（没人值守也能接着做），轮次用完才问用户。"""
    while True:
        try:
            return ctx.budget.begin_model()
        except BudgetPaused as pause:
            await ctx.on_budget_pause(pause)


class ModelGateway(AgentMiddleware):
    def __init__(self, ctx):
        self.ctx = ctx

    async def awrap_model_call(self, request, handler):
        ctx = self.ctx
        ledger = ctx.budget
        await identity.authorize(ctx.project, getattr(ctx, 'authorization', None))
        registry.verify(ctx)
        material = {
            'messages': [
                {
                    'role': getattr(m, 'type', ''),
                    'content': getattr(m, 'content', ''),
                    'tool_calls': getattr(m, 'tool_calls', []),
                }
                for m in getattr(request, 'messages', [])
            ],
            'system': str(getattr(request, 'system_message', '')),
        }
        # 上下文体积：超了同样先换轮（换轮会重投影上下文），轮次用完才交给用户决定。
        estimated = context.estimate(material)
        while estimated > context.input_budget() * float(getattr(ctx, 'input_budget_scale', 1.0)) * 0.9:
            await ctx.on_budget_pause(
                BudgetPaused(
                    'total_tokens',
                    'context_budget_exceeded',
                    {'estimated_bytes': estimated, 'budget_bytes': context.input_budget()},
                )
            )
        call_id = await begin_call(ctx)
        plan = (ctx.receipt or {}).get('plan')
        steps = (plan or {}).get('steps', [])
        if steps and not any(step.get('status') == 'running' for step in steps):
            pending = next((step for step in steps if step.get('status') == 'pending'), None)
            if pending:
                pending['status'] = 'running'
                run_store.append_event(ctx.project, ctx.run_id, {'type': 'process', 'plan': plan})
        run_store.update(ctx.project, ctx.run_id, phase='model', budget=ledger.publish())
        started = time.monotonic()
        run_store.append_event(
            ctx.project,
            ctx.run_id,
            {'type': 'model_started', 'model_call_id': call_id, 'timeout_seconds': getattr(ctx, 'model_timeout', None)},
        )
        # 逐请求上限：不扣已写掉的量。写上一步写满 24000，这一步照样能再拿 24000，
        # 所以「写完一份文件再写下一份」不会被累计额度掐断（对齐 DSH agents[].maxTokens）。
        per_request = ledger.per_request_output()
        configured = getattr(request.model, 'max_tokens', None) or per_request
        request = request.override(
            model_settings={**request.model_settings, 'max_tokens': min(configured, per_request)}
        )
        try:
            response = await ctx.guarded(handler(request))
            usage = None
            for msg in response.result:
                if getattr(msg, 'type', None) == 'ai' and getattr(msg, 'usage_metadata', None):
                    usage = msg.usage_metadata
                    break
            ledger.settle(call_id, usage)
            limited = bool(usage) and int(usage.get('output_tokens') or 0) >= per_request
            run_store.append_event(
                ctx.project,
                ctx.run_id,
                {
                    'type': 'model_finished',
                    'model_call_id': call_id,
                    'usage': usage,
                    'usage_available': usage is not None,
                    'output_limited': limited,
                    'output_limit': per_request,
                    'duration_ms': round((time.monotonic() - started) * 1000),
                },
            )
            return response
        except Exception as exc:
            timeout = 'Timeout' in type(exc).__name__
            if timeout and not ctx.reason:
                ctx.receipt['reason_code'] = 'model_response_timeout'
            duration_ms = round((time.monotonic() - started) * 1000)
            logger.warning(
                'Model call failed call_id=%s err=%s duration_ms=%s timeout=%s',
                call_id,
                type(exc).__name__,
                duration_ms,
                timeout,
            )
            run_store.append_event(
                ctx.project,
                ctx.run_id,
                {
                    'type': 'model_failed',
                    'model_call_id': call_id,
                    'error_type': type(exc).__name__,
                    'duration_ms': duration_ms,
                    'timeout_seconds': getattr(ctx, 'model_timeout', None),
                },
            )
            raise
        finally:
            ledger.publish()
            run_store.update(ctx.project, ctx.run_id, budget=ledger.publish())
