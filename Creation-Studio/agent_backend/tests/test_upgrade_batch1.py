"""第一批升级测试：find_files / grep_files / catalog 安全删改 / fs_tools 证据链 / 子智能体守卫。"""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from app.agent.permissions import policy as perms
from app.agent.runtime import registry
from app.agent.tools.fs_tools import build_local_tools
from app.persistence import engine as _db_engine
from app.persistence import workspace_catalog
from app.services.workspace import project_files


def _invoke(tools, name, **kwargs):
    res = tools[name].invoke(kwargs)
    return res if isinstance(res, dict) else json.loads(getattr(res, 'content', '{}'))


@pytest.fixture()
def proj_env(tmp_path, monkeypatch):
    project = tmp_path / 'proj'
    workspace = tmp_path / 'ws'
    outside = tmp_path / 'outside'
    for d in (project, workspace, outside):
        d.mkdir()
    monkeypatch.setenv('WMD_AGENT_WORKSPACE_ROOTS', os.pathsep.join([str(project), str(workspace)]))
    monkeypatch.setattr(perms, 'AGENT_WORKSPACE', workspace)
    monkeypatch.setattr(perms, 'TRASH_ROOT', workspace / '_trash')
    monkeypatch.setattr(perms, 'COMMAND_LOG', workspace / 'commands.log')
    return project, workspace, outside


def _init_catalog(project_id, root):
    ws = root / '.workspace'
    ws.mkdir(parents=True, exist_ok=True)
    db_path = ws / 'catalog.sqlite'
    with sqlite3.connect(db_path) as db:
        db.execute('CREATE TABLE meta (project_id TEXT, schema_version INTEGER)')
        db.execute('INSERT INTO meta VALUES (?, 1)', (project_id,))
        db.execute(
            'CREATE TABLE files (file_id TEXT PRIMARY KEY, relative_path TEXT UNIQUE, digest TEXT, size INTEGER, version INTEGER, updated_at INTEGER)'
        )
        db.execute(
            'CREATE TABLE file_operations (op_id TEXT PRIMARY KEY, op TEXT, file_id TEXT, relative_path TEXT, actor TEXT, at INTEGER)'
        )
        db.commit()


def test_find_files_and_grep_files_and_boundary(proj_env):
    project, _, outside = proj_env
    (project / 'ep1').mkdir()
    (project / 'ep1' / 'script.md').write_text('第1场：林清栀推开教室门\n第2场：雨声渐大\n', encoding='utf-8')
    (project / 'ep1' / 'notes.txt').write_text('备忘：林清栀雨伞细节\n', encoding='utf-8')
    (project / '.workspace').mkdir()
    (project / '.workspace' / 'hidden.md').write_text('林清栀隐藏索引\n', encoding='utf-8')
    (project / 'ep1' / 'bin.dat').write_bytes(b'\x00\x01\x02' + '林清栀'.encode('utf-8'))

    assert registry.is_capable('find_files') and registry.risk_of('find_files') == 'read_or_plan'
    assert registry.is_capable('grep_files') and registry.risk_of('grep_files') == 'read_or_plan'

    # readonly 档位也能使用 find_files / grep_files
    ro = {t.name: t for t in build_local_tools(project='', session_id='s', mode='readonly')}
    found = _invoke(ro, 'find_files', pattern='*.md', path=str(project))
    assert found['ok'] is True and found['count'] == 1
    assert found['items'][0]['relative_path'] == 'ep1/script.md'

    grepped = _invoke(ro, 'grep_files', query='林清栀', path=str(project))
    assert grepped['ok'] is True and grepped['count'] == 2
    assert all(
        '.workspace' not in m['relative_path'] and 'bin.dat' not in m['relative_path'] for m in grepped['matches']
    )

    # glob + regex
    md_only = _invoke(ro, 'grep_files', query=r'第\d场', path=str(project), glob='*.md', regex=True)
    assert md_only['ok'] is True and md_only['count'] == 2 and md_only['matches'][0]['line'] == 1

    # 越界路径必须拦截
    denied = _invoke(ro, 'find_files', pattern='*', path=str(outside))
    assert denied['ok'] is False and '不在允许的工作目录内' in denied['error']


