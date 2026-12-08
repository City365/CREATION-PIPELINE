import asyncio
from types import SimpleNamespace

import pytest

from app.agent.llm import factory
from app.agent.runtime import policy, runtime
from app.agent.runtime.model_gateway import ModelGateway
from app.persistence import engine as _db_engine
from app.persistence import harness_runs as run_store


def test_skill_profile_is_bounded_and_chat_unchanged(monkeypatch):
    for key in (
        'WMD_SKILL_RUN_TIMEOUT',
        'WMD_SKILL_MODEL_TIMEOUT',
        'WMD_MODEL_TIMEOUT',
        'WMD_OUTPUT_TOKENS',
        'WMD_SKILL_MODEL_CALLS',
        'WMD_SKILL_TOOL_CALLS',
        'WMD_CHAT_MODEL_CALLS',
        'WMD_CHAT_TOOL_CALLS',
    ):
        monkeypatch.delenv(key, raising=False)
    chat = policy.profile(SimpleNamespace(skill='', skill_id=None))
    skill = policy.profile(SimpleNamespace(skill='资产提取', skill_id='asset'))
    # 调用次数是失控保护，不是日常预算：值放到正常任务跑不完的高度
    assert (
        chat['seconds'] == 180
        and chat['model_timeout'] == 120
        and chat['model_calls'] == 24
        and chat['tool_calls'] == 40
    )
    assert (
        skill['seconds'] == 600
        and skill['model_timeout'] == 300
        and skill['model_calls'] == 64
        and skill['tool_calls'] == 96
    )
    # 单次输出上限：逐请求生效，默认 72k
    assert chat['output_tokens'] == 72000 and skill['output_tokens'] == 72000
    monkeypatch.setenv('WMD_OUTPUT_TOKENS', '12345')
    assert policy.profile(SimpleNamespace(skill=''))['output_tokens'] == 12345
    monkeypatch.setenv('WMD_SKILL_RUN_TIMEOUT', '999999')
    assert policy.profile(SimpleNamespace(skill='x'))['seconds'] == 1800
    monkeypatch.setenv('WMD_SKILL_MODEL_TIMEOUT', '999999')
    assert policy.profile(SimpleNamespace(skill='x'))['model_timeout'] == 1800


def test_factory_uses_harness_timeout_without_sdk_retry(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        factory,
        'resolve_model',
        lambda *a: ('openai', {'model': 'mock', 'base_url': 'http://local/v1', 'api_key': 'local-key'}),
    )
    monkeypatch.setattr(factory, 'ChatOpenAI', lambda **kw: captured.update(kw) or object())
    ctx = SimpleNamespace(model_timeout=300, budget=SimpleNamespace(limits={'output_tokens': 24000}))
    token = runtime.current.set(ctx)
    try:
        factory.create_chat_model()
    finally:
        runtime.current.reset(token)
    assert captured['timeout'] == 300 and captured['max_retries'] == 0


def test_timeout_records_failed_call_and_marks_pending_step_running(tmp_path, monkeypatch):
    monkeypatch.setattr(_db_engine, 'DB', tmp_path / 'db.sqlite')
    item, _ = run_store.claim('p', 's', 'one', 'hash', seconds=600)
    ctx = runtime.Runtime('p', item, seconds=600)
    ctx.model_timeout = 300
    ctx.receipt = {'plan': {'steps': [{'id': 'one', 'status': 'completed'}, {'id': 'two', 'status': 'pending'}]}}
    gateway = ModelGateway(ctx)

    class Request:
        model = SimpleNamespace(max_tokens=24000)
        model_settings = {}

        def override(self, **kw):
            return self

    async def fail(request):
        raise TimeoutError('delayed provider')

    async def execute():
        with pytest.raises(TimeoutError):
            await gateway.awrap_model_call(Request(), fail)

    asyncio.run(execute())
    events = run_store.events('p', item['id'])
    failed = next(e for e in events if e['type'] == 'model_failed')
    assert failed['timeout_seconds'] == 300 and failed['duration_ms'] >= 0
    assert ctx.receipt['reason_code'] == 'model_response_timeout'
    assert ctx.receipt['plan']['steps'][1]['status'] == 'running'
    assert ctx.budget.publish()['model_calls'] == 1
