"""Request lifecycle owner; the existing LangChain stream remains the driver."""
import asyncio, contextvars, hashlib, inspect, json, os, time, uuid
from collections import deque
from contextlib import suppress
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from . import run_store, identity

current=contextvars.ContextVar('harness_runtime',default=None)
class RunStopped(RuntimeError):
    def __init__(self,reason):super().__init__(reason);self.reason=reason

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
    def __init__(self,kind,reason=None,detail=None):
        self.kind=kind;self.reason=reason or (str(kind)+'_exceeded');self.detail=detail or {}
        super().__init__(self.reason)


class PermissionPaused(RuntimeError):
    """工作区档位下的单条命令提权审批：复用现有 decision 通道挂起，由用户决定本次放行、记住前缀或拒绝。"""
    def __init__(self,command,cwd='',prefix=''):
        self.command=str(command or '');self.cwd=str(cwd or '');self.prefix=str(prefix or '')
        super().__init__('command_permission_required')

# 进程内的活动运行表：决策接口按 (project, run_id) 找回挂起中的 ctx。
# 单 uvicorn 进程，同一时刻一条运行只有一个 owner，不需要跨进程共享。
ACTIVE={}

class Rollover(RuntimeError):
    """这一轮该换轮了，不是任务结束。

    DSH 的做法是这样：agent 空闲时由 goal-round-driver 往会话里排一条 `<goal_round>`
    用户消息，模型由此「获得另一次推进目标的机会」，Round 编号 +1，上限由 goal 定义，
    到上限只记一个 blocker，不把任务判死。整条链路里没有「先把循环打断再问人」这一步。

    这里照抄这个思路：额度到头 -> 这一轮干净收尾 -> 自动开下一轮（新的 run，同一会话、
    同一 SSE 连接）-> 用一条 <auto_round> 消息把进度交接过去。所以调用次数用完、
    时长用尽都不再等于任务中断，只是换轮。
    """
    def __init__(self,reason,detail=None):
        self.reason=reason;self.detail=detail or {}
        super().__init__(reason)

# 这些原因都可以「换轮接着做」，而不是结束任务。
CONTINUABLE={'model_calls_exceeded','tool_calls_exceeded','deadline_exceeded',
             'total_tokens_exceeded','context_budget_exceeded'}

def rollover_prompt(index,limit,reason,plan=None,artifacts=None,note=''):
    """交接给下一轮的那条消息。照 DSH 的 goal_round 写：点明轮次、以实际产物为准、交代剩下什么。"""
    steps=(plan or {}).get('steps') or []
    lines=[]
    for at,step in enumerate(steps,1):
        status=step.get('status')
        mark='x' if status=='completed' else ('-' if status in ('blocked','failed') else ' ')
        lines.append('  [%s] %d. %s  （%s）'%(mark,at,step.get('title') or step.get('id') or '',status or 'pending'))
    files=[]
    for item in (artifacts or [])[:20]:
        name=item.get('name') or item.get('path') or item.get('id') or ''
        size=int(item.get('bytes') or item.get('size') or 0)
        files.append('  - '+str(name)+(('  '+str(max(1,round(size/1024)))+' KB') if size else ''))
    why={'model_calls_exceeded':'模型调用次数用完了','tool_calls_exceeded':'工具调用次数用完了',
         'deadline_exceeded':'这一轮的时长用完了','total_tokens_exceeded':'上下文贴到窗口上限了',
         'context_budget_exceeded':'上下文体积超预算了'}.get(reason,reason)
    body=(note or '').strip()
    return ('<auto_round>\nRound: %d/%d\n上一轮因为「%s」结束，但任务没有完成。这一轮在同一个会话里接着做，不要从头再来。\n\n'
            '进度快照：\n%s\n%s%s\n\n'
            '要求：\n'
            '1. 以工作区里的实际文件和工具结果为准，先读回已经写好的产物，不要重写已经完成的内容；\n'
            '2. 从第一个未完成的步骤接着做，每完成一步立刻用 record_step_result 记录；\n'
            '3. 不要重建计划；需要补步骤就在现有计划上追加；\n'
            '4. 这一轮做不完就停在干净的位置（已完成的落盘、步骤记录好），下一轮会自动接着来。\n'
            '</auto_round>')%(
        index,limit,why,
        ('\n'.join(lines) if lines else '  （还没有计划步骤记录）'),
        ('\n已落盘文件：\n'+'\n'.join(files) if files else ''),
        ('\n\n上一轮的交接说明：'+body[:600] if body else ''))

def enabled(project):
    """harness 现在是产品的默认引擎，legacy 退成兼容路径。

    之前是「只有 allowlist 里点名的项目才走 harness」，而 allowlist 默认空 ——
    结果这段更强的实现从未被执行过。根子在于 allowlist 这个机制本身不对：
    产品里的项目 id 是用户新建项目时才生成的，不可能预先写进启动脚本。

    现在的规则：
    - `HARNESS_RUNTIME_ENABLED=0` → 整体退回 legacy（应急开关）
    - `HARNESS_PROJECT_DENYLIST=a,b` → 点名排除个别项目
    - `HARNESS_PROJECT_ALLOWLIST=a,b` → 显式列了就只走列表（保留旧行为，测试用）
    - 都不设 → **所有项目走 harness**
    """
    if os.getenv('HARNESS_RUNTIME_ENABLED', 'true').lower() not in ('1', 'true'):
        return False
    denied = [item.strip() for item in os.getenv('HARNESS_PROJECT_DENYLIST', '').split(',') if item.strip()]
    if project in denied:
        return False
    allowed = [item.strip() for item in os.getenv('HARNESS_PROJECT_ALLOWLIST', '').split(',') if item.strip()]
    if allowed:
        return project in allowed
    return True

