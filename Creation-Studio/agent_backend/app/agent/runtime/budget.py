"""Per-run accounting. Unknown provider usage is never presented as zero consumption.

额度分三类，语义与 DSH 的 `agents[].maxTokens` 保持一致：

- `output_tokens` 是**单次请求**的输出上限（逐调用生效），不是整轮累计额度。
  一次回复写满它只说明「这一步写完了」，下一步照常继续写，任务不因此失败。
  长交付靠多次工具调用分份落盘，而不是把全部正文压进一条消息。
- `total_tokens` 是**单次请求**的上下文窗口约束（输入+输出），不是整轮累计。
- `model_calls` / `tool_calls` 是失控保护（对应 DSH 的 Round 上限 + turn-stopping）。

到顶怎么办：这些都不是「直接掐死任务」。`begin_model` / `begin_tool` 抛 `BudgetPaused`，
由 gateway 挂起、把选择权交给用户（继续 / 放开 / 停下保存）。只有真正的失控才走
`RunStopped` —— 同一个工具用同样参数连调三次、上下文估计值离谱到连轮次都发不出去。
"""

import hashlib
import json
import threading
import time

from app.agent.tools.tool_policy import POLL

from .runtime import BudgetPaused, RunStopped


class BudgetLedger:
    def __init__(self, ctx, model_calls=8, tool_calls=16, output_tokens=24000, total_tokens=200000):
        self.ctx = ctx
        self.lock = threading.RLock()
        self.limits = {
            'model_calls': model_calls,
            'tool_calls': tool_calls,
            'output_tokens': output_tokens,
            'total_tokens': total_tokens,
        }
        self.models = {}
        self.tools = 0
        self.fingerprints = {}
        self.input = 0
        self.output = 0
        self.tool_failures = 0
        # 单次写满上限的次数：只用于告诉前端「本步被截断、可继续」，不参与终止判定。
        self.output_limited = 0
        # 最近一次请求的 (输入+输出)：上下文窗口约束的是这个，不是整轮累计。
        self.last_request = 0
        # 上一次请求贴到窗口上限了：下一次调用之前先问用户，而不是等上游报错。
        self.window_full = 0
        # 缓存分桶：只有提供方逐次报告这两个值时，命中率才有意义。
        # 缺一次就不出汇总，不拿部分数据凑一个百分比出来。
        self.cache_read = 0
        self.cache_write = 0
        self.cache_reported = 0

    def stop(self, reason):
        self.ctx.reason = reason
        raise RunStopped(reason)

    def pause(self, kind, reason=None, detail=None):
        raise BudgetPaused(kind, reason, detail)

    def used_counts(self):
        return {
            'model_calls': len(self.models),
            'tool_calls': self.tools,
            'output_tokens': self.output,
            'input_tokens': self.input,
            'last_request_tokens': self.last_request,
        }

    def per_request_output(self):
        """每次调用可用的输出上限；与已用总量无关，所以后面几步不会被前面写掉的额度拖累。"""
        return max(1, int(self.limits['output_tokens']))

    def begin_model(self):
        with self.lock:
            self.ctx.check()
            # 软期限：这一轮的时长用完了。别砍正在跑的调用，就在发下一次请求之前问一句。
            if time.monotonic() >= self.ctx.deadline:
                self.pause('deadline', 'deadline_exceeded', {'seconds': self.ctx.seconds})
            # 上下文窗口：上一轮请求已经贴顶，这一轮再发只会被上游打回来。
            # 交给用户决定是放宽窗口还是压缩历史，别拿一个 400 结束整个任务。
            if self.window_full:
                self.pause(
                    'total_tokens',
                    'total_tokens_exceeded',
                    {'last_request': self.last_request, 'window': self.limits['total_tokens']},
                )
            if len(self.models) >= self.limits['model_calls']:
                self.pause(
                    'model_calls',
                    'model_calls_exceeded',
                    {'used': len(self.models), 'limit': self.limits['model_calls']},
                )
            call_id = 'model-' + str(len(self.models) + 1)
            self.models[call_id] = None
            self.publish()
            return call_id

    def settle(self, call_id, usage):
        with self.lock:
            if self.models.get(call_id) is not None:
                return
            if usage and any(k in usage for k in ('input_tokens', 'output_tokens')):
                clean = {k: max(0, int(usage.get(k, 0))) for k in ('input_tokens', 'output_tokens')}
                details = usage.get('input_token_details') or {}
                if 'cache_read' in details or 'cache_creation' in details:
                    read = max(0, int(details.get('cache_read') or 0))
                    write = max(0, int(details.get('cache_creation') or 0))
                    self.cache_read += read
                    self.cache_write += write
                    self.cache_reported += 1
                    clean['cache_read'] = read
                    clean['cache_write'] = write
                self.models[call_id] = clean
                self.input += clean['input_tokens']
                self.output += clean['output_tokens']
                self.last_request = clean['input_tokens'] + clean['output_tokens']
                # 单次写满：记账并继续，不抛异常。下一步会重新拿到完整上限。
                if clean['output_tokens'] >= self.per_request_output():
                    self.output_limited += 1
            self.publish()
            # 只做标记，不在这里抛：这一轮模型回复刚拿到手，把它扔掉就是白烧一遍 token。
            # 真正询问用户发生在下一次 begin_model 的开头。
            window = int(self.limits['total_tokens'] or 0)
            if window and self.last_request >= window:
                self.window_full += 1

    def begin_tool(self, name, args):
        with self.lock:
            self.ctx.check()
            if time.monotonic() >= self.ctx.deadline:
                self.pause('deadline', 'deadline_exceeded', {'seconds': self.ctx.seconds})
            if self.tools >= self.limits['tool_calls']:
                self.pause(
                    'tool_calls', 'tool_calls_exceeded', {'used': self.tools, 'limit': self.limits['tool_calls']}
                )
            if name not in POLL:
                fingerprint = hashlib.sha256(
                    json.dumps([name, args], sort_keys=True, ensure_ascii=False).encode()
                ).hexdigest()
                # 同样的参数连调三次就是空转，不是额度问题，问用户也没意义——直接停（POLL 轮询类豁免，受 tool_calls 总上限兜底）。
                if self.fingerprints.get(fingerprint, 0) >= 3:
                    self.stop('repeated_tool_calls_exceeded')
                self.fingerprints[fingerprint] = self.fingerprints.get(fingerprint, 0) + 1
            self.tools += 1
            self.publish()

    def publish(self):
        calls = len(self.models)
        cache_complete = bool(calls) and self.cache_reported == calls
        # 命中率 = 缓存读 / 总提示词。input_tokens 在 Anthropic 口径里已含缓存读，
        # 所以分母直接用 input_tokens，别再乘一遍。
        hit_rate = round(self.cache_read / self.input * 100, 1) if cache_complete and self.input else None
        snapshot = {
            'model_calls': calls,
            'tool_calls': self.tools,
            'tool_failures': self.tool_failures,
            'usage_complete': bool(self.models) and all(x is not None for x in self.models.values()),
            'input_tokens': self.input,
            'output_tokens': self.output,
            'total_tokens': self.input + self.output,
            'missing_usage_calls': sum(x is None for x in self.models.values()),
            'cache_read_tokens': self.cache_read,
            'cache_write_tokens': self.cache_write,
            'cache_complete': cache_complete,
            'cache_hit_rate': hit_rate,
            'output_per_request': self.per_request_output(),
            'output_limited': self.output_limited,
            'last_request_tokens': self.last_request,
            'window_full': self.window_full,
        }
        if self.ctx.receipt is not None:
            self.ctx.receipt['budget'] = {'limits': self.limits, **snapshot}
            self.ctx.receipt['usage'] = {
                k: snapshot[k]
                for k in ('input_tokens', 'output_tokens', 'total_tokens', 'cache_read_tokens', 'cache_hit_rate')
            }
            if self.output_limited:
                self.ctx.receipt['output_limited'] = True
        return snapshot
