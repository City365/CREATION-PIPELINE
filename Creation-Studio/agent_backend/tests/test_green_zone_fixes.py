"""绿区五项修复的回归测试：edit_file/按行读、POLL 豁免、partial 上下文保留、子代理继承模型与净化提示、免前置 read_permission。"""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app import main
from app.agent.app_packs import creation_studio as cs
from app.agent.permissions import policy as perms
from app.agent.prompts import chat_policy
from app.agent.runtime import context, registry, runtime
from app.agent.runtime.budget import BudgetLedger
from app.agent.subagents import runner as subagent
from app.agent.tools.fs_tools import build_local_tools
from app.persistence import engine as _db_engine
from app.persistence import harness_runs as run_store


def _invoke(tools, name, **kwargs):
    res = tools[name].invoke(kwargs)
    return res if isinstance(res, dict) else json.loads(getattr(res, 'content', '{}'))


@pytest.fixture()
def fs_env(tmp_path, monkeypatch):
    project = tmp_path / 'project'
    workspace = tmp_path / 'workspace'
    project.mkdir()
    workspace.mkdir()
    monkeypatch.setenv('WMD_AGENT_WORKSPACE_ROOTS', os.pathsep.join([str(project), str(workspace)]))
    monkeypatch.setattr(perms, 'AGENT_WORKSPACE', workspace)
    monkeypatch.setattr(perms, 'TRASH_ROOT', workspace / '_trash')
    monkeypatch.setattr(perms, 'COMMAND_LOG', workspace / 'commands.log')
    return project, workspace


def test_read_file_line_range_and_edit_file(fs_env):
    project, _ = fs_env
    sample = project / 'script.md'
    sample.write_text('第1行：开场\n第2行：人物出场\n第3行：对白A\n第4行：对白B\n第5行：收尾\n', encoding='utf-8')
    tools = {t.name: t for t in build_local_tools(project='', session_id='t', mode='workspace')}
    assert registry.is_capable('edit_file') and registry.risk_of('edit_file') == 'fs_write'

    # 按行号区间读取
    r = _invoke(tools, 'read_file', path=str(sample), start_line=2, end_line=4)
    assert r['ok'] is True
    assert r['total_lines'] == 5
    assert r['start_line'] == 2 and r['end_line'] == 4 and r['next_line'] == 5
    assert '第2行：人物出场' in r['content'] and '第4行：对白B' in r['content']
    assert '第1行' not in r['content'] and '第5行' not in r['content']

    # 局部替换（唯一匹配 + 自动备份）
    edited = _invoke(tools, 'edit_file', path=str(sample), target='第3行：对白A', replacement='第3行：对白A（改稿）')
    assert edited['ok'] is True and edited['replacements'] == 1 and edited['backup']
    assert Path(edited['backup']).exists()
    content = sample.read_text(encoding='utf-8')
    assert '第3行：对白A（改稿）' in content and '第1行：开场' in content and '第5行：收尾' in content

    # 未匹配报错
    miss = _invoke(tools, 'edit_file', path=str(sample), target='不存在的台词', replacement='x')
    assert miss['ok'] is False and '未在文件中找到' in miss['error']

    # 多处匹配默认拒绝，传 replace_all=True 全部替换
    dup = project / 'dup.txt'
    dup.write_text('foo\nbar\nfoo\n', encoding='utf-8')
    ambiguous = _invoke(tools, 'edit_file', path=str(dup), target='foo', replacement='baz')
    assert ambiguous['ok'] is False and '2 处' in ambiguous['error']
    all_done = _invoke(tools, 'edit_file', path=str(dup), target='foo', replacement='baz', replace_all=True)
    assert all_done['ok'] is True and all_done['replacements'] == 2
    assert dup.read_text(encoding='utf-8') == 'baz\nbar\nbaz\n'

    # 只读模式拒绝编辑
    ro_tools = {t.name: t for t in build_local_tools(project='', session_id='t', mode='readonly')}
    assert _invoke(ro_tools, 'edit_file', path=str(sample), target='第1行', replacement='x')['ok'] is False


def test_budget_allows_polling_tools_past_repeat_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(_db_engine, 'DB', tmp_path / 'poll.db')
    item, _ = run_store.claim('p', 's', 'r1', 'h')
    ctx = runtime.Runtime('p', item)
    ctx.receipt = {}
    ledger = BudgetLedger(ctx, model_calls=10, tool_calls=10)

    # 轮询类工具同参数调用 5 次不应被 repeated_tool_calls_exceeded 掐死
    for _ in range(5):
        ledger.begin_tool('check_video_job', {'job_id': 'job-1'})
    assert ledger.tools == 5 and ctx.reason is None

    # 非轮询类工具同参数第 4 次依然被拦
    for _ in range(3):
        ledger.begin_tool('read_analysis_guidance', {'topic': 'script'})
    with pytest.raises(runtime.RunStopped) as exc:
        ledger.begin_tool('read_analysis_guidance', {'topic': 'script'})
    assert exc.value.reason == 'repeated_tool_calls_exceeded'


