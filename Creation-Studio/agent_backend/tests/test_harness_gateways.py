import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool

from app import main
from app.agent.runtime import runtime
from app.agent.runtime.budget import BudgetLedger
from app.agent.runtime.model_gateway import ModelGateway
from app.agent.runtime.tool_gateway import ToolGateway
from app.persistence import engine as _db_engine
from app.persistence import harness_runs as run_store


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(_db_engine, 'DB', tmp_path / 'runs.db')
    monkeypatch.setenv('HARNESS_RUNTIME_ENABLED', 'true')
    monkeypatch.setenv('HARNESS_PROJECT_ALLOWLIST', 'p1')
    main.locks.clear()


def context():
    item, _ = run_store.claim('p1', 's', 'one', 'h')
    ctx = runtime.Runtime('p1', item)
    ctx.receipt = {}
    return ctx


def test_ledger_multicall_usage_limits_and_dedup(isolated):
    ctx = context()
    ledger = BudgetLedger(ctx, model_calls=2, tool_calls=2, output_tokens=100)
    a = ledger.begin_model()
    ledger.settle(a, {'input_tokens': 10, 'output_tokens': 3})
    ledger.settle(a, {'input_tokens': 10, 'output_tokens': 3})
    b = ledger.begin_model()
    ledger.settle(b, {'input_tokens': 20, 'output_tokens': 5})
    assert ledger.publish()['total_tokens'] == 38
    assert ledger.publish()['usage_complete']
    # 用完第 3 次名额不是终止，而是「要一个决定」：RunStopped 会连内存里的状态一起丢。
    with pytest.raises(runtime.BudgetPaused) as caught:
        ledger.begin_model()
    assert caught.value.kind == 'model_calls' and caught.value.reason == 'model_calls_exceeded'
    assert ctx.reason is None and ctx.decision is None


def test_paused_budget_asks_the_user_and_resumes_in_place(isolated):
    """额度到顶 → 挂起发决策卡 → 用户选继续 → 从原处接着跑，不重来。"""

    async def check():
        ctx = context()
        ledger = BudgetLedger(ctx, model_calls=1, tool_calls=1, output_tokens=100)
        ctx.budget = ledger
        ctx.round = 1
        ctx.round_limit = 1  # 轮次已用满 -> 直接问用户，不换轮
        gateway = ModelGateway(ctx)
        calls = []

        class Request:
            model = SimpleNamespace(max_tokens=100)
            model_settings = {}
            messages = []
            system_message = ''

            def override(self, **kw):
                return self

        async def handler(req):
            calls.append(1)
            return SimpleNamespace(
                result=[
                    AIMessage(content='ok', usage_metadata={'input_tokens': 5, 'output_tokens': 2, 'total_tokens': 7})
                ]
            )

        await gateway.awrap_model_call(Request(), handler)
        assert len(calls) == 1
        # 第 2 次调用：名额用完，挂起；这次请求根本还没发出去
        pending = asyncio.ensure_future(gateway.awrap_model_call(Request(), handler))
        for _ in range(50):
            await asyncio.sleep(0.02)
            if ctx.paused:
                break
        assert ctx.paused, '撞额度后应当挂起等决策，而不是结束循环'
        assert len(calls) == 1, '挂起期间不许发请求，否则就是白烧一遍 token'
        card = ctx.decision
        # 轮次也用满时问的是「要不要再来几轮」：当前轮额度已经空了，再给次数也白给。
        assert card['kind'] == 'rounds' and card['state'] == 'pending'
        assert [o['action'] for o in card['options']] == ['extend', 'unlimited', 'stop']
        assert run_store.get('p1', ctx.run_id)['status'] == 'awaiting_decision'
        resolved = ctx.decide('extend')
        # 1 轮 + max(2,1) = 3 轮；当前轮额度不动，下一轮重新拿满。
        assert resolved['state'] == 'resolved' and resolved['grant']['rounds'] == 3
        # 放到 3 轮之后，这次调用不再问人，而是换轮（Rollover）——循环从来没停。
        with pytest.raises(runtime.Rollover):
            await pending

    asyncio.run(check())