def encode(event):return 'data: '+json.dumps(event,ensure_ascii=False)+'\n\n'

# 停止原因先说人话：这几条都是「本轮结束、成果还在、可以继续」，不是失败也不是欠费。
REASON_TEXT={
    'output_tokens_exceeded':'本步已写到单次输出上限，已生成的内容与已落盘的文件都保留；说“继续”就在原处接着写。',
    'model_calls_exceeded':'本轮的模型调用次数用完了，已写好的文件与步骤记录都在；说“继续”接着往下做。',
    'tool_calls_exceeded':'本轮的工具调用次数用完了，已完成的产出都在；说“继续”接着做。',
    'total_tokens_exceeded':'单次请求的上下文超出了模型窗口，用 /compact 压缩历史后继续；已写的文件不会丢。',
    'repeated_tool_calls_exceeded':'同一个工具用同样的参数连调了 3 次，已停手；换个做法或说“继续”调整方案。',
    'deadline_exceeded':'本轮的时长用完了，已完成的产出都在；说“继续”接着做。',
    'client_disconnected':'连接断开了（页面刷新、切换项目或关掉了窗口），这一轮没跑完；重新发一次即可。',
    'user_cancelled':'已按你的要求停止。',
    'user_stopped_at_decision':'已按你的选择停下：计划、已完成步骤和已落盘的文件都保留，随时可以从这一步继续。',
    'decision_timeout':'等待你的决定超时了（没有人点选），已按“保存成果停下”处理；产出都在，说“继续”接着做。',
}
def reason_text(reason):return REASON_TEXT.get(reason,'本轮已停止（'+str(reason)+'）；已完成的产出都在，说“继续”接着做。')

# 这些原因的共同点是「成果保留、可以接着做」，不是失败：前端不要把它画成红色报错。
KEPT_REASONS={'output_tokens_exceeded','model_calls_exceeded','tool_calls_exceeded','deadline_exceeded',
              'total_tokens_exceeded','context_budget_exceeded','user_stopped_at_decision','decision_timeout'}

