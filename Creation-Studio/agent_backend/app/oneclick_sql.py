"""SQL-owned production tasks; files are imported only by explicit request."""
import hashlib
import json
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import Field
from app import project_files
from app.oneclick import Begin, TaskInfo, NewEpisode, WorkflowEdit, Convert

SCHEMA = '''
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS production_tasks(id TEXT PRIMARY KEY,title TEXT NOT NULL,summary TEXT NOT NULL,chapter_count INTEGER NOT NULL,cover TEXT NOT NULL,mode TEXT NOT NULL,parameters TEXT NOT NULL,created_at REAL NOT NULL,updated_at REAL NOT NULL,deleted_at REAL);
CREATE TABLE IF NOT EXISTS production_episodes(task_id TEXT NOT NULL,episode_id TEXT NOT NULL,title TEXT NOT NULL,source TEXT NOT NULL DEFAULT '',PRIMARY KEY(task_id,episode_id),FOREIGN KEY(task_id) REFERENCES production_tasks(id));
CREATE TABLE IF NOT EXISTS production_documents(task_id TEXT NOT NULL,episode_id TEXT NOT NULL,name TEXT NOT NULL,content TEXT NOT NULL,PRIMARY KEY(task_id,episode_id,name),FOREIGN KEY(task_id,episode_id) REFERENCES production_episodes(task_id,episode_id));
CREATE TABLE IF NOT EXISTS production_steps(task_id TEXT NOT NULL,episode_id TEXT NOT NULL,stage TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(task_id,episode_id,stage),FOREIGN KEY(task_id,episode_id) REFERENCES production_episodes(task_id,episode_id));
'''
DOCS={'script':'剧本.md','board':'分镜.md','prompts':'视频提示词.md','json':'视频任务参数.json'}

@contextmanager
def database(project):
    root=project_files.project_root(project).resolve(strict=True)
    folder=root/'project'
    if folder.is_symlink():raise HTTPException(403,'项目目录不可用')
    folder.mkdir(exist_ok=True)
    file=folder/'production.sqlite'
    if file.is_symlink():raise HTTPException(403,'数据库路径不可用')
    for suffix in ('-wal','-shm'):
        if Path(str(file)+suffix).is_symlink():raise HTTPException(403,'数据库附件路径不可用')
    db=sqlite3.connect(file,timeout=10)
    db.row_factory=sqlite3.Row
    try:
        db.executescript(SCHEMA)
        with db:yield db
    finally:db.close()

def task(db,cid):
    row=db.execute('SELECT * FROM production_tasks WHERE id=? AND deleted_at IS NULL',(cid,)).fetchone()
    if not row:raise HTTPException(404,'任务不存在或已删除')
    return dict(row)

def episode(db,cid,eid):
    task(db,cid)
    row=db.execute('SELECT * FROM production_episodes WHERE task_id=? AND episode_id=?',(cid,eid)).fetchone()
    if not row:raise HTTPException(404,'剧集不存在')
    return dict(row)

def state_of(db,cid):
    info=task(db,cid)
    rows=[dict(r) for r in db.execute('SELECT episode_id AS id,title FROM production_episodes WHERE task_id=? ORDER BY CAST(substr(episode_id,3) AS INTEGER)',(cid,))]
    return {'exists':True,'info':{'title':info['title'],'summary':info['summary'],'cover':info['cover'],'chapterCount':info['chapter_count'],'mode':info['mode']},'series':{'title':info['title'],'episodes':rows},'parameters':json.loads(info['parameters'])}

def workflow_of(db,cid,eid):
    ep=episode(db,cid,eid)
    values={r['stage']:json.loads(r['payload']) for r in db.execute('SELECT stage,payload FROM production_steps WHERE task_id=? AND episode_id=? ORDER BY stage',(cid,eid))}
    raw=json.dumps(values,ensure_ascii=False,sort_keys=True).encode()
    documents={k:r['content'] for r in db.execute('SELECT name,content FROM production_documents WHERE task_id=? AND episode_id=?',(cid,eid)) for k,n in DOCS.items() if n==r['name']}
    return {'values':values,'version':hashlib.sha256(raw).hexdigest(),'source':ep['source'],'documents':documents}