def test_paused_budget_stop_keeps_the_finished_work(isolated):
    """用户选「停下保存」：不是失败，收尾状态是 partial，计划与产出照收。"""

    async def check():
        ctx = context()
        ctx.receipt['plan'] = {'steps': [{'id': 's1', 'status': 'completed'}, {'id': 's2', 'status': 'pending'}]}
        ctx.receipt['artifacts'] = [{'id': 'a1', 'bytes': 2048}]
        ctx.budget.limits['model_calls'] = 0
        pending = asyncio.ensure_future(ctx.request_decision('model_calls', 'model_calls_exceeded', {}))
        for _ in range(50):
            await asyncio.sleep(0.02)
            if ctx.decision:
                break
        assert '已完成 1/2 步' in ctx.decision['message']
        assert '1 份文件' in ctx.decision['message']
        ctx.decide('stop')
        with pytest.raises(runtime.RunStopped) as caught:
            await pending
        assert caught.value.reason == 'user_stopped_at_decision'
        receipt = ctx.receipt_status({'status': 'running'})
        assert receipt['status'] == 'partial' and receipt['decision']['state'] == 'stopped'

    asyncio.run(check())


def test_budget_rollover_continues_instead_of_stopping(isolated):
    """额度到头但轮次没用完：抛 Rollover 换轮，不是停任务，也不是弹决策卡。"""

    async def check():
        ctx = context()
        ledger = BudgetLedger(ctx, model_calls=1, tool_calls=1, output_tokens=100)
        ctx.budget = ledger
        ctx.round = 1
        ctx.round_limit = 3
        gateway = ModelGateway(ctx)
        calls = []

        class Request:
            model = SimpleNamespace(max_tokens=100)
            model_settings = {}
            messages = []
            system_message = ''

            def override(self, **kw):
                return self

        async def handler(req):
            calls.append(1)
            return SimpleNamespace(
                result=[
                    AIMessage(content='ok', usage_metadata={'input_tokens': 5, 'output_tokens': 2, 'total_tokens': 7})
                ]
            )

        await gateway.awrap_model_call(Request(), handler)
        with pytest.raises(runtime.Rollover) as caught:
            await gateway.awrap_model_call(Request(), handler)
        assert caught.value.reason == 'model_calls_exceeded'
        assert ctx.paused is False and ctx.decision is None, '换轮不该挂起等用户'
        assert len(calls) == 1

    asyncio.run(check())


def test_rollover_prompt_hands_over_the_plan(isolated):
    """换轮交接消息要写清轮次、已完成/未完成的步骤、已落盘文件，而不是一句「继续」。"""
    plan = {
        'steps': [
            {'id': 's1', 'title': '分集大纲', 'status': 'completed'},
            {'id': 's2', 'title': '第 1 集正文', 'status': 'pending'},
        ]
    }
    artifacts = [{'name': '大纲.md', 'bytes': 2048}]
    text = runtime.rollover_prompt(2, 6, 'model_calls_exceeded', plan, artifacts)
    assert '<auto_round>' in text and 'Round: 2/6' in text
    assert '[x] 1. 分集大纲' in text and '[ ] 2. 第 1 集正文' in text
    assert '大纲.md' in text and '2 KB' in text
    assert '不要从头再来' in text and '不要重建计划' in text


def test_rollover_stall_guard_asks_instead_of_spinning(isolated):
    """连续两轮没有任何推进就停止自动换轮：否则额度设小了会无限空转烧钱。"""

    async def check():
        ctx = context()
        ctx.round = 3
        ctx.round_limit = 10
        ctx.stall = 2
        pending = asyncio.ensure_future(
            ctx.on_budget_pause(runtime.BudgetPaused('model_calls', 'model_calls_exceeded', {}))
        )
        for _ in range(60):
            await asyncio.sleep(0.02)
            if ctx.decision:
                break
        assert isinstance(ctx.decision, dict) and ctx.decision['kind'] == 'rounds', '空转两轮后不该继续换轮'
        assert '没有新的进展' in ctx.decision['title']
        ctx.decide('stop')
        with pytest.raises(runtime.RunStopped):
            await pending
        # 有推进时照常换轮
        ctx2 = context()
        ctx2.round = 1
        ctx2.round_limit = 3
        ctx2.progress_history = [(0, 0, 0)]
        with pytest.raises(runtime.Rollover):
            await ctx2.on_budget_pause(runtime.BudgetPaused('model_calls', 'model_calls_exceeded', {}))

    asyncio.run(check())