class Runtime:
    def __init__(self,project,payload,seconds=180):
        self.project=project;self.run_id=payload['id'];self.payload=payload;self.seconds=seconds
        self.deadline=time.monotonic()+seconds;self.reason=None
        # 硬期限晚于软期限：软期限到了先去问用户要不要续时间，硬期限才真的停。
        # 中间这段缓冲的意义是「不要一刀砍掉正在跑的那次模型调用」——砍掉就是白烧一遍 token。
        self.grace=float(os.getenv('WMD_DEADLINE_GRACE','120'))
        self.hard_deadline=self.deadline+self.grace
        self.receipt={'id':self.run_id,'session_id':payload['session_id'],'status':'failed','started_at':payload['started_at'],'steps':[],'plan':None,'summary':'','model':'','provider':'','tool_count':0,'history_count':0,'skill':'','evidence_scope':'准备阶段尚未取得分析结果','input_hash':payload['input_hash']}
        # 旁路事件：额度触顶的决策卡要在模型没吐任何东西的时候也能到前端，
        # 所以它走 outbox，由 stream() 的轮询循环负责发出去，不依赖驱动端产出。
        self.outbox=deque()
        self.paused=False
        self.decision=None
        self.decision_event=None
        self.decision_timeout=int(os.getenv('WMD_DECISION_TIMEOUT','1800'))
        self.grants=[]
        self._approved_commands=set()
        # 轮次：一条任务可以由多轮组成。撞额度时先换轮接着做，轮次用完了才问用户。
        self.round=int(payload.get('round') or 1)
        self.round_limit=int(os.getenv('WMD_MAX_ROUNDS','6'))
        self.carry_plan=None
        self.carry_artifacts=[]
        self.rounds=[]
        # 空转换轮计数：连续几轮没有任何推进就停止自动换轮，改成问人。
        self.stall=0
        self.progress_history=[]
        # 上下文体积预算的倍数：用户选「放宽窗口」时它跟着翻倍，否则放宽额度不解除条件，
        # 会变成同一个问题反复问同一件事。
        self.input_budget_scale=1.0
        from .budget import BudgetLedger
        self.budget=BudgetLedger(self)
    def check(self):
        if self.reason:raise RunStopped(self.reason)
        if time.monotonic()>=self.hard_deadline:self.reason='deadline_exceeded';raise RunStopped(self.reason)
        item=run_store.get(self.project,self.run_id)
        if not item or item['status'] in run_store.TERMINAL:self.reason='lease_expired';raise RunStopped(self.reason)
        if item.get('cancel_requested_at'):self.reason='user_cancelled';raise RunStopped(self.reason)
    def check_soft(self):
        """挂起期间用：只看取消/租约，不看期限——正在等用户回答，不能因为等得久就自己死掉。"""
        if self.reason:raise RunStopped(self.reason)
        item=run_store.get(self.project,self.run_id)
        if not item or item['status'] in run_store.TERMINAL:self.reason='lease_expired';raise RunStopped(self.reason)
        if item.get('cancel_requested_at'):self.reason='user_cancelled';raise RunStopped(self.reason)
    def emit(self,event):self.outbox.append(event)
    def drain(self):
        items=[]
        while self.outbox:items.append(self.outbox.popleft())
        return items
    def progress_note(self):
        """「已经做到哪儿了」——决策卡上必须写清代价，用户才知道停下会丢掉什么（答案是：几乎不丢）。"""
        receipt=self.receipt or {}
        steps=(receipt.get('plan') or {}).get('steps') or []
        parts=[]
        if steps:
            done=sum(1 for s in steps if s.get('status') in ('completed','blocked'))
            parts.append('已完成 '+str(done)+'/'+str(len(steps))+' 步')
        arts=receipt.get('artifacts') or []
        if arts:
            size=sum(int(a.get('bytes') or a.get('size') or 0) for a in arts)
            parts.append('产出 '+str(len(arts))+' 份文件'+(('（'+str(max(1,round(size/1024)))+' KB）') if size else ''))
        used=self.budget.used_counts()
        if used.get('model_calls'):parts.append('已用 '+str(used['model_calls'])+' 次模型调用')
        if used.get('tool_calls'):parts.append(str(used['tool_calls'])+' 次工具调用')
        return '，'.join(parts) or '这一步还没有可保留的产出'
    def decision_payload(self,kind,detail):
        detail=detail or {}
        used=self.budget.used_counts();limits=self.budget.limits
        kept=self.progress_note()
        if kind in ('model_calls','tool_calls'):
            name='模型调用' if kind=='model_calls' else '工具调用'
            limit=int(limits.get(kind) or 0);unit='次'
            title='本轮的'+name+'次数用完了'
            message='上限是 '+str(limit)+' 次，已经用完。'+kept+'。现在停在这一步，还没结束——接着做还是收工，你说了算。'
            options=[
                {'action':'extend','label':'再给 '+str(max(8,limit))+' 次，继续做完','hint':'额度翻倍；历史、计划、已落盘文件全部沿用，从当前这一步接着走，不重跑','recommended':True},
                {'action':'unlimited','label':'本轮不再限制'+name+'次数','hint':'只放开这一轮；下次提交仍按新上限开始'},
                {'action':'stop','label':'停下，保存成果','hint':'计划、已完成步骤和文件都保留，之后可以从这里继续'},
            ]
        elif kind=='rounds':
            rounds=int(self.round_limit or 1);extra=max(2,rounds)
            if self.stall>=2:
                title='连续几轮都没有新的进展'
                message=('已经自动换到第 '+str(self.round)+' 轮，但最近两轮没多完成一步、也没多落一个文件——'
                         '问题多半出在每轮额度太小（'+str(limits.get('model_calls'))+' 次模型调用），换轮解决不了。'
                         +kept+'。')
                options=[
                    {'action':'extend','label':'再给 '+str(extra)+' 轮试试','hint':'每轮拿回完整额度；计划和已完成步骤沿用','recommended':True},
                    {'action':'unlimited','label':'这条任务不再限制轮次','hint':'跑到做完为止；随时可以点停止'},
                    {'action':'stop','label':'停下，保存成果','hint':'产出都保留，之后可以换个做法继续'},
                ]
                return {'id':str(uuid.uuid4()),'kind':kind,'reason':str(detail.get('reason') or 'rounds_stalled'),
                        'title':title,'message':message,'used':used,
                        'limit':{k:int(v) for k,v in limits.items() if isinstance(v,(int,float))},
                        'elapsed_ms':run_store.now()-int(self.payload.get('started_at') or run_store.now()),
                        'options':options,'state':'pending','created_at':run_store.now()}
            title='已经连续跑了 '+str(self.round)+' 轮，轮次用满了'
            message=('为了不反复打断你，我一直在自动换轮接着做：现在到第 '+str(self.round)+'/'+str(rounds)+' 轮，'
                     '每轮的最大额度也用完了。'+kept+'。再给几轮就能接着往下做。')
            options=[
                {'action':'extend','label':'再给 '+str(extra)+' 轮，继续做完','hint':'每轮重新拿满额度；计划和已完成步骤一路沿用','recommended':True},
                {'action':'unlimited','label':'这条任务不再限制轮次','hint':'跑到做完为止；随时可以点停止'},
                {'action':'stop','label':'停下，保存成果','hint':'计划、已完成步骤和文件都保留，之后可以从这里继续'},
            ]
        elif kind=='command_permission':
            cmd=str(detail.get('command') or '')
            prefix=str(detail.get('prefix') or '')
            cwd=str(detail.get('cwd') or '')
            title='工作区权限下需要审批一条命令'
            message='智能体请求在工作区执行命令：`'+cmd[:240]+'`'+(('（目录：'+cwd+'）') if cwd else '')+'。高危规则与路径边界已校验通过。'
            options=[
                {'action':'allow_once','label':'仅本次允许执行','hint':'只放行这一条命令，不改变当前权限档位','recommended':True},
            ]
            if prefix:
                options.append({'action':'allow_prefix','label':'记住前缀「'+prefix+'」并执行','hint':'后续工作区内的单条 '+prefix+' 命令免确认（链式命令仍需确认）'})
            options.append({'action':'deny','label':'拒绝执行','hint':'不执行该命令，让智能体改用其他方式继续'})
        elif kind in ('deadline','seconds'):
            title='本轮的运行时长用完了'
            minutes=int(round(self.seconds/60)) or 1
            message='这一轮已经跑了 '+str(minutes)+' 分钟。'+kept+'。要不要再加时间？'
            options=[
                {'action':'extend','label':'再跑 '+str(minutes)+' 分钟','hint':'从当前进度接着做，不重跑','recommended':True},
                {'action':'unlimited','label':'本轮不再限制时长','hint':'跑到做完为止；随时可以点停止'},
                {'action':'stop','label':'停下，保存成果','hint':'计划、已完成步骤和文件都保留，之后可以从这里继续'},
            ]
        else:
            title='单次请求的上下文超出模型窗口'
            message=('这一次请求的输入加上输出已经贴到模型窗口上限，再往后模型会直接报错。'+kept+'。'
                     '要么放宽窗口继续，要么压缩历史后再继续。')
            options=[
                {'action':'extend','label':'放宽窗口，继续','hint':'把单次请求的上下文上限翻一倍，接着做','recommended':True},
                {'action':'unlimited','label':'本轮不再检查窗口','hint':'交给上游报错兜底；只在这一轮生效'},
                {'action':'stop','label':'停下，保存成果','hint':'产出都保留，之后压缩历史再继续'},
            ]
        return {'id':str(uuid.uuid4()),'kind':kind,'reason':str(detail.get('reason') or kind+'_exceeded'),
                'title':title,'message':message,'used':used,'detail':detail,
                'limit':{k:int(v) for k,v in limits.items() if isinstance(v,(int,float))},
                'elapsed_ms':run_store.now()-int(self.payload.get('started_at') or run_store.now()),
                'options':options,'state':'pending','created_at':run_store.now()}
    def approve_command_once(self,command):
        key=' '.join(str(command or '').split())
        if key:self._approved_commands.add(key)
    def is_command_approved_once(self,command):
        key=' '.join(str(command or '').split())
        if key in self._approved_commands:
            self._approved_commands.discard(key)
            return True
        return False
    def apply_grant(self,kind,action):
        """把用户的选择折算成新额度。返回改了哪几项，前端直接显示。"""
        led=self.budget;grant={}
        if action=='stop':return grant
        now=time.monotonic()
        if action=='unlimited':
            if kind=='model_calls':led.limits['model_calls']=10**6;grant['model_calls']=led.limits['model_calls']
            elif kind=='tool_calls':led.limits['tool_calls']=10**6;grant['tool_calls']=led.limits['tool_calls']
            elif kind=='rounds':self.round_limit=10**6;grant['rounds']=self.round_limit
            elif kind in ('deadline','seconds'):
                self.deadline=now+86400;self.hard_deadline=self.deadline+self.grace;grant['seconds']=86400
            else:
                led.limits['total_tokens']=10**9;grant['total_tokens']=led.limits['total_tokens']
                self.input_budget_scale=10**6;led.window_full=0
            return grant
        if kind=='model_calls':
            # 至少再多给 8 次：上限被设成很小（或 0）时，翻倍等于没放开，会原地反复问。
            led.limits['model_calls']=max(int(led.limits['model_calls'])*2,int(led.limits['model_calls'])+8)
            grant['model_calls']=led.limits['model_calls']
        elif kind=='rounds':
            # 「再加几轮」：不动当前轮额度（它已经用完了），只把轮次上限往上抬。
            self.round_limit=int(self.round_limit)+max(2,int(self.round_limit))
            grant['rounds']=self.round_limit
            if isinstance(getattr(self,'policy',None),dict):self.policy['rounds']=self.round_limit
        elif kind=='tool_calls':
            led.limits['tool_calls']=max(int(led.limits['tool_calls'])*2,int(led.limits['tool_calls'])+8)
            grant['tool_calls']=led.limits['tool_calls']
        elif kind in ('deadline','seconds'):
            self.deadline=now+self.seconds;self.hard_deadline=self.deadline+self.grace;grant['seconds']=self.seconds
        else:
            led.limits['total_tokens']=int(led.limits['total_tokens'])*2;grant['total_tokens']=led.limits['total_tokens']
            self.input_budget_scale*=2;led.window_full=0
        return grant
    def decide(self,action='continue',note=None):
        """决策接口调用它。返回 None 表示「没有待决策的事项」，重复点击不会二次放额度。"""
        decision=self.decision
        if not decision or decision.get('state')!='pending' or self.decision_event is None:return None
        action=str(action or 'extend').strip().lower()
        kind=decision.get('kind')
        if kind=='command_permission':
            if action not in ('allow_once','allow_prefix','deny','stop'):action='deny'
            grant={}
            if action=='allow_once':
                grant={'allow_once':True}
            elif action=='allow_prefix':
                prefix=str((decision.get('detail') or {}).get('prefix') or '')
                if prefix:
                    from app import permissions as perms
                    perms.add_command_allowlist(prefix)
                    grant={'command_prefix':prefix}
                else:
                    action='allow_once';grant={'allow_once':True}
            state='denied' if action in ('deny','stop') else 'resolved'
            resolved={**decision,'state':state,'chosen':action,'grant':grant,
                      'note':(note or '')[:200],'resolved_at':run_store.now()}
            self.decision=resolved
            self.grants.append({'kind':kind,'action':action,'grant':grant,'at':resolved['resolved_at']})
            if self.receipt is not None:
                self.receipt['decisions']=list(self.grants)
                self.receipt['decision']=resolved
            self.budget.publish()
            run_store.update(self.project,self.run_id,status='running',phase='running',decision=resolved)
            self.decision_event.set()
            return resolved
        if action in ('continue','retry'):action='extend'
        if action not in ('extend','unlimited','stop'):action='extend'
        grant=self.apply_grant(kind,action)
        resolved={**decision,'state':'stopped' if action=='stop' else 'resolved','chosen':action,
                  'grant':grant,'note':(note or '')[:200],'resolved_at':run_store.now()}
        self.decision=resolved
        self.grants.append({'kind':resolved.get('kind'),'action':action,'grant':grant,'at':resolved['resolved_at']})
        if self.receipt is not None:
            self.receipt['decisions']=list(self.grants)
            self.receipt['decision']=resolved
        self.budget.publish()
        # 用户点了「继续」：把状态改回 running，别让前端以为这条运行还在等
        if action!='stop':run_store.update(self.project,self.run_id,status='running',phase='running',decision=resolved)
        else:run_store.update(self.project,self.run_id,decision=resolved)
        self.decision_event.set()
        return resolved
    def can_rollover(self):return self.round<self.round_limit
    def progress_sig(self):
        """「这一轮到底推进了什么」。换轮必须用它兜底，否则额度设得太小会无限空转换轮。"""
        receipt=self.receipt or {}
        steps=(receipt.get('plan') or {}).get('steps') or []
        done=sum(1 for s in steps if s.get('status') in ('completed','blocked'))
        return (done,len(receipt.get('artifacts') or []),int(receipt.get('tool_count') or 0))
    async def on_budget_pause(self,pause):
        """额度到顶时的分叉点：还能换轮就换轮，轮次也用满了才把决定交给用户。

        顺序很重要——先换轮（无人值守地接着做），最后才问人。反过来就变成
        「一撞上限就停下来等人点」，那正是要改掉的毛病。
        """
        if pause.reason in CONTINUABLE:
            # 连续两轮什么都没推进（没多完成一步、没多落一个文件、没多跑一个工具），
            # 说明「换轮」解决不了问题（多半是每轮额度太小），再换就是空转烧钱。
            if self.can_rollover() and self.stall<2:raise Rollover(pause.reason,pause.detail)
            # 轮次和额度一起用完了，或换轮已经不产生进展：问用户要不要再来几轮。
            await self.request_decision('rounds',pause.reason,pause.detail)
            return
        await self.request_decision(pause.kind,pause.reason,pause.detail)
    def round_summary(self):
        """交给下一轮/前端的一轮摘要：轮号、用掉多少、停在哪。"""
        receipt=self.receipt or {}
        used=self.budget.used_counts()
        return {'round':self.round,'run_id':self.run_id,'reason_code':self.reason,
                'reason_short':{'model_calls_exceeded':'模型调用次数用完','tool_calls_exceeded':'工具调用次数用完',
                                'deadline_exceeded':'这一轮时长用完','total_tokens_exceeded':'上下文贴到窗口上限',
                                'context_budget_exceeded':'上下文体积超预算'}.get(self.reason,self.reason),
                'model_calls':used.get('model_calls'),'tool_calls':used.get('tool_calls'),
                'output_tokens':self.budget.output,'status':receipt.get('status'),
                'plan':receipt.get('plan'),'artifacts':receipt.get('artifacts') or [],
                'duration_ms':(receipt.get('finished_at') or run_store.now())-(receipt.get('started_at') or run_store.now())}
    async def request_decision(self,kind,reason=None,detail=None):
        """挂起等一个决定。这是「不立即结束循环」的全部实现。"""
        if self.decision_event is None:self.decision_event=asyncio.Event()
        self.decision_event.clear()
        decision=self.decision_payload(kind,{**(detail or {}),'reason':reason})
        self.decision=decision;self.paused=True
        run_store.update(self.project,self.run_id,status='awaiting_decision',phase='awaiting_decision',decision=decision)
        run_store.renew(self.project,self.run_id,max(120,int(self.seconds)))
        self.emit({'type':'budget_decision','decision':decision})
        started=time.monotonic();beats=0
        try:
            while not self.decision_event.is_set():
                try:await asyncio.wait_for(self.decision_event.wait(),timeout=2)
                except asyncio.TimeoutError:pass
                if self.decision_event.is_set():break
                beats+=1
                if beats%15==0:run_store.renew(self.project,self.run_id,max(120,int(self.seconds)))
                self.check_soft()
                if time.monotonic()-started>=self.decision_timeout:
                    self.decision={**decision,'state':'timeout'}
                    self.reason='decision_timeout'
                    raise RunStopped(self.reason)
        finally:
            self.paused=False
        resolved=self.decision or {}
        if kind=='command_permission' and resolved.get('state')=='denied':
            self.emit({'type':'budget_decision_resolved','decision':resolved})
            return resolved
        if resolved.get('state')=='stopped':
            self.reason='user_stopped_at_decision';raise RunStopped(self.reason)
        if resolved.get('state')!='resolved':
            self.reason='decision_missing';raise RunStopped(self.reason)
        self.emit({'type':'budget_decision_resolved','decision':resolved})
        return resolved
    async def request_command_approval(self,command,cwd='',prefix=''):
        resolved=await self.request_decision(
            'command_permission','command_permission_required',
            {'command':command,'cwd':cwd,'prefix':prefix},
        )
        approved=resolved.get('state')=='resolved' and resolved.get('chosen') in ('allow_once','allow_prefix')
        return {'approved':approved,'action':resolved.get('chosen','deny'),'prefix':prefix}
    async def guarded(self,awaitable):
        task=asyncio.ensure_future(awaitable)
        try:
            while True:
                self.check()
                done,_=await asyncio.wait({task},timeout=min(.15,max(.02,self.hard_deadline-time.monotonic())))
                if done:
                    result=task.result();self.check();return result
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError,Exception):await task
    def receipt_status(self,receipt):
        if self.reason:
            if self.reason=='output_tokens_exceeded':
                # 单次输出写满 = 这一步正常结束，不是任务失败：已生成的内容、已落盘的文件、
                # 已完成的计划步骤全部保留，用户点「继续任务」就能接着写（对齐 DSH 的 max-tokens）。
                receipt['status']='partial'
                receipt['output_limited']=True
            elif self.reason in ('user_cancelled','client_disconnected'):
                receipt['status']='cancelled'
            elif self.reason in ('user_stopped_at_decision','decision_timeout','decision_missing'):
                # 用户选择「停下保存」/等决策超时：不是失败，是「到此为止、成果照收」。
                receipt['status']='partial'
            elif receipt.get('rolled_over'):
                # 换轮：这一轮按额度结束，但任务在下一轮继续，所以这一轮是「部分完成」。
                receipt['status']='partial'
            elif self.reason.endswith('exceeded'):
                receipt['status']='budget_exceeded'
            elif self.reason in ('resume_write_blocked','tool_not_allowed','skill_revoked'):
                receipt['status']='blocked'
            else:
                receipt['status']='interrupted'
        if self.decision:receipt['decision']=self.decision
        if self.grants:receipt['decisions']=list(self.grants)
        self.budget.publish()
        status=receipt.get('status','failed')
        if status=='running':status='partial'   # 走到收尾还没有终态，只能算「部分完成」
        receipt['status']=status
        receipt['outcome']='succeeded' if status=='completed' else status
        receipt['reason_code']=self.reason or receipt.get('reason_code') or ('response_generated' if status=='completed' else 'execution_failed')
        receipt['finished_at']=receipt.get('finished_at') or run_store.now()
        receipt['duration_ms']=receipt['finished_at']-receipt.get('started_at',self.payload['started_at'])
        receipt['engine_version']='harness/2.0'
        return receipt
    def finish(self):
        ACTIVE.pop((self.project,self.run_id),None)
        receipt=self.receipt_status(self.receipt or {'status':'failed'})
        payload=run_store.update(self.project,self.run_id,status=receipt['outcome'],phase='finished',outcome=receipt['outcome'],reason_code=receipt['reason_code'],finished_at=run_store.now(),execution=receipt)
        return run_store.append_event(self.project,self.run_id,{'type':'run_finished','status':payload['status'],'reason_code':payload['reason_code'],'execution':receipt})
    def persist(self,event):return encode(run_store.append_event(self.project,self.run_id,event))