def split_text(text,novel=True):
    chapter = r'第[一二三四五六七八九十百千万零〇两0-9]+[章节回]'
    novel_heading = rf'^#{{1,6}}[ \t]*{chapter}[^\n]*$|^[ \t]*{chapter}(?:[ \t：:、.·-][^\n]*)?$'
    pattern = rf'(?={novel_heading})' if novel else r'(?=^#{0,3}\s*(?:第[一二三四五六七八九十百千万零〇两0-9]+集|EP[0-9]{3,}(?![0-9-]))[^\n]*$)'
    parts=[p.strip() for p in re.split(pattern,text,flags=re.M) if p.strip()]
    if len(parts)>1 and not re.match(pattern,parts[0],flags=re.M):
        parts[1]=parts[0]+chr(10)*2+parts[1];parts.pop(0)
    return parts

def create(db,body):
    info=TaskInfo(title=body.title,summary=body.summary,chapterCount=body.chapterCount,cover=body.cover).checked()
    if body.mode not in ('idea','novel','script'):raise HTTPException(422,'无效模式')
    if body.mode!='idea' and (body.text.strip() or not body.files):raise HTTPException(422,'请上传小说或剧本文件')
    if body.mode=='idea' and not body.text.strip():raise HTTPException(422,'请填写灵感')
    if sum(len(f.content) for f in body.files)+len(body.text)>12000000:raise HTTPException(413,'输入过大')
    cid='cr-'+uuid.uuid4().hex;now=time.time()
    params={**body.parameters}
    if body.mode=='idea':params['inspiration']=body.text
    db.execute('INSERT INTO production_tasks VALUES(?,?,?,?,?,?,?,?,?,NULL)',(cid,info['title'],info['summary'],info['chapterCount'],info['cover'],body.mode,json.dumps(params,ensure_ascii=False),now,now))
    grouped={};index=0
    for f in body.files:
        name=f.name.replace(chr(92),'/')
        if name.startswith('/') or ':' in name or any(p in ('.','..') for p in name.split('/')):raise HTTPException(422,'文件路径无效')
        canonical=re.search(r'(EP[0-9]{3,})/(剧本|视觉设定|分镜|图片提示词|视频提示词)\.md$',name)
        if canonical:
            eid=canonical[1];item=grouped.setdefault(eid,{'title':eid,'source':'','docs':{}})
            if canonical[2]+'.md' in item['docs']:raise HTTPException(422,'同一集出现重复文档')
            item['docs'][canonical[2]+'.md']=f.content
            continue
        for part in split_text(f.content,body.mode=='novel'):
            index+=1;eid=f'EP{index:03d}'
            if eid in grouped:raise HTTPException(422,'输入剧集编号重复')
            heading=next((line for line in part.splitlines() if re.match(r'^#{0,3}\s*(?:第[一二三四五六七八九十百千万零〇两0-9]+[章节回集]|EP[0-9]{3,})',line)),part.splitlines()[0])
            title=heading.lstrip('# ').strip()[:100] or Path(name).stem
            grouped[eid]={'title':title,'source':part if body.mode=='novel' else '', 'docs':{'剧本.md':part} if body.mode=='script' else {}}
    if body.mode!='idea' and not grouped:raise HTTPException(422,'上传文件中没有可用正文')
    for eid,item in grouped.items():
        db.execute('INSERT INTO production_episodes VALUES(?,?,?,?)',(cid,eid,item['title'],item['source']))
        for name,content in item['docs'].items():db.execute('INSERT INTO production_documents VALUES(?,?,?,?)',(cid,eid,name,content))
    return {'id':cid,**state_of(db,cid)}

def episode_of(db,cid,eid):
    from app.oneclick import canonical
    ep=episode(db,cid,eid)
    docs={r['name']:r['content'] for r in db.execute('SELECT name,content FROM production_documents WHERE task_id=? AND episode_id=?',(cid,eid))}
    try:board=canonical.views.parse_storyboard(docs['分镜.md']) if docs.get('分镜.md') else {'shots':[]}
    except ValueError:board={'shots':[]}
    try:prompts=canonical.views.parse_video_prompts(docs['视频提示词.md']) if docs.get('视频提示词.md') else []
    except ValueError:prompts=[]
    return {'id':eid,'title':ep['title'],'source':ep['source'],'docs':{n:'sql:'+n for n in docs},'board':board,'videoPrompts':prompts,'workflow':workflow_of(db,cid,eid)}


