"""工作区权限下单条命令提权审批测试：仅本次允许 / 记住安全前缀 / 拒绝不杀主循环 / 高危硬阻断。"""

import asyncio
import json
import os
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage

from app.agent.permissions import policy as perms
from app.agent.runtime import runtime
from app.agent.runtime.tool_gateway import ToolGateway
from app.agent.tools.fs_tools import build_local_tools
from app.persistence import engine as _db_engine
from app.persistence import harness_runs as run_store


@pytest.fixture()
def env(tmp_path, monkeypatch):
    project = tmp_path / 'project'
    workspace = tmp_path / 'workspace'
    project.mkdir()
    workspace.mkdir()
    monkeypatch.setattr(_db_engine, 'DB', tmp_path / 'cmd.db')
    monkeypatch.setenv('AGENT_SETTINGS_PATH', str(tmp_path / 'agent_settings.json'))
    monkeypatch.setenv('WMD_AGENT_WORKSPACE_ROOTS', os.pathsep.join([str(project), str(workspace)]))
    monkeypatch.setattr(perms, 'AGENT_WORKSPACE', workspace)
    monkeypatch.setattr(perms, 'TRASH_ROOT', workspace / '_trash')
    monkeypatch.setattr(perms, 'COMMAND_LOG', workspace / 'commands.log')
    return project, workspace


def _make_ctx(sid='s1'):
    item, _ = run_store.claim('p1', sid, 'req-' + sid, 'h')
    ctx = runtime.Runtime('p1', item)
    ctx.receipt = {}
    return ctx


def test_command_prefix_and_allowlist_blocks_chained_commands(env):
    assert perms.command_prefix('printf "hi"') == 'printf'
    assert perms.command_prefix('printf "hi" && whoami') == ''
    assert perms.command_prefix('echo a | cat') == ''
    assert perms.command_prefix('echo a; ls') == ''

    perms.add_command_allowlist('printf')
    assert perms.is_command_allowed('printf "ok"') is True
    assert perms.is_command_allowed('printf "ok" && rm -rf x') is False


def test_workspace_command_approval_allow_once_prefix_and_deny(env):
    project, _ = env
    tools = build_local_tools(project='', session_id='s', mode='workspace')
    run_cmd = next(t for t in tools if t.name == 'run_command')

    async def call_via_gateway(ctx, command, action):
        gateway = ToolGateway(ctx, [run_cmd])
        req = SimpleNamespace(
            tool_call={'name': 'run_command', 'args': {'command': command, 'cwd': str(project)}, 'id': 'c1'},
            tool=run_cmd,
        )

        async def handler(r):
            out = run_cmd.invoke(r.tool_call['args'])
            return ToolMessage(content=json.dumps(out, ensure_ascii=False), tool_call_id='c1', name='run_command')

        token = runtime.current.set(ctx)
        try:
            task = asyncio.create_task(gateway.awrap_tool_call(req, handler))
            if action is not None:
                for _ in range(80):
                    await asyncio.sleep(0.02)
                    if ctx.paused:
                        break
                assert ctx.paused is True
                assert ctx.decision['kind'] == 'command_permission'
                ctx.decide(action)
            return await task
        finally:
            runtime.current.reset(token)
            ctx.finish()

    # 1) 仅本次允许：审批后真正执行
    ctx1 = _make_ctx('s1')
    res1 = asyncio.run(call_via_gateway(ctx1, 'printf "once-ok\\n"', 'allow_once'))
    payload1 = json.loads(res1.content)
    assert payload1['ok'] is True and 'once-ok' in payload1['output']

    # 2) 拒绝执行：返回错误 ToolMessage，但不触发 RunStopped 杀掉整轮
    ctx2 = _make_ctx('s2')
    res2 = asyncio.run(call_via_gateway(ctx2, 'printf "denied\\n"', 'deny'))
    payload2 = json.loads(res2.content)
    assert payload2['ok'] is False and payload2['blocked'] is True and '拒绝' in payload2['error']
    assert ctx2.reason is None

    # 3) 记住前缀：写入 allowlist，下次同类单条命令直接放行不再弹卡
    ctx3 = _make_ctx('s3')
    res3 = asyncio.run(call_via_gateway(ctx3, 'printf "remembered\\n"', 'allow_prefix'))
    assert json.loads(res3.content)['ok'] is True
    assert 'printf' in perms.command_allowlist()

    ctx4 = _make_ctx('s4')
    res4 = asyncio.run(call_via_gateway(ctx4, 'printf "auto-pass\\n"', None))
    assert ctx4.decision is None
    assert 'auto-pass' in json.loads(res4.content)['output']

    # 4) 高危命令绝不弹审批卡，直接硬阻断
    ctx5 = _make_ctx('s5')
    res5 = asyncio.run(call_via_gateway(ctx5, 'shutdown /s /t 0', None))
    payload5 = json.loads(res5.content)
    assert payload5['ok'] is False and payload5['blocked'] is True and ctx5.decision is None
