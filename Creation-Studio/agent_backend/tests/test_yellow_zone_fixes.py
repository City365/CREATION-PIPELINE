"""黄区优化回归测试：只读工具并发、写盘工具串行、上游 400 超限自动压缩重试。"""

import asyncio
import time
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from app.agent.runtime import runtime
from app.agent.runtime.tool_gateway import ToolGateway
from app.persistence import engine as _db_engine
from app.persistence import harness_runs as run_store


@pytest.fixture()
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(_db_engine, 'DB', tmp_path / 'yellow.db')
    item, _ = run_store.claim('p', 's', 'r1', 'h')
    c = runtime.Runtime('p', item)
    c.receipt = {}
    return c


def test_tool_gateway_runs_readonly_tools_concurrently(ctx):
    @tool
    def read_file(path: str) -> dict:
        """Read file stub."""
        return {'ok': True, 'path': path}

    gateway = ToolGateway(ctx, [read_file])
    active = 0
    peak = 0

    async def handler(req):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.25)
        active -= 1
        return ToolMessage(content='{"ok": true}', tool_call_id=req.tool_call['id'], name='read_file')

    async def run():
        started = time.monotonic()
        reqs = [
            SimpleNamespace(
                tool_call={'name': 'read_file', 'args': {'path': f'f{i}.md'}, 'id': f'c{i}'}, tool=read_file
            )
            for i in range(3)
        ]
        results = await asyncio.gather(*(gateway.awrap_tool_call(r, handler) for r in reqs))
        return time.monotonic() - started, results

    elapsed, results = asyncio.run(run())
    assert len(results) == 3
    assert peak == 3, f'3 个只读工具应当同时并发执行，实际 peak={peak}'
    assert elapsed < 0.65, f'3 个 0.25s 只读调用并发耗时应远小于串行 0.75s+，实际 {elapsed:.3f}s'
    assert ctx.budget.tools == 3


def test_tool_gateway_keeps_write_tools_strictly_serialized(ctx):
    @tool
    def write_file(path: str, content: str) -> dict:
        """Write file stub."""
        return {'ok': True, 'path': path}

    gateway = ToolGateway(ctx, [write_file])
    active = 0
    peak = 0

    async def handler(req):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.08)
        active -= 1
        return ToolMessage(content='{"ok": true}', tool_call_id=req.tool_call['id'], name='write_file')

    async def run():
        reqs = [
            SimpleNamespace(
                tool_call={'name': 'write_file', 'args': {'path': f'w{i}.md', 'content': 'x'}, 'id': f'w{i}'},
                tool=write_file,
            )
            for i in range(2)
        ]
        return await asyncio.gather(*(gateway.awrap_tool_call(r, handler) for r in reqs))

    results = asyncio.run(run())
    assert len(results) == 2
    assert peak == 1, f'写盘工具必须严格串行，不能重叠执行（peak={peak}）'


def test_upstream_400_overflow_auto_compacts_and_retries_once(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from langchain_core.messages import AIMessage

    from app import main

    monkeypatch.setattr(_db_engine, 'DB', tmp_path / 'overflow.db')
    main.locks.clear()
    main.LIVE_RUNS.clear()
    main.RUN_EVENTS.clear()
    main.RUN_ENDED.clear()
    monkeypatch.setattr(main, 'supports_tools', lambda provider, cfg: True)

    class FakeModel:
        async def ainvoke(self, request):
            return AIMessage(
                content='压缩摘要：保留了前两轮目标与设定。',
                usage_metadata={'input_tokens': 20, 'output_tokens': 12, 'total_tokens': 32},
            )

    class BadRequestError(Exception):
        status_code = 400

    seen_histories = []

    class OverflowOnceGraph:
        async def astream(self, payload, **kwargs):
            seen_histories.append(list(payload['messages']))
            if len(seen_histories) == 1:
                raise BadRequestError('maximum context length exceeded: too many tokens')
            yield SimpleNamespace(content='压缩后已顺利完成回复。'), {}

    monkeypatch.setattr(main, 'resolve_model', lambda sel=None, eff=None: ('deepseek', {'model': 'deepseek-chat'}))
    monkeypatch.setattr(main, 'create_chat_model', lambda *a, **kw: FakeModel())
    monkeypatch.setattr(main, 'create_agent', lambda **kw: OverflowOnceGraph())

    client = TestClient(main.app)
    headers = {'X-Project-Id': 'overflow-test'}
    prior = [
        {'id': 'u1', 'role': 'user', 'text': '历史消息一：' + ('很长的设定内容' * 200)},
        {'id': 'a1', 'role': 'assistant', 'text': '历史回复一：' + ('很长的分析内容' * 200)},
    ]
    client.put(
        '/agent/sessions/s1', headers=headers, json={'id': 's1', 'title': 'overflow', 'updated': 1, 'messages': prior}
    )
    res = client.post('/agent/chat', headers=headers, json={'session_id': 's1', 'text': '请继续下一集'})
    assert res.status_code == 200
    assert '压缩后已顺利完成回复。' in res.text
    assert len(seen_histories) == 2
    assert len(seen_histories[0]) == 3
    assert len(seen_histories[1]) == 2
    assert '历史压缩摘要' in seen_histories[1][0]['content']
    run = client.get('/agent/runs/' + res.headers['x-agent-run-id'], headers=headers).json()
    assert run['status'] == 'succeeded'
    assert run['execution']['context']['overflow_auto_compacted'] is True


def test_gate_lock_emits_single_decision_card_under_concurrent_budget_hit(ctx):
    @tool
    def read_file(path: str) -> dict:
        """Read file stub."""
        return {'ok': True, 'path': path}

    ctx.budget.limits['tool_calls'] = 1
    ctx.round = 1
    ctx.round_limit = 1
    gateway = ToolGateway(ctx, [read_file])
    emitted_cards = []
    orig_emit = ctx.emit

    def spy_emit(ev):
        if ev.get('type') == 'budget_decision':
            emitted_cards.append(ev)
        orig_emit(ev)

    ctx.emit = spy_emit

    async def handler(req):
        await asyncio.sleep(0.05)
        return ToolMessage(content='{"ok": true}', tool_call_id=req.tool_call['id'], name='read_file')

    async def run():
        reqs = [
            SimpleNamespace(
                tool_call={'name': 'read_file', 'args': {'path': f'f{i}.md'}, 'id': f'c{i}'}, tool=read_file
            )
            for i in range(3)
        ]
        tasks = [asyncio.create_task(gateway.awrap_tool_call(r, handler)) for r in reqs]
        for _ in range(80):
            await asyncio.sleep(0.02)
            if ctx.paused:
                break
        assert ctx.paused is True
        assert len(emitted_cards) == 1, f'并发撞额度只能发 1 张决策卡，实际 {len(emitted_cards)}'
        # 用户选择放宽：注意这里 tool_calls 到顶且 round_limit==1 会问 rounds 或 tool_calls；
        # 无论哪种，把 tool_calls 直接放大并决断 extend，验证另外两路继续走完且不再重复弹卡
        ctx.budget.limits['tool_calls'] = 10
        ctx.decide('extend')
        return await asyncio.gather(*tasks, return_exceptions=True)

    outcomes = asyncio.run(run())
    assert len(emitted_cards) == 1
    assert any(isinstance(o, ToolMessage) for o in outcomes)
