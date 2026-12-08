"""Batch 3 测试：并行子代理只读默认、旁路 SSE 进度透传、expect_sections 软检查与 tool_detail 语义摘要。"""

import asyncio
from collections import deque

from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from app import main
from app.agent.runtime import runtime
from app.agent.subagents import runner as subagent


class _FakeParentCtx:
    def __init__(self):
        self.authorization = None
        self.skill_manifest = []
        self.active_skills = set()
        self.context_window = 200000
        self.outbox = deque()

    def check(self):
        return None

    def emit(self, event):
        self.outbox.append(event)


def _sample_tools():
    @tool
    def read_file(path: str) -> dict:
        """read"""
        return {'ok': True, 'path': path}

    @tool
    def find_files(pattern: str = '*') -> dict:
        """find"""
        return {'ok': True}

    @tool
    def studio_query(entity: str) -> dict:
        """query"""
        return {'ok': True}

    @tool
    def write_file(path: str, content: str) -> dict:
        """write"""
        return {'ok': True}

    @tool
    def edit_file(path: str, target: str, replacement: str) -> dict:
        """edit"""
        return {'ok': True}

    @tool
    def delete_file(path: str) -> dict:
        """delete"""
        return {'ok': True}

    @tool
    def update_shot_slot(shot: str, slot: str, source: str) -> dict:
        """update shot"""
        return {'ok': True}

    @tool
    def create_task_plan(goal: str, steps: list) -> dict:
        """plan"""
        return {'ok': True}

    return [read_file, find_files, studio_query, write_file, edit_file, delete_file, update_shot_slot, create_task_plan]


def test_parallel_subagents_default_readonly_and_outbox_progress(monkeypatch):
    seen_tool_names = []
    seen_prompts = []

    class _FakeGraph:
        def __init__(self, reply):
            self.reply = reply

        async def ainvoke(self, payload):
            await asyncio.sleep(0.01)
            return {'messages': [AIMessage(content=self.reply)]}

    def fake_create_agent(*, model, tools, middleware, system_prompt):
        seen_tool_names.append(sorted(t.name for t in tools))
        seen_prompts.append(system_prompt)
        return _FakeGraph('## 分镜表\n镜头 1\n')

    monkeypatch.setattr(subagent.store, 'save_run', lambda *a, **kw: None)
    parent_ctx = _FakeParentCtx()
    token = runtime.current.set(parent_ctx)
    try:
        tools = subagent.build_tools(
            project='proj-b3',
            parent_run_id='run-parent',
            model=object(),
            tools=_sample_tools(),
            system_prompt='base prompt',
            depth=0,
            create_agent=fake_create_agent,
        )
        parallel = next(t for t in tools if t.name == 'run_parallel_subagents')
        res = asyncio.run(
            parallel.ainvoke(
                {
                    'tasks': ['分析第1场', '分析第2场', '分析第3场'],
                    'label': '分镜审核',
                    'expect_sections': ['分镜表', '六段式提示词'],
                }
            )
        )
    finally:
        runtime.current.reset(token)

    assert res['ok'] is True
    assert res['count'] == 3
    assert res['succeeded'] == 3
    assert res['read_only'] is True

    # 只读模式应过滤掉所有写盘/写资产/计划变更工具
    for names in seen_tool_names:
        assert 'read_file' in names
        assert 'find_files' in names
        assert 'studio_query' in names
        assert 'write_file' not in names
        assert 'edit_file' not in names
        assert 'delete_file' not in names
        assert 'update_shot_slot' not in names
        assert 'create_task_plan' not in names
    assert all('只读并发模式' in p for p in seen_prompts)

    # 软检查缺少「六段式提示词」
    assert all(item.get('missing_sections') == ['六段式提示词'] for item in res['items'])

    # 旁路 outbox 收到初始 0/3 + 每次完成 1/3, 2/3, 3/3 共 4 条进度事件
    events = list(parent_ctx.outbox)
    assert len(events) == 4
    assert all(e['type'] == 'subagent_progress' for e in events)
    assert [e['done'] for e in events] == [0, 1, 2, 3]
    assert events[-1]['total'] == 3
    assert events[-1]['succeeded'] == 3


def test_parallel_subagents_explicit_write_mode(monkeypatch):
    seen_tool_names = []

    class _FakeGraph:
        async def ainvoke(self, payload):
            return {'messages': [AIMessage(content='ok')]}

    def fake_create_agent(*, model, tools, middleware, system_prompt):
        seen_tool_names.append(sorted(t.name for t in tools))
        return _FakeGraph()

    monkeypatch.setattr(subagent.store, 'save_run', lambda *a, **kw: None)
    tools = subagent.build_tools(
        project='proj-b3',
        parent_run_id='run-parent',
        model=object(),
        tools=_sample_tools(),
        system_prompt='base',
        depth=0,
        create_agent=fake_create_agent,
    )
    parallel = next(t for t in tools if t.name == 'run_parallel_subagents')
    res = asyncio.run(
        parallel.ainvoke(
            {
                'tasks': ['任务A'],
                'read_only': False,
            }
        )
    )
    assert res['ok'] is True
    assert res['read_only'] is False
    assert 'write_file' in seen_tool_names[0]
    assert 'edit_file' in seen_tool_names[0]


def test_tool_detail_semantic_summaries():
    assert (
        main.tool_detail({'path': r'D:\proj\分镜\EP001-分镜.md', 'start_line': 1, 'end_line': 80}, 'read_file')
        == 'EP001-分镜.md:1-80'
    )
    assert main.tool_detail({'path': 'D:/out/分集.md'}, 'write_file') == 'D:/out/分集.md'
    assert (
        main.tool_detail({'tasks': ['a', 'b', 'c'], 'label': '分镜审核'}, 'run_parallel_subagents')
        == '3 个子任务 · 分镜审核'
    )
    assert main.tool_detail({'entity': 'assets', 'rel': '人物/林清栀'}, 'studio_query') == '素材库 · 人物/林清栀'
    assert main.tool_detail({'shot': 'SH003', 'slot': '首帧'}, 'update_shot_slot') == 'SH003 · 首帧'
    assert (
        main.tool_detail({'subject': '林清栀', 'rel': '人物/林清栀-三视图.png'}, 'bind_asset_subject')
        == '林清栀 · 林清栀-三视图.png'
    )
    assert (
        main.tool_detail({'action': 'assign', 'rels': ['a.mp4', 'b.mp4']}, 'assign_media_episode')
        == '归入分集 · 2 条媒体'
    )
    assert main.tool_detail({'server': 'demo', 'tool': 'search'}, 'call_mcp_tool') == 'demo / search'
    # 向后兼容单参数调用
    assert main.tool_detail({'command': 'pytest -q'}) == 'pytest -q'
