"""Bounded execution profiles: interactive chat and explicit skill deliverables differ.

`output_tokens` 是**单次请求**的输出上限（逐调用生效，对齐 DSH 的 `agents[].maxTokens`），
不累计扣减：写满一次只是这一步结束，下一步照常拿满额。
`total_tokens` 是**单次请求**的上下文窗口约束（输入+输出），不是整轮累计。
`model_calls` / `tool_calls` 只是失控保护（防止 agent 空转），值放到正常任务跑不完的高度，
对应 DSH 的 Round 上限 + `agent/turn-stopping`，不是日常预算。

每次调用都重新读环境变量：这样调额度不用改代码，测试也能直接 monkeypatch。
"""

import os


def _int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return int(default)


def profile(request):
    output_tokens = _int('WMD_OUTPUT_TOKENS', 72000)
    # 一条任务由多轮组成：额度到头先换轮接着做（对齐 DSH 的 goal round），换满这么多轮才问人。
    rounds = max(1, min(40, _int('WMD_MAX_ROUNDS', 6)))
    skill = bool(
        getattr(request, 'skill_id', None) or getattr(request, 'skill', None) or getattr(request, 'skills', None)
    )
    if skill:
        seconds = max(30, min(1800, int(os.getenv('WMD_SKILL_RUN_TIMEOUT', '600'))))
        timeout = max(
            5, min(seconds, float(os.getenv('WMD_SKILL_MODEL_TIMEOUT', os.getenv('WMD_MODEL_TIMEOUT', '300'))))
        )
        return {
            'name': 'skill-delivery',
            'seconds': seconds,
            'model_timeout': timeout,
            'rounds': rounds,
            'model_calls': _int('WMD_SKILL_MODEL_CALLS', 64),
            'tool_calls': _int('WMD_SKILL_TOOL_CALLS', 96),
            'output_tokens': output_tokens,
        }
    return {
        'name': 'chat',
        'seconds': 180,
        'model_timeout': float(os.getenv('WMD_MODEL_TIMEOUT', '120')),
        'rounds': rounds,
        'model_calls': _int('WMD_CHAT_MODEL_CALLS', 24),
        'tool_calls': _int('WMD_CHAT_TOOL_CALLS', 40),
        'output_tokens': output_tokens,
    }