def test_delete_file_protects_catalog_managed_docs_and_system_dirs(proj_env, monkeypatch):
    project, _, _ = proj_env
    pid = 'cat-proj'
    _init_catalog(pid, project)
    monkeypatch.setattr(project_files, 'project_root', lambda p: project)
    monkeypatch.setattr(project_files, 'session_dir', lambda p, s, r=None: project)
    monkeypatch.setattr(perms, 'allowed_roots', lambda p=None, extra=None: [project])

    # 通过 catalog 写入正式文档
    workspace_catalog.write_document(pid, project, '文档/正式剧本.md', '正式内容', actor='agent')
    managed = project / '文档' / '正式剧本.md'
    unmanaged = project / '临时草稿.txt'
    unmanaged.write_text('可删临时文件', encoding='utf-8')

    tools = {t.name: t for t in build_local_tools(project=pid, session_id='s1', mode='workspace')}

    # 禁止直接删除受 catalog 托管的文档
    res_managed = _invoke(tools, 'delete_file', path=str(managed))
    assert res_managed['ok'] is False and 'catalog.sqlite' in res_managed['error']
    assert managed.exists()

    # 禁止删除系统目录 .workspace
    res_sys = _invoke(tools, 'delete_file', path=str(project / '.workspace' / 'catalog.sqlite'))
    assert res_sys['ok'] is False and '系统保留目录' in res_sys['error']

    # 非托管临时文件照常可删并进回收站
    res_tmp = _invoke(tools, 'delete_file', path=str(unmanaged))
    assert res_tmp['ok'] is True and not unmanaged.exists() and Path(res_tmp['backup']).exists()


def test_fs_tools_register_source_id_for_record_step_result(proj_env):
    from app.agent.tools.task_tools import build_task_tools

    project, _, _ = proj_env
    doc = project / 'ep1.md'
    doc.write_text('第1集剧本：雨夜重逢\n', encoding='utf-8')

    receipt = {'steps': [], 'plan': None, 'artifacts': []}
    sources = {}
    task_tools = {t.name: t for t in build_task_tools(receipt, '检查剧本', lambda e: None, sources)}
    fs_tools = {
        t.name: t for t in build_local_tools(project='', session_id='s1', mode='workspace', available_sources=sources)
    }

    # 建计划
    plan_res = _invoke(
        task_tools,
        'create_task_plan',
        goal='检查并改稿',
        steps=[{'id': 's1', 'title': '读取与改稿', 'purpose': '核对剧本'}],
    )
    assert plan_res['ok'] is True

    # read_file / grep_files / edit_file 都返回合法 source_id
    r = _invoke(fs_tools, 'read_file', path=str(doc), start_line=1, end_line=5)
    assert r['ok'] and r.get('source_id', '').startswith('file:')
    g = _invoke(fs_tools, 'grep_files', query='雨夜', path=str(project))
    assert g['ok'] and g['matches'][0].get('source_id', '').startswith('file:')
    e = _invoke(fs_tools, 'edit_file', path=str(doc), target='雨夜重逢', replacement='雨夜重逢（修订）')
    assert e['ok'] and e.get('source_id', '').startswith('file:')

    # 直接拿 read_file 返回的 source_id 调 record_step_result 必须成功通过证据校验
    step_res = _invoke(
        task_tools,
        'record_step_result',
        step_id='s1',
        output='已完成剧本修订',
        source_ids=[r['source_id'], e['source_id']],
    )
    assert step_res['ok'] is True and step_res['status'] == 'completed'


def test_subagent_mounts_tool_gateway_and_cascades_parent_cancel(tmp_path, monkeypatch):
    import asyncio

    from langchain_core.messages import AIMessage
    from langchain_core.tools import tool as make_tool

    from app.agent.runtime import runtime
    from app.agent.runtime.tool_gateway import ToolGateway
    from app.agent.subagents import runner as subagent
    from app.persistence import conversations as store
    from app.persistence import harness_runs as run_store

    monkeypatch.setattr(_db_engine, 'DB', tmp_path / 'sub_guard.db')

    def read_file(path: str) -> dict:
        """stub"""
        return {'ok': True}

    rf_tool = make_tool(read_file)
    captured = {}

    class QuickGraph:
        async def ainvoke(self, payload):
            return {'messages': [AIMessage(content='子任务完成')]}

    res = asyncio.run(
        subagent.execute(
            project='p',
            parent_run_id='parent-1',
            task='查文件',
            model=object(),
            tools=[rf_tool],
            system_prompt='你是助手',
            create_agent=lambda **kw: (captured.update(kw), QuickGraph())[1],
        )
    )
    assert res['ok'] is True
    assert any(isinstance(m, ToolGateway) for m in captured['middleware'])

    # 父任务被取消时，子任务立即通过 SubRuntime.check() 级联中止
    item, _ = run_store.claim('p', 's-cancel', 'req-1', 'h')
    parent_ctx = runtime.Runtime('p', item)
    parent_ctx.reason = 'user_cancelled'

    async def run_with_cancelled_parent():
        token = runtime.current.set(parent_ctx)
        try:
            return await subagent.execute(
                project='p',
                parent_run_id=parent_ctx.run_id,
                task='耗时任务',
                model=object(),
                tools=[rf_tool],
                system_prompt='你是助手',
                create_agent=lambda **kw: QuickGraph(),
            )
        finally:
            runtime.current.reset(token)

    cancelled = asyncio.run(run_with_cancelled_parent())
    assert cancelled['ok'] is False and 'user_cancelled' in cancelled['error']
    assert store.get_run('p', cancelled['run_id'])['status'] == 'cancelled'
