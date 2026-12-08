import pytest
from fastapi import HTTPException

from app import main
from app.persistence import conversations as store
from app.persistence import engine as _db_engine


@pytest.mark.asyncio
async def test_compact_preserves_history_and_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(_db_engine, 'DB', tmp_path / 'chat.db')
    conversation = {
        'id': 's',
        'title': 'test',
        'updated': 1,
        'messages': [{'id': 'u', 'role': 'user', 'text': '只读查询'}],
    }
    store.save('p', conversation)

    class Model:
        async def ainvoke(self, messages):
            assert '只读查询' in messages[-1]['content']
            return type('Message', (), {'content': '用户要求只读查询。'})()

    monkeypatch.setattr(main, 'create_chat_model', lambda *args: Model())
    result = await main.compact_session('s', main.CompactRequest(), project='p')
    assert result['messages'] == 1
    # 压缩会在时间线落一张卡片：原有消息原样保留，只多一条 role=compacted（模型看不到它）。
    saved = store.get_session('p', 's')
    assert saved['messages'][:-1] == conversation['messages']
    assert saved['messages'][-1]['role'] == 'compacted'
    assert saved['messages'][-1]['compaction']['shadowed'] == 1
    # shadowed_chars：前端靠它在压缩发生后立刻把上下文环扣小，
    # 否则环要等下一轮 usage 刷新，用户会以为压缩没生效。
    card = saved['messages'][-1]['compaction']
    assert card['shadowed_chars'] == len('只读查询')
    assert card['summary_chars'] == len('用户要求只读查询。')
    before = store.get_compaction('p', 's')
    with pytest.raises(HTTPException) as exc:
        await main.compact_session('s', main.CompactRequest(), project='other')
    assert exc.value.status_code == 404
    conversation['messages'].append({'id': 'u2', 'role': 'user', 'text': '新消息'})
    store.save('p', conversation)

    class Broken:
        async def ainvoke(self, messages):
            raise RuntimeError('upstream')

    monkeypatch.setattr(main, 'create_chat_model', lambda *args: Broken())
    with pytest.raises(HTTPException):
        await main.compact_session('s', main.CompactRequest(), project='p')
    assert store.get_compaction('p', 's') == before
    assert ('p', 's') not in main.locks
