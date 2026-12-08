"""Unified LLM/runtime exception translation into user-facing Chinese messages."""

import re

_OVERFLOW_RE = re.compile(r'context|token|too long|maximum|max_tokens|length', re.I)


def is_context_overflow(exc: BaseException) -> bool:
    status = getattr(exc, 'status_code', None)
    if status != 400 and 'BadRequest' not in type(exc).__name__:
        return False
    return bool(_OVERFLOW_RE.search(str(exc or '')))


def translate_chat_error(
    exc: Exception,
    *,
    ctx,
    receipt: dict,
    history: list,
    model_name: str | None,
    recursion_limit: int,
    estimate_fn,
    input_budget_fn,
    run_stopped_cls,
) -> str:
    """Map runtime / provider exceptions to actionable user-facing error text and update receipt flags."""
    status = getattr(exc, 'status_code', None)
    if isinstance(exc, run_stopped_cls):
        limits = ctx.budget.limits if ctx else {}
        reason = str(exc.reason)
        if reason in ('user_stopped_at_decision', 'decision_timeout'):
            receipt['status'] = 'partial'
        texts = {
            'model_calls_exceeded': (
                '本轮的模型调用次数用完了（'
                + str(limits.get('model_calls', '?'))
                + ' 次）。已写好的文件、已完成的步骤都在，说“继续”就接着往下做，不用重跑。'
            ),
            'tool_calls_exceeded': (
                '本轮的工具调用次数用完了（'
                + str(limits.get('tool_calls', '?'))
                + ' 次）。已完成的产出都在，说“继续”接着做。'
            ),
            'total_tokens_exceeded': (
                '单次请求的上下文超出了模型窗口（'
                + str(limits.get('total_tokens', '?'))
                + ' tokens）。用 /compact 压缩历史，或新建会话后继续；已写的文件不会丢。'
            ),
            'repeated_tool_calls_exceeded': '同一个工具用同样的参数连调了 3 次，已停手；换个做法，或说“继续”让我调整方案。',
            'deadline_exceeded': '本轮的时长用完了。已完成的产出都在，说“继续”接着做。',
            'user_stopped_at_decision': '已按你的选择停下：计划、已完成的步骤和已落盘的文件都保留，随时可以从这一步继续。',
            'decision_timeout': '等待你的决定超时了，已按“保存成果停下”处理；产出都在，说“继续”接着做。',
            'context_budget_exceeded': '上下文体积超出预算，先把历史压缩一下再继续；已写的文件不会丢。',
        }
        return texts.get(reason, '本轮已停止（' + reason + '）。已完成的产出都在，说“继续”接着做。')

    if 'GraphRecursionError' in type(exc).__name__:
        return (
            '本轮执行步数达到上限（'
            + str(recursion_limit)
            + ' 步）；已跑完的工具结果和图片都已保留，继续时直接说“继续”，从已有结果接着做，不要整轮重跑。'
        )
    if status == 401 or 'Authentication' in type(exc).__name__:
        return '模型密钥无效或已失效（401），请更新模型连接配置。'
    if status == 403 or 'PermissionDenied' in type(exc).__name__:
        return '模型渠道拒绝请求（403），请检查渠道账号验证、权限或内容限制。'
    if 'Timeout' in type(exc).__name__:
        seconds = getattr(ctx, 'model_timeout', None) if ctx else None
        return (
            '模型单次响应超时'
            + ('（' + str(int(seconds)) + '秒）' if seconds else '')
            + '；已保留步骤记录与来源，尚未完成的交付不能视为成功。'
        )
    if ctx and ctx.budget.output_limited and isinstance(exc, ValueError) and 'empty response' in str(exc):
        receipt['status'] = 'partial'
        receipt['output_limited'] = True
        return (
            '这一步的输出额度写满了（单次上限 '
            + str(ctx.budget.per_request_output())
            + ' tokens，含推理），正文还没来得及输出。已完成的内容与文件都保留，说“继续”就接着写，不用重跑。'
        )
    if isinstance(exc, ValueError) and 'empty response' in str(exc):
        units = estimate_fn(history)
        budget = input_budget_fn(model_name)
        receipt['context'] = {
            **(receipt.get('context') or {}),
            'overflow_suspected': True,
            'estimated_input_units': units,
        }
        return (
            '本轮模型没有返回任何内容。最常见的原因是历史过长把上下文撑爆（本轮输入约 '
            + str(units)
            + ' 字节 / 预算 '
            + str(budget)
            + ' 字节）。用 /compact 压缩上下文，或新建会话后重试；历史原文不会丢。'
        )
    if status == 400 or 'BadRequest' in type(exc).__name__:
        detail = str(exc)
        reason = ''
        for pattern in (r"'message':\s*'([^']{1,200})'", r'"message":\s*"([^"]{1,200})"'):
            found = re.search(pattern, detail)
            if found:
                reason = found.group(1).strip()
                break
        overflow = bool(_OVERFLOW_RE.search(reason or detail))
        if overflow:
            return (
                '上游报上下文超限（400）'
                + ('：' + reason if reason else '')
                + '；用 /compact 压缩上下文或新建会话后重试（当前预算 '
                + str(input_budget_fn(model_name))
                + ' 字节）。'
            )
        return (
            '上游拒绝请求（400）' + (('：' + reason) if reason else '') + '；请检查渠道地区限制、模型名或参数后重试。'
        )
    return (
        '模型请求失败：'
        + type(exc).__name__
        + (' / HTTP ' + str(status) if status else '')
        + '，请检查渠道或切换模型后重试。'
    )