def test_tool_validation_unknown_and_repetition(isolated):
    async def check():
        ctx = context()

        @tool
        def read_analysis_guidance(topic: str) -> dict:
            """Read guidance."""
            return {'ok': True}

        gateway = ToolGateway(ctx, [read_analysis_guidance])
        calls = []

        async def handler(req):
            calls.append(req)
            return ToolMessage(content='{"ok":true}', tool_call_id='t')

        def req(name='read_analysis_guidance', args=None):
            return SimpleNamespace(tool_call={'name': name, 'args': args or {}, 'id': 't'}, tool=read_analysis_guidance)

        result = await gateway.awrap_tool_call(req(), handler)
        assert result.status == 'error' and not calls
        for _ in range(3):
            await gateway.awrap_tool_call(req(args={'topic': 'script'}), handler)
        with pytest.raises(runtime.RunStopped):
            await gateway.awrap_tool_call(req(args={'topic': 'script'}), handler)
        assert len(calls) == 3 and ctx.reason == 'repeated_tool_calls_exceeded'

    asyncio.run(check())


def test_unknown_tool_cannot_reach_handler(isolated):
    async def check():
        ctx = context()
        gateway = ToolGateway(ctx, [])

        async def handler(req):
            pytest.fail('unregistered tool executed')

        with pytest.raises(runtime.RunStopped):
            await gateway.awrap_tool_call(
                SimpleNamespace(tool_call={'name': 'shell', 'args': {}, 'id': 'x'}, tool=None), handler
            )

    asyncio.run(check())


def test_model_error_is_not_retried(isolated):
    async def check():
        ctx = context()
        gateway = ModelGateway(ctx)
        calls = []

        class Request:
            model = SimpleNamespace(max_tokens=100)
            model_settings = {}

            def override(self, **kw):
                return self

        async def handler(req):
            calls.append(1)
            raise RuntimeError('401')

        with pytest.raises(RuntimeError):
            await gateway.awrap_model_call(Request(), handler)
        assert len(calls) == 1 and ctx.budget.publish()['missing_usage_calls'] == 1

    asyncio.run(check())


class ScriptedModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def test_actual_graph_uses_gateways_and_aggregates_usage(isolated, monkeypatch):
    usage = {'input_tokens': 10, 'output_tokens': 3, 'total_tokens': 13}
    model = ScriptedModel(
        responses=[
            AIMessage(
                content='',
                tool_calls=[
                    {
                        'id': 'plan',
                        'name': 'create_task_plan',
                        'args': {'goal': 'greet', 'steps': [{'id': 's1', 'title': '回应', 'purpose': '问候'}]},
                    }
                ],
                usage_metadata=usage,
            ),
            AIMessage(
                content='',
                tool_calls=[
                    {
                        'id': 'step',
                        'name': 'record_step_result',
                        'args': {'step_id': 's1', 'output': '您好', 'source_ids': ['user_input']},
                    }
                ],
                usage_metadata=usage,
            ),
            AIMessage(content='您好，很高兴为您分析。', usage_metadata=usage),
        ]
    )
    monkeypatch.setattr(main, 'create_chat_model', lambda *a, **kw: model)
    client = TestClient(main.app)
    headers = {'X-Project-Id': 'p1'}
    client.put('/agent/sessions/s', headers=headers, json={'id': 's', 'title': 's', 'updated': 1, 'messages': []})
    response = client.post(
        '/agent/chat', headers=headers, json={'session_id': 's', 'text': '执行所选技能', 'skill': '小说转剧本'}
    )
    assert response.status_code == 200
    result = client.get('/agent/runs/' + response.headers['x-agent-run-id'], headers=headers).json()
    assert result['status'] == 'succeeded', result
    execution = result['execution']
    assert execution['budget']['model_calls'] == 3
    assert execution['budget']['tool_calls'] == 2
    assert {k: execution['usage'][k] for k in ('input_tokens', 'output_tokens', 'total_tokens')} == {
        'input_tokens': 30,
        'output_tokens': 9,
        'total_tokens': 39,
    }
    # 这次调用没有缓存明细，命中率必须是 None 而不是 0%——没数据就不编数字
    assert execution['usage']['cache_hit_rate'] is None
    assert execution['budget']['usage_complete']
    assert execution['tool_manifest_hash']
    events = run_store.events('p1', result['id'])
    assert len([e for e in events if e['type'] == 'model_started']) == 3
    assert len([e for e in events if e['type'] == 'tool_finished']) == 2