BOARD_FORMAT = """工作台输出协议优先于技能的排版要求，技能的剧情、分组、节拍和时长规则照常执行。
仅输出一个 JSON 对象，不加代码围栏或说明。结构：
{"version":1,"groups":[{"id":"G01","scene":"场景","duration":15,"continuity":"剧情承接",
"details":"人物状态、空间、道具及其他整组信息","shots":[{"id":"S01","start":0,"end":4.5,
"camera":"景别和运镜","action":"画面动作","sound":"完整对白和声音","details":"快切节拍及其余镜头信息"}]}]}。
组内时间以秒计，从0开始连续排列，最后一镜结束时间等于组时长，组时长最多15秒。
组号唯一，镜号在组内唯一。所有文本字段都填字符串，无内容填空字符串。
保留技能要求的完整信息，使用 details 承接未单列的内容。优化时保留相同 JSON 结构。"""


def parse_board(text):
    import math

    def number(value):
        return type(value) in (float, int) and math.isfinite(value)

    try:
        doc = json.loads(text)
        groups = doc['groups']
        if doc['version'] != 1 or not isinstance(groups, list) or not groups:
            raise ValueError()
        group_ids = set()
        for group in groups:
            if (any(not isinstance(group[k], str) for k in ('id', 'scene', 'continuity', 'details'))
                    or not group['id'].strip() or group['id'] in group_ids
                    or not number(group['duration']) or not 0 < group['duration'] <= 15
                    or not isinstance(group['shots'], list) or not group['shots']):
                raise ValueError()
            group_ids.add(group['id'])
            shot_ids = set()
            end = 0
            for shot in group['shots']:
                if (any(not isinstance(shot[k], str) for k in ('id', 'camera', 'action', 'sound', 'details'))
                        or not shot['id'].strip() or shot['id'] in shot_ids
                        or not number(shot['start']) or not number(shot['end'])
                        or abs(shot['start'] - end) > 0.001 or shot['end'] <= shot['start']):
                    raise ValueError()
                shot_ids.add(shot['id'])
                end = shot['end']
            if abs(end - group['duration']) > 0.001:
                raise ValueError()
        return doc
    except (ValueError, KeyError, TypeError, OverflowError):
        raise HTTPException(422, '分镜 JSON 无效，请检查组号、镜号、字段和连续时长') from None


class WorkflowConvert(Convert):
    prompt_group_ids: list[str] | None = Field(default=None, max_length=1000)
    prompt_draft: str = Field(default='', max_length=200000)


def parse_prompt_rows(source, expected_ids=None):
    try:
        doc = json.loads(source)
        rows = doc['groups']
        if type(doc['version']) is not int or doc['version'] != 1 or not isinstance(rows, list):
            raise ValueError()
        ids = set()
        for row in rows:
            group_id, prompt = row['id'], row['prompt']
            if (set(row) != {'id', 'prompt'} or not isinstance(group_id, str)
                    or not group_id.strip() or group_id in ids
                    or not isinstance(prompt, str) or not prompt.strip()):
                raise ValueError()
            ids.add(group_id)
        if expected_ids is not None and ids != set(expected_ids):
            raise ValueError()
        return rows
    except (ValueError, KeyError, TypeError):
        raise HTTPException(422, '提示词 JSON 无效，或返回的分镜组与本次请求不一致') from None


def selected_standard_prompt_skill(skill):
    return skill in ('plugin:dir:5-分镜剧本转分镜提示词', '5-分镜剧本转分镜提示词')