def test_partial_status_reply_is_not_truncated_as_failure():
    body = '这是完整生成的剧本分析结论，内容非常详尽。' * 40
    partial_msg = {
        'id': 'm1',
        'role': 'assistant',
        'text': body,
        'execution': {'status': 'partial', 'output_limited': True},
    }
    out = context.message_content(partial_msg)
    assert body in out
    assert '其余输出不入上下文' not in out

    # 真正失败或取消的消息依然折叠截断
    failed_msg = {'id': 'm2', 'role': 'assistant', 'text': '半截输出' * 300, 'execution': {'status': 'failed'}}
    failed_out = context.message_content(failed_msg)
    assert '其余输出不入上下文' in failed_out and len(failed_out) < 900


def test_subagent_strips_ui_policies_ask_choice_and_inherits_parent_model(tmp_path, monkeypatch):
    monkeypatch.setattr(_db_engine, 'DB', tmp_path / 'sub_fix.db')
    main.locks.clear()
    main.LIVE_RUNS.clear()
    main.RUN_EVENTS.clear()
    main.RUN_ENDED.clear()
    monkeypatch.setattr(main, 'supports_tools', lambda provider, cfg: True)

    # 1) 验证 _prompt 去掉了 GENUI / ASK_CHOICE 且工具里去掉了 ask_choice
    full_prompt = chat_policy.system_prompt()
    assert cs.GENUI in full_prompt and cs.ASK_CHOICE in full_prompt
    captured = {}

    class DummyGraph:
        async def ainvoke(self, payload):
            return {'messages': [AIMessage(content='完成')]}

    def fake_tool(name):
        from langchain_core.tools import tool as make

        def fn():
            """stub"""
            return {}

        fn.__name__ = name
        return make(fn)

    asyncio.run(
        subagent.execute(
            project='p',
            parent_run_id='r0',
            task='分析第1集',
            model=object(),
            tools=[fake_tool('read_file'), fake_tool('ask_choice')],
            system_prompt=full_prompt,
            create_agent=lambda **kw: (captured.update(kw), DummyGraph())[1],
        )
    )
    assert 'ask_choice' not in [t.name for t in captured['tools']]
    assert cs.GENUI not in captured['system_prompt']
    assert cs.ASK_CHOICE not in captured['system_prompt']

    # 2) 验证从 main._chat 挂载的 subagent 会继承 req.model_id / req.reasoning_effort
    model_calls = []

    def fake_create_model(selection=None, effort=None):
        model_calls.append((selection, effort))
        return SimpleNamespace(model='custom-m')

    monkeypatch.setattr(main, 'resolve_model', lambda sel=None, eff=None: ('custom', {'model': 'custom-m'}))
    monkeypatch.setattr(main, 'create_chat_model', fake_create_model)

    parent_tools = {}

    class ParentGraph:
        async def astream(self, payload, **kwargs):
            yield SimpleNamespace(content='收到'), {}

    def fake_create_agent(**kwargs):
        if 'spawn_subagent' in [t.name for t in (kwargs.get('tools') or [])]:
            for t in kwargs['tools']:
                parent_tools[t.name] = t
            return ParentGraph()
        return DummyGraph()

    monkeypatch.setattr(main, 'create_agent', fake_create_agent)

    client = TestClient(main.app)
    headers = {'X-Project-Id': 'sub-model-inherit'}
    client.put('/agent/sessions/s1', headers=headers, json={'id': 's1', 'title': 't', 'updated': 1, 'messages': []})
    res = client.post(
        '/agent/chat',
        headers=headers,
        json={'session_id': 's1', 'text': '你好', 'model_id': 'custom:custom-m', 'reasoning_effort': 'low'},
    )
    assert res.status_code == 200
    assert model_calls == [('custom:custom-m', 'low')]

    # 触发子代理，确认重新创建模型时带上了父请求的 model_id 和 reasoning_effort
    sub_res = asyncio.run(parent_tools['spawn_subagent'].ainvoke({'task': '检查设定'}))
    assert sub_res['ok'] is True
    assert model_calls[-1] == ('custom:custom-m', 'low')


def test_permission_prompt_does_not_force_read_permission_precall():
    prompt = chat_policy.system_prompt(
        permission={'mode': 'workspace', 'label': '工作区权限', 'hint': '仅工作区', 'roots': ['D:/work']}
    )
    assert '先调用 read_permission' not in prompt
    assert '无需额外查询 read_permission' in prompt
    assert 'edit_file' in prompt
    tools = {t.name: t for t in build_local_tools(project='', session_id='t', mode='workspace')}
    assert '先调用它' not in (tools['read_permission'].description or '')