def test_actual_graph_repeated_tools_cannot_loop(isolated, monkeypatch):
    model = ScriptedModel(
        responses=[
            AIMessage(
                id='m' + str(i),
                content='',
                tool_calls=[{'id': 't' + str(i), 'name': 'read_analysis_guidance', 'args': {'topic': 'scope'}}],
            )
            for i in range(5)
        ]
    )
    monkeypatch.setattr(main, 'create_chat_model', lambda *a, **kw: model)
    client = TestClient(main.app)
    headers = {'X-Project-Id': 'p1'}
    client.put('/agent/sessions/s', headers=headers, json={'id': 's', 'title': 's', 'updated': 1, 'messages': []})
    response = client.post(
        '/agent/chat', headers=headers, json={'session_id': 's', 'text': 'loop', 'skill': '小说转剧本'}
    )
    result = run_store.get('p1', response.headers['x-agent-run-id'])
    assert result['status'] == 'budget_exceeded'
    assert result['reason_code'] == 'repeated_tool_calls_exceeded'
    assert result['execution']['budget']['tool_calls'] == 3


def test_output_limit_is_per_request_and_never_stops_the_run(isolated):
    ctx = context()
    ledger = BudgetLedger(ctx, output_tokens=10)
    a = ledger.begin_model()
    ledger.settle(a, None)
    assert ledger.publish()['missing_usage_calls'] == 1 and not ledger.publish()['usage_complete']
    b = ledger.begin_model()
    # 单次写满只记账，不抛 RunStopped：下一步照样拿满额（对齐 DSH agents[].maxTokens）
    ledger.settle(b, {'input_tokens': 20, 'output_tokens': 10})
    assert ctx.reason is None
    snapshot = ledger.publish()
    assert snapshot['output_limited'] == 1 and snapshot['output_per_request'] == 10
    assert ledger.per_request_output() == 10
    c = ledger.begin_model()
    ledger.settle(c, {'input_tokens': 5, 'output_tokens': 4})
    assert ctx.reason is None
    assert ledger.publish()['output_limited'] == 1 and ledger.publish()['output_tokens'] == 14
    # 累计护栏仍然只有 total_tokens（=模型窗口）与调用次数，不再看输出总额
    assert ledger.limits['total_tokens'] > ledger.output