def build_batch(source, root, eid, settings):
    from runpy import run_path
    from types import SimpleNamespace

    skill = Path(__file__).resolve().parents[1] / 'skills' / '6-分镜提示词转批量任务格式'
    builder = run_path(str(skill / 'scripts' / 'build_tasks.py'))
    # Skill 5 wraps each video group in its own OUTPUT block.
    normalized = re.sub(
        r'^[ 	]*_::~OUTPUT_(START|END)::~_[ 	]*$',
        lambda match: '*::~OUTPUT_' + match[1] + '::~*',
        source.replace(chr(13) + chr(10), chr(10)), flags=re.M,
    )
    records = builder['split_records'](normalized)
    if not records:
        raise HTTPException(422, '没有读到标准分镜提示词分组，请用技能 5 转换并保存后重试')
    root = root.resolve()
    assets = root / 'assets' / '素材'
    char_dir = assets / '人物'
    ratio = str(settings.get('ratio') or '16:9').split()[0].replace('：', ':')
    if ratio not in builder['RATIOS']:
        raise HTTPException(422, '项目画幅不在批量任务支持范围内')
    episode_label = f'第{int(eid[2:])}集'

    def images(folder):
        if not folder.resolve().is_relative_to(root):
            return []
        return [p for p in builder['list_images'](folder)
                if p.resolve().is_relative_to(root) and builder['in_episode'](p, folder, episode_label)]

    mapping_file = skill / 'mapping.json'
    mapping = json.loads(mapping_file.read_text(encoding='utf-8-sig')) if mapping_file.is_file() else {}
    # Only project-owned paths can enter the task form.
    mapping.pop('character_pins', None)
    options = SimpleNamespace(char_dir=char_dir, ratio=ratio, title_prefix=episode_label + '-镜头',
                              pad=2, start_at=1)
    items, warnings, errors = builder['build_items'](
        records, options, mapping, images(char_dir), images(assets / '场景'))
    if errors:
        raise HTTPException(422, '；'.join(errors))
    return {'version': 1, 'items': items, 'warnings': warnings}