def _prepare_accepts_req(prepare):
    """prepare 现在要接收这一轮的请求（换轮会换请求体）。旧的两参/零参写法继续支持。"""
    try:params=list(inspect.signature(prepare).parameters.values())
    except (TypeError,ValueError):return True
    return len([p for p in params if p.kind in (p.POSITIONAL_ONLY,p.POSITIONAL_OR_KEYWORD)])>0


async def _open_round(req,project,prepare,policy,index,parent=None,checkpoint=None):
    """开一轮：认领一条 run、装上额度、跑准备阶段，返回 (ctx, response)。

    第一轮用调用方给的 req；后续轮次把正文换成 <auto_round> 交接消息，
    client_request_id 换成新的——对客户端来说是同一条任务，对账本来说是新一轮。
    """
    round_req=req;accepts=_prepare_accepts_req(prepare)
    if index>1:
        plan=(parent.receipt or {}).get('plan')
        artifacts=(parent.receipt or {}).get('artifacts') or []
        round_req=req.model_copy(update={
            'client_request_id':str(uuid.uuid4()),
            'parent_run_id':parent.run_id,
            'text':rollover_prompt(index,parent.round_limit,parent.reason,plan,artifacts,
                                   note=getattr(parent,'rollover_note',''))})
    fingerprint=hashlib.sha256(json.dumps(round_req.model_dump(exclude={'client_request_id'}),ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    try:payload,created=run_store.claim(project,round_req.session_id,round_req.client_request_id or str(uuid.uuid4()),fingerprint,seconds=policy['seconds'],principal=identity.current.get())
    except run_store.Conflict as exc:raise HTTPException(409,{'message':str(exc),'run_id':exc.run_id})
    if not created:raise HTTPException(409,{'message':'这一轮已经在执行','run_id':payload['id']})
    ctx=Runtime(project,payload,seconds=policy['seconds'])
    ctx.resume_checkpoint=checkpoint if index==1 else None
    ctx.model_timeout=policy['model_timeout'];ctx.policy=policy
    ctx.budget.limits.update(model_calls=policy['model_calls'],tool_calls=policy['tool_calls'])
    if policy.get('output_tokens'):ctx.budget.limits['output_tokens']=int(policy['output_tokens'])
    ctx.round=index;ctx.round_limit=int(policy.get('rounds') or ctx.round_limit)
    if parent is not None:
        # 计划与产出交接给新轮：不清空、不重跑。但不走 checkpoint 的只读限制——
        # 续轮是要接着写的，只读限制是给「人工核对后恢复」用的。
        ctx.carry_plan=(parent.receipt or {}).get('plan')
        ctx.carry_artifacts=(parent.receipt or {}).get('artifacts') or []
        # rounds 只留最近 20 条：留全量会让每轮的 payload 越滚越大。
        ctx.rounds=(list(parent.rounds)+[parent.round_summary()])[-20:]
        history=list(parent.progress_history)+[parent.progress_sig()]
        # 连着两轮签名相同 = 换轮没带来推进，记一次空转。
        stalled=len(history)>=2 and history[-1]==history[-2]
        ctx.stall=(parent.stall+1) if stalled else 0
        ctx.progress_history=history[-6:]
    ACTIVE[(project,ctx.run_id)]=ctx
    current.set(ctx)
    run_store.update(project,ctx.run_id,original_request=round_req.model_dump(),
                     parent_run_id=getattr(round_req,'parent_run_id',None),
                     execution_policy=policy,round=index,round_limit=ctx.round_limit,rounds=ctx.rounds,
                     status='preparing',phase='preparing')
    try:
        response=await ctx.guarded(prepare(round_req) if accepts else prepare())
    except BaseException as exc:
        if isinstance(exc,asyncio.CancelledError):ctx.reason=ctx.reason or 'client_disconnected'
        public_error=exc.detail if isinstance(exc,HTTPException) and isinstance(exc.detail,str) else '任务准备未完成，请检查配置或取消状态。'
        ctx.receipt['error']=public_error
        ctx.persist({'type':'error','message':public_error})
        ctx.finish()
        if isinstance(exc,RunStopped):raise HTTPException(409,{'message':'任务准备已停止','run_id':ctx.run_id,'reason_code':exc.reason})
        if isinstance(exc,HTTPException):raise HTTPException(exc.status_code,{'message':public_error,'run_id':ctx.run_id})
        if isinstance(exc,asyncio.CancelledError):raise
        raise HTTPException(503,{'message':public_error,'run_id':ctx.run_id})
    run_store.update(project,ctx.run_id,status='running',phase='running')
    return ctx,response


async def execute(req,project,prepare):
    from . import recovery
    checkpoint=None
    if getattr(req,'parent_run_id',None):
        parent,checkpoint=recovery.load(project,req.parent_run_id)
        original={k:v for k,v in parent.get('original_request',{}).items() if k not in ('client_request_id','parent_run_id')}
        if req.model_dump(exclude={'client_request_id','parent_run_id'})!=original:raise HTTPException(409,'恢复参数必须与原运行一致，请新建任务修改配置')
    from .policy import profile
    policy=profile(req)
    # 同一个请求编号又来了：直接把已有事件重放一遍，绝不重复执行一遍。
    if req.client_request_id:
        body=run_store.find_request(project,req.session_id,req.client_request_id)
        if body:
            if body.get('input_hash')!=hashlib.sha256(json.dumps(req.model_dump(exclude={'client_request_id'}),ensure_ascii=False,sort_keys=True).encode()).hexdigest():
                raise HTTPException(409,{'message':'同一请求编号不能用于不同内容','run_id':body['id']})
            if body['status'] not in run_store.TERMINAL:raise HTTPException(409,{'message':'请求已经在执行','run_id':body['id']})
            async def replay():
                after=0
                while True:
                    items=run_store.events(project,body['id'],after,100)
                    if not items:break
                    for item in items:
                        after=item['sequence'];yield encode(item)
            return StreamingResponse(replay(),media_type='text/event-stream',headers={'X-Agent-Run-Id':body['id']})
    ctx,response=await _open_round(req,project,prepare,policy,1,checkpoint=checkpoint)

    async def stream():
        holder={'ctx':ctx,'response':response}
        index=1
        while True:
            cur=holder['ctx'];res=holder['response']
            iterator=res.body_iterator.__aiter__();step=None;rollover=None
            try:
                while True:
                    if step is None:step=asyncio.ensure_future(anext(iterator))
                    # 轮询而不是死等：额度到顶时驱动端什么都不会吐（这次请求还没发出去），
                    # 换轮的交接事件、决策卡走的都是旁路，必须在同一时刻就送到前端。
                    while True:
                        for item in cur.drain():yield cur.persist(item)
                        if cur.paused:
                            await asyncio.sleep(.1);continue
                        cur.check()
                        done,_=await asyncio.wait({step},timeout=.1)
                        if done:break
                    try:raw=step.result()
                    except StopAsyncIteration:break
                    finally:step=None
                    text=raw.decode() if isinstance(raw,bytes) else raw
                    # Existing driver emits exactly one JSON SSE record per item.
                    for block in text.strip().split('\n\n'):
                        if block.startswith('data: '):yield cur.persist(json.loads(block[6:]))
            except Rollover as exc:
                rollover=exc
            except RunStopped as exc:
                cur.reason=exc.reason
                # 不要再拼「任务已停止：<machine_code>。」这种前缀：用户关心的是「停在哪、还留了什么」。
                yield cur.persist({'type':'error','message':reason_text(exc.reason),'reason_code':exc.reason,
                                   'kept':exc.reason in KEPT_REASONS})
            except (asyncio.CancelledError,GeneratorExit):
                cur.reason=cur.reason or 'client_disconnected';raise
            finally:
                if step is not None and not step.done():
                    step.cancel()
                    with suppress(asyncio.CancelledError,Exception):await step
                if cur.decision_event is not None and not cur.decision_event.is_set():cur.decision_event.set()
                # 关掉这一轮的驱动源：它在自己的 finally 里释放会话锁，下一轮才拿得到。
                with suppress(asyncio.CancelledError,Exception):await iterator.aclose()
            if rollover is None:
                # 收尾事件必须发出去：前端靠它把这一轮标成结束（换轮时不发旧的，只发最后一轮）。
                terminal=cur.finish()
                yield encode(terminal)
                break
            # ---- 换轮：这一轮干净收尾，下一轮在同一条连接上接着跑 ----
            cur.reason=rollover.reason
            cur.receipt['rolled_over']=True
            cur.receipt['rollover_reason']=rollover.reason
            cur.finish()
            previous=cur.round_summary();previous['reason_text']=reason_text(rollover.reason)
            index+=1
            try:nxt,nres=await _open_round(req,project,prepare,policy,index,parent=cur)
            except HTTPException as exc:
                detail=exc.detail if isinstance(exc.detail,dict) else {'message':str(exc.detail)}
                yield cur.persist({'type':'error','message':'换轮失败：'+str(detail.get('message') or ''),
                                   'reason_code':'rollover_failed','kept':True})
                break
            holder={'ctx':nxt,'response':nres}
            yield nxt.persist({'type':'round_started','round':index,'round_limit':nxt.round_limit,
                               'previous':previous,'previous_run_id':cur.run_id,'run_id':nxt.run_id})
    return StreamingResponse(stream(),media_type='text/event-stream',headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no','X-Agent-Run-Id':ctx.run_id})

async def operation(req,project,sid,kind,execute_operation):
    fingerprint=hashlib.sha256(json.dumps({'kind':kind,**req.model_dump(exclude={'client_request_id'})},sort_keys=True).encode()).hexdigest()
    try:payload,created=run_store.claim(project,sid,req.client_request_id or str(uuid.uuid4()),fingerprint)
    except run_store.Conflict as exc:raise HTTPException(409,{'message':str(exc),'run_id':exc.run_id})
    if not created:
        if payload['status']=='succeeded':return payload['result']
        raise HTTPException(409,{'message':'操作已经存在，请查看运行状态','run_id':payload['id']})
    ctx=Runtime(project,payload);ctx.receipt={'id':ctx.run_id,'session_id':sid,'status':'running','started_at':payload['started_at'],'operation':kind}
    token=current.set(ctx)
    run_store.update(project,ctx.run_id,status='running',phase=kind)
    try:
        result=await ctx.guarded(execute_operation())
        result={**result,'run_id':ctx.run_id}
        ctx.receipt.update(status='completed',finished_at=run_store.now())
        run_store.update(project,ctx.run_id,result=result)
        return result
    except asyncio.CancelledError:
        ctx.reason=ctx.reason or 'client_disconnected';raise
    finally:
        if ctx.receipt['status']=='running':ctx.receipt['status']='failed'
        ctx.finish();current.reset(token)


from contextlib import asynccontextmanager
@asynccontextmanager
async def lifespan(app):
    run_store.sweep()
    try:
        from app import spill
        spill.purge()
    except Exception:  # 清理失败不能挡住启动
        pass
    yield