def test_output_limit_ends_the_step_not_the_task(isolated, monkeypatch):
    """单次输出写满只是这一步结束：任务留在可继续状态，不是 budget_exceeded。"""
    monkeypatch.setenv('WMD_OUTPUT_TOKENS', '10')
    usage = {'input_tokens': 10, 'output_tokens': 10, 'total_tokens': 20}
    model = ScriptedModel(
        responses=[
            AIMessage(
                content='',
                tool_calls=[
                    {
                        'id': 'plan',
                        'name': 'create_task_plan',
                        'args': {'goal': '写两份', 'steps': [{'id': 's1', 'title': '写第一份', 'purpose': '分份落盘'}]},
                    }
                ],
                usage_metadata=usage,
            ),
            AIMessage(content='第一份已落盘。', usage_metadata=usage),
        ]
    )
    monkeypatch.setattr(main, 'create_chat_model', lambda *a, **kw: model)
    client = TestClient(main.app)
    headers = {'X-Project-Id': 'p1'}
    client.put('/agent/sessions/s', headers=headers, json={'id': 's', 'title': 's', 'updated': 1, 'messages': []})
    response = client.post(
        '/agent/chat', headers=headers, json={'session_id': 's', 'text': '写长文', 'skill': '小说转剧本'}
    )
    result = run_store.get('p1', response.headers['x-agent-run-id'])
    assert result['status'] != 'budget_exceeded', result
    assert result['reason_code'] != 'output_tokens_exceeded'
    execution = result['execution']
    assert execution['budget']['output_per_request'] == 10
    # 两次调用都写满单次上限，但累计照常增长：单次上限不再充当整轮额度
    assert execution['budget']['output_limited'] == 2
    assert execution['usage']['output_tokens'] == 20
    assert execution.get('output_limited') is True


def test_workspace_write_dedup_and_cancel_boundary(isolated):
    async def check():
        ctx = context()
        calls = []

        @tool
        def create_workspace_artifact(name: str) -> dict:
            """Create artifact."""
            return {'ok': True}

        gateway = ToolGateway(ctx, [create_workspace_artifact])

        def req(cid):
            return SimpleNamespace(
                tool_call={'name': 'create_workspace_artifact', 'args': {'name': 'report'}, 'id': cid},
                tool=create_workspace_artifact,
            )

        async def handler(request):
            calls.append(1)
            return ToolMessage(content='{"ok":true}', tool_call_id=request.tool_call['id'])

        await gateway.awrap_tool_call(req('a'), handler)
        reused = await gateway.awrap_tool_call(req('b'), handler)
        assert len(calls) == 1 and reused.tool_call_id == 'b'
        run_store.cancel('p1', ctx.run_id)
        with pytest.raises(runtime.RunStopped):
            await gateway.awrap_tool_call(req('c'), handler)
        assert len(calls) == 1

    asyncio.run(check())


def test_tool_timeout_stops_followup(isolated):
    async def check():
        ctx = context()

        @tool
        def read_analysis_guidance(topic: str) -> dict:
            """Guidance."""
            return {'ok': True}

        gateway = ToolGateway(ctx, [read_analysis_guidance])
        gateway.read_timeout = 0.02
        request = SimpleNamespace(
            tool_call={'name': 'read_analysis_guidance', 'args': {'topic': 'x'}, 'id': 't'}, tool=read_analysis_guidance
        )

        async def slow(req):
            await asyncio.sleep(2)

        with pytest.raises(runtime.RunStopped):
            await gateway.awrap_tool_call(request, slow)
        assert ctx.reason == 'tool_timeout_exceeded'
        with pytest.raises(runtime.RunStopped):
            ctx.budget.begin_model()

    asyncio.run(check())


def test_general_chat_with_actual_graph_needs_no_plan(isolated, monkeypatch):
    model = ScriptedModel(
        responses=[
            AIMessage(
                content='你好！想聊点什么？',
                usage_metadata={'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15},
            )
        ]
    )
    monkeypatch.setattr(main, 'create_chat_model', lambda *a, **kw: model)
    client = TestClient(main.app)
    headers = {'X-Project-Id': 'p1'}
    client.put(
        '/agent/sessions/general',
        headers=headers,
        json={'id': 'general', 'title': 'general', 'updated': 1, 'messages': []},
    )
    response = client.post('/agent/chat', headers=headers, json={'session_id': 'general', 'text': '你好'})
    result = run_store.get('p1', response.headers['x-agent-run-id'])
    assert result['status'] == 'succeeded'
    assert result['execution']['plan'] is None
    assert result['execution']['budget']['tool_calls'] == 0
    assert result['execution']['plan_required'] is False
