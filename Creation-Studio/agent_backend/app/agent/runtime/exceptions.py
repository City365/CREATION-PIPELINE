"""Runtime control-flow exceptions, stop-reason catalog, and SSE encoding."""

import json


class RunStopped(RuntimeError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class BudgetPaused(RuntimeError):
    """额度到顶不是终止：先把循环停在这里，把选择权交给用户。

    和 RunStopped 的区别只有一条，但后果完全不同：
    - RunStopped 直接结束循环，正在跑的那一步作废——模型刚返回的回复、工具刚跑完的结果、
      攒在半路的计划进度，全部要等下一轮重新来过。
    - BudgetPaused 停在**发出请求之前**，消息历史、工具结果、计划、已落盘文件一样不动；
      用户选完「继续」，从同一个位置接着往下走，不重跑、不重建。

    所以凡是可以问用户的地方（模型调用次数、工具调用次数、运行时长、上下文窗口）都用它，
    只有真正的失控（同一个工具用同样参数连调三次、工具越权、租约丢失）才用 RunStopped。
    """

    def __init__(self, kind, reason=None, detail=None):
        self.kind = kind
        self.reason = reason or (str(kind) + '_exceeded')
        self.detail = detail or {}
        super().__init__(self.reason)


class PermissionPaused(RuntimeError):
    """工作区档位下的单条命令提权审批：复用现有 decision 通道挂起，由用户决定本次放行、记住前缀或拒绝。"""

    def __init__(self, command, cwd='', prefix=''):
        self.command = str(command or '')
        self.cwd = str(cwd or '')
        self.prefix = str(prefix or '')
        super().__init__('command_permission_required')


class Rollover(RuntimeError):
    """这一轮该换轮了，不是任务结束。

    额度到头 -> 这一轮干净收尾 -> 自动开下一轮（新的 run，同一会话、
    同一 SSE 连接）-> 用一条 <auto_round> 消息把进度交接过去。
    """

    def __init__(self, reason, detail=None):
        self.reason = reason
        self.detail = detail or {}
        super().__init__(reason)


# 这些原因都可以「换轮接着做」，而不是结束任务。
CONTINUABLE = {
    'model_calls_exceeded',
    'tool_calls_exceeded',
    'deadline_exceeded',
    'total_tokens_exceeded',
    'context_budget_exceeded',
}


def encode(event):
    return 'data: ' + json.dumps(event, ensure_ascii=False) + '\n\n'


# 停止原因先说人话：这几条都是「本轮结束、成果还在、可以继续」，不是失败也不是欠费。
REASON_TEXT = {
    'output_tokens_exceeded': '本步已写到单次输出上限，已生成的内容与已落盘的文件都保留；说“继续”就在原处接着写。',
    'model_calls_exceeded': '本轮的模型调用次数用完了，已写好的文件与步骤记录都在；说“继续”接着往下做。',
    'tool_calls_exceeded': '本轮的工具调用次数用完了，已完成的产出都在；说“继续”接着做。',
    'total_tokens_exceeded': '单次请求的上下文超出了模型窗口，用 /compact 压缩历史后继续；已写的文件不会丢。',
    'repeated_tool_calls_exceeded': '同一个工具用同样的参数连调了 3 次，已停手；换个做法或说“继续”调整方案。',
    'deadline_exceeded': '本轮的时长用完了，已完成的产出都在；说“继续”接着做。',
    'client_disconnected': '连接断开了（页面刷新、切换项目或关掉了窗口），这一轮没跑完；重新发一次即可。',
    'user_cancelled': '已按你的要求停止。',
    'user_stopped_at_decision': '已按你的选择停下：计划、已完成步骤和已落盘的文件都保留，随时可以从这一步继续。',
    'decision_timeout': '等待你的决定超时了（没有人点选），已按“保存成果停下”处理；产出都在，说“继续”接着做。',
}


def reason_text(reason):
    return REASON_TEXT.get(reason, '本轮已停止（' + str(reason) + '）；已完成的产出都在，说“继续”接着做。')


# 这些原因的共同点是「成果保留、可以接着做」，不是失败：前端不要把它画成红色报错。
KEPT_REASONS = {
    'output_tokens_exceeded',
    'model_calls_exceeded',
    'tool_calls_exceeded',
    'deadline_exceeded',
    'total_tokens_exceeded',
    'context_budget_exceeded',
    'user_stopped_at_decision',
    'decision_timeout',
}
