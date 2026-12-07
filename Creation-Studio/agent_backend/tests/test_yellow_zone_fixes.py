"""黄区优化回归测试：只读工具并发、写盘工具串行、上游 400 超限自动压缩重试。"""
import asyncio
import time
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from app import store
from app.harness import run_store, runtime
from app.harness.tool_gateway import ToolGateway


@pytest.fixture()
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'DB', tmp_path / 'yellow.db')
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
            SimpleNamespace(tool_call={'name': 'read_file', 'args': {'path': f'f{i}.md'}, 'id': f'c{i}'}, tool=read_file)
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
            SimpleNamespace(tool_call={'name': 'write_file', 'args': {'path': f'w{i}.md', 'content': 'x'}, 'id': f'w{i}'}, tool=write_file)
            for i in range(2)
        ]
        return await asyncio.gather(*(gateway.awrap_tool_call(r, handler) for r in reqs))

    results = asyncio.run(run())
    assert len(results) == 2
    assert peak == 1, f'写盘工具必须严格串行，不能重叠执行（peak={peak}）'