def router_for(project_dependency):
    router=APIRouter(prefix='/agent/oneclick',tags=['oneclick-sql'])
    from app.oneclick_upload import upload_router
    router.include_router(upload_router(project_dependency))

    @router.get('/projects')
    def projects(project=Depends(project_dependency)):
        with database(project) as db:
            items=[]
            for r in db.execute('SELECT * FROM production_tasks WHERE deleted_at IS NULL ORDER BY updated_at DESC'):
                item=dict(r);cid=item['id']
                count=db.execute('SELECT COUNT(*) FROM production_episodes WHERE task_id=?',(cid,)).fetchone()[0]
                counts={r['name']:r['n'] for r in db.execute('SELECT name,COUNT(*) AS n FROM production_documents WHERE task_id=? AND length(trim(content))>0 GROUP BY name',(cid,))}
                items.append({'id':cid,'title':item['title'],'summary':item['summary'],'cover':item['cover'],'chapterCount':item['chapter_count'],'mode':item['mode'],'parameters':json.loads(item['parameters']),'episodeCount':count,'scriptCount':counts.get('剧本.md',0),'boardCount':counts.get('分镜.md',0),'promptCount':counts.get('视频提示词.md',0),'updatedAt':item['updated_at']})
            return {'items':items}

    @router.get('/projects/{cid}/asset-links')
    def project_asset_links(cid: str, project=Depends(project_dependency)):
        from app.oneclick_asset_links import asset_links
        with database(project) as db:
            task(db, cid)
            return asset_links(db, cid, project_files.project_root(project).resolve(), DOCS)

    @router.post('/projects')
    def new_task(body:Begin,project=Depends(project_dependency)):
        with database(project) as db:return create(db,body)

    @router.get('')
    def state(project=Depends(project_dependency),creation:str=''):
        if not creation:return {'exists':False}
        with database(project) as db:return state_of(db,creation)

    @router.put('/projects/{cid}')
    def update(cid:str,body:TaskInfo,project=Depends(project_dependency)):
        info=body.checked()
        with database(project) as db:
            task(db,cid)
            db.execute('UPDATE production_tasks SET title=?,summary=?,chapter_count=?,cover=?,updated_at=? WHERE id=?',(info['title'],info['summary'],info['chapterCount'],info['cover'],time.time(),cid))
        return {'id':cid,**info}

    @router.delete('/projects/{cid}')
    def remove(cid:str,project=Depends(project_dependency)):
        with database(project) as db:
            task(db,cid);db.execute('UPDATE production_tasks SET deleted_at=? WHERE id=?',(time.time(),cid))
        return {'deleted':True}

    @router.post('/episodes')
    def add_episode(body:NewEpisode,project=Depends(project_dependency),creation:str=''):
        with database(project) as db:
            db.execute('BEGIN IMMEDIATE');task(db,creation)
            number=max([int(r[0][2:]) for r in db.execute('SELECT episode_id FROM production_episodes WHERE task_id=?',(creation,))] or [0])+1
            eid=f'EP{number:03d}'
            if not body.title.strip():raise HTTPException(422,'请填写名称')
            db.execute('INSERT INTO production_episodes VALUES(?,?,?,?)',(creation,eid,body.title.strip(),body.source))
            db.execute('UPDATE production_tasks SET updated_at=? WHERE id=?',(time.time(),creation))
        return {'id':eid,'title':body.title.strip()}

    @router.get('/workspace')
    def workspace(project=Depends(project_dependency),creation:str='',episode_id:str=''):
        with database(project) as db:
            result=state_of(db,creation)
            eid=episode_id or next((e['id'] for e in result['series']['episodes']), '')
            result['episode']=episode_of(db,creation,eid) if eid else None
            return result

    @router.get('/episodes/{eid}')
    def episode_view(eid:str,project=Depends(project_dependency),creation:str=''):
        with database(project) as db:return episode_of(db,creation,eid)

    @router.get('/workflow/{eid}')
    def workflow(eid:str,project=Depends(project_dependency),creation:str=''):
        with database(project) as db:return workflow_of(db,creation,eid)

    @router.put('/workflow/{eid}')
    def save(eid:str,body:WorkflowEdit,project=Depends(project_dependency),creation:str=''):
        if body.stage not in DOCS or len(json.dumps(body.values))>4000000:raise HTTPException(422,'步骤或内容无效')
        for field in ('input','result','optimized','advice','model','skill','skillId','optimizeSkillId'):
            if field in body.values and not isinstance(body.values[field],str):raise HTTPException(422,'文本与配置字段必须为字符串')
        result=body.values.get('result','')
        if not isinstance(result,str):raise HTTPException(422,'结果必须为文本')
        if body.stage=='json' and result.strip():
            try:batch_config=json.loads(result)
            except ValueError:raise HTTPException(422,'JSON 格式无效，请修正后保存')
            if (not isinstance(batch_config, dict) or batch_config.get('version') != 1
                    or not isinstance(batch_config.get('items'), list) or not batch_config['items']):
                raise HTTPException(422, '需要技能 6 的标准任务格式：version 为 1，items 为非空列表')
            for index, item in enumerate(batch_config['items'], 1):
                if (not isinstance(item, dict) or any(
                    not isinstance(item.get(key), str) or not item[key].strip()
                    for key in ('title', 'prompt', 'ratio')
                ) or not isinstance(item.get('images'), list) or any(
                    not isinstance(image, dict) or not isinstance(image.get('path'), str)
                    or not isinstance(image.get('note'), str) for image in item['images']
                )):
                    raise HTTPException(422, f'第 {index} 条任务的名称、提示词、画幅或参考图无效')
                duration = item.get('duration')
                if duration is not None and (type(duration) is not int or not 1 <= duration <= 15):
                    raise HTTPException(422, f'第 {index} 条任务时长须为 1–15 秒或留空')

        with database(project) as db:
            db.execute('BEGIN IMMEDIATE')
            current=workflow_of(db,creation,eid)
            if current['version']!=body.version:raise HTTPException(409,'记录已更新，请重新打开该集')
            if body.stage == 'prompts' and body.values.get('format') == 'prompt-rows-v1':
                for field in ('result', 'optimized'):
                    if body.values.get(field):
                        parse_prompt_rows(body.values[field])
            if body.stage == 'board' and body.values.get('format') == 'board-v1':
                for field in ('result', 'optimized'):
                    if body.values.get(field):
                        parse_board(body.values[field])
                adopted = body.values.get('adopted', '')
                if adopted not in ('', 'result', 'optimized'):
                    raise HTTPException(422, '采用版本无效')
                result = body.values.get('adoptedContent', '')
                if adopted:
                    parse_board(result)
                    previous = current['values'].get('board', {})
                    same_snapshot = (previous.get('adopted') == adopted
                                     and previous.get('adoptedContent') == result)
                    if not same_snapshot and result != body.values.get(adopted):
                        raise HTTPException(422, '采用版本必须与选中的分镜稿一致')
                elif result:
                    raise HTTPException(422, '请先选择采用版本')
            db.execute('INSERT OR REPLACE INTO production_steps VALUES(?,?,?,?)',(creation,eid,body.stage,json.dumps(body.values,ensure_ascii=False)))
            db.execute('INSERT OR REPLACE INTO production_documents VALUES(?,?,?,?)',(creation,eid,DOCS[body.stage],result))
            db.execute('UPDATE production_tasks SET updated_at=? WHERE id=?',(time.time(),creation))
            return workflow_of(db,creation,eid)

    @router.post('/workflow/{eid}/batch')
    def batch(eid: str, project=Depends(project_dependency), creation: str = ''):
        with database(project) as db:
            workflow = workflow_of(db, creation, eid)
            settings = state_of(db, creation)['parameters']
        source = workflow['documents'].get('prompts', '')
        if not source.strip():
            raise HTTPException(422, '请先保存分镜视频提示词')
        if workflow['values'].get('prompts', {}).get('format') == 'prompt-rows-v1':
            rows = {row['id']: row['prompt'] for row in parse_prompt_rows(source)}
            groups = parse_board(workflow['documents'].get('board', ''))['groups']
            if set(rows) != {group['id'] for group in groups}:
                raise HTTPException(422, '请完成当前采用分镜的全部提示词并保存')
            source = '\n'.join(
                f"_::~OUTPUT_START::~_\n时长：{group['duration']}秒\n{rows[group['id']]}\n_::~OUTPUT_END::~_"
                for group in groups
            )
        return build_batch(source, project_files.project_root(project), eid, settings)

    @router.post('/workflow/{eid}/convert')
    async def convert(eid:str,body:WorkflowConvert,project=Depends(project_dependency),creation:str='',stream:bool=False,structured:bool=False,authorization:str|None=Header(default=None)):
        row_request = body.stage == 'prompts' and body.prompt_group_ids is not None
        with database(project) as db:
            episode(db,creation,eid)
            if body.stage == 'prompts' and (row_request or not body.optimize):
                workflow = workflow_of(db,creation,eid)
                if row_request or workflow['values'].get('board', {}).get('format') == 'board-v1':
                    adopted = workflow['documents'].get('board', '')
                    if not adopted.strip():
                        raise HTTPException(422, '请先在分镜步骤采用一个版本')
                    body = body.model_copy(update={'input': adopted})
        if row_request:
            board_ids = [group['id'] for group in parse_board(body.input)['groups']]
            target_ids = body.prompt_group_ids or board_ids
            if len(target_ids) != len(set(target_ids)) or not set(target_ids).issubset(board_ids):
                raise HTTPException(422, '目标分镜组无效')
            if body.optimize:
                draft_ids = {row['id'] for row in parse_prompt_rows(body.prompt_draft)}
                if not set(target_ids).issubset(draft_ids):
                    raise HTTPException(422, '请先生成目标分镜组的转换稿')
        if body.stage not in ('script','board','prompts'):raise HTTPException(422,'步骤不可转换')
        if not body.input.strip():raise HTTPException(422,'请先填写输入')
        from app.models.factory import create_chat_model, resolve_model
        from app.skills import look
        from app.main import skill_material
        guidance=''
        if body.skill:
            selected=look(project,body.skill)
            if not selected:raise HTTPException(422,'技能不可用')
            guidance,used=skill_material(project,selected['topic'],selected['name'])
            if not used:raise HTTPException(422,'技能正文加载失败')
        instruction={'script':'将小说改编为逐场剧本，保留事实、对白和因果。','board':'将剧本转为逐镜分镜，明确时长、动作、声音和连续性。','prompts':'将分镜规范为逐镜视频提示词，保留镜号和时长。'}[body.stage]
        if body.stage == 'board' and structured:
            instruction += chr(10) + BOARD_FORMAT
        if row_request:
            instruction += (' 完整采用版分镜 JSON 是整集上下文，阅读所有组以保持剧情、人物及场景连续。'
                            '仅返回以下组：' + json.dumps(target_ids, ensure_ascii=False)
                            + '。目标组与 JSON 封装要求优先于技能和用户建议中的范围与封装指示。'
                            '只输出合法 JSON，格式 {"version":1,"groups":[{"id":"组号","prompt":"完整视频提示词正文"}]}。'
                            '每组只出现一次。prompt 字符串保留技能要求的正文和换行，不加 OUTPUT 或 RECORD 标记。')
        elif body.stage == 'prompts' and selected_standard_prompt_skill(body.skill):
            instruction += ' 每个视频生成组分别使用技能规定的 OUTPUT_START 和 OUTPUT_END 标记，组内写明时长，供技能 6 逐组解析。'
        messages = [{'role':'system','content':instruction+' 所选技能：'+guidance},{'role':'user','content':('调整已有结果。' if body.optimize else '执行转换。')+'用户建议：'+body.advice+'\n材料：\n'+body.input}]
        if row_request and body.optimize:
            messages[1]['content'] += '\n待优化的提示词 JSON：\n' + body.prompt_draft
        if stream:
            from app.main import ChatRequest, execute_chat, store

            class WorkbenchRequest(ChatRequest):
                # Workbench inputs include full upstream documents and revision notes.
                text: str = Field(min_length=1, max_length=430000)
                workbench_text_only: bool = True

            effort = None
            if body.stage in ('board', 'prompts'):
                try:
                    resolve_model(body.model or None, 'none')
                except ValueError:
                    pass
                else:
                    effort = 'none'

            session_id = 'workbench-' + uuid.uuid4().hex
            title = ('优化' if body.optimize else '转换') + ' · ' + eid + ' · ' + body.stage
            req = WorkbenchRequest(
                session_id=session_id, client_request_id=session_id,
                text=instruction + (' 请直接输出 JSON。' if row_request or (body.stage == 'board' and structured) else ' 请直接输出本步骤的 Markdown 正文。')
                     + chr(10) + messages[1]['content'],
                model_id=body.model or None, permission='readonly', reasoning_effort=effort,
                skill=(selected['name'] if body.skill else '')[:100],
            )
            picks = [{key: selected[key] for key in ('name', 'topic', 'source')}] if body.skill else []
            store.save(project, {'id': session_id, 'title': title, 'updated': int(time.time()*1000),
                                 'pinned': False, 'messages': []})
            agent = await execute_chat(req, project, authorization, picks)

            async def events():
                def event(**payload):
                    return json.dumps(payload, ensure_ascii=False) + chr(10)

                buffer = ''
                separator = chr(10) * 2
                answer = ''
                completed = False
                failure = ''
                async for chunk in agent.body_iterator:
                    buffer += chunk.decode('utf-8') if isinstance(chunk, bytes) else chunk
                    while separator in buffer:
                        frame, buffer = buffer.split(separator, 1)
                        if not frame.startswith('data: '):
                            continue
                        payload = json.loads(frame[6:])
                        kind = payload.get('type')
                        if kind == 'delta':
                            delta = payload.get('text', '')
                            answer += delta
                            yield event(delta=delta)
                        elif kind == 'replace':
                            answer = payload.get('text', '')
                            yield event(replace=answer)
                        elif kind == 'error':
                            failure = payload.get('message') or '智能体执行失败'
                        elif kind == 'done':
                            completed = True
                if failure:
                    yield event(error=failure)
                elif completed and answer.strip():
                    if body.stage == 'board' and structured:
                        try:
                            parse_board(answer)
                        except HTTPException as exc:
                            yield event(error=exc.detail)
                            return
                    if row_request:
                        try:
                            parse_prompt_rows(answer, target_ids)
                        except HTTPException as exc:
                            yield event(error=exc.detail)
                            return
                    yield event(done=True)
                else:
                    yield event(error='智能体未完成正文输出，请查看对应执行记录')

            return StreamingResponse(events(), media_type='application/x-ndjson',
                                     headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

        try:
            response = await create_chat_model(body.model or None).ainvoke(messages)
            content=response.content
            if isinstance(content,list):content='\n'.join(x.get('text','') for x in content if isinstance(x,dict))
            if not isinstance(content,str) or not content.strip():raise HTTPException(502,'模型未返回正文，请重试或检查模型配置')
            if row_request:
                parse_prompt_rows(content, target_ids)
            return {'content':content}
        except HTTPException:raise
        except ValueError:raise HTTPException(422,'所选模型不可用，请检查模型配置')
        except Exception as exc:
            status=getattr(exc,'status_code',None)
            if status in (401,403):raise HTTPException(502,'模型渠道鉴权失败，请检查渠道凭据')
            if status==429:raise HTTPException(429,'模型渠道限流或额度不足，请稍后重试')
            if status in (500,502,503,504):raise HTTPException(502,'模型上游服务暂不可用，请稍后重试或选择其他已配置模型')
            if 'Timeout' in type(exc).__name__:raise HTTPException(504,'模型响应超时，请稍后重试')
            raise HTTPException(502,'模型调用失败，请检查渠道配置')
    return router
