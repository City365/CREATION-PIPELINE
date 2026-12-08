"""创作台业务实体工具：对齐 Creation-Studio src/server.js 真实路由。

- studio_query：只读聚合查询（项目 / 素材库 / 媒体库 / 分集 / 音色 / 视频任务）；
- bind_asset_subject / update_shot_slot / assign_media_episode：强类型写入工具，
  避免通用 dict payload 丢失 Pydantic 参数校验，同时不暴露高风险的剪映覆盖导出。
"""

from __future__ import annotations

import json
from urllib.parse import quote

from langchain_core.tools import tool

from app.agent.permissions import policy as perms
from app.agent.tools import create_tools

QUERY_ENTITIES = ('projects', 'assets', 'media', 'episodes', 'voices', 'jobs')


def _clip_list(items, query='', limit=50):
    cap = max(1, min(200, int(limit or 50)))
    needle = str(query or '').strip().lower()
    rows = list(items or [])
    if needle:
        rows = [item for item in rows if needle in json.dumps(item, ensure_ascii=False).lower()]
    total = len(rows)
    return rows[:cap], total, total > cap


def build_studio_tools(project='', mode='workspace'):
    """构建绑定当前项目的创作台业务实体工具。"""
    key = perms.normalize(mode)
    pid = str(project or '').strip()

    def call_api(method, path, body=None, timeout=60):
        return create_tools._http(method, path, body=body, timeout=timeout, project_id=pid)

    @tool
    def studio_query(entity: str, query: str = '', rel: str = '', limit: int = 50) -> dict:
        """查询创作台业务实体（只读）。entity 支持：projects（项目列表）、assets（素材库，传 rel 查子目录）、media（媒体库成片与图片，query='tasks' 查任务分组）、episodes（媒体分集）、voices（系统音色列表）、jobs（视频生成任务列表）。可用 query 按关键字过滤、limit 控条数。"""
        kind = str(entity or '').strip().lower()
        if kind not in QUERY_ENTITIES:
            return {'ok': False, 'error': '未知 entity，可选：' + '、'.join(QUERY_ENTITIES)}
        try:
            if kind == 'projects':
                data = call_api('GET', '/api/projects')
                items, total, truncated = _clip_list(
                    data if isinstance(data, list) else (data or {}).get('items', []), query, limit
                )
                return {'ok': True, 'entity': kind, 'total': total, 'truncated': truncated, 'items': items}
            if kind == 'assets':
                if rel:
                    data = call_api('GET', '/api/assets/dir?rel=' + quote(str(rel)) + '&deep=1')
                else:
                    data = call_api('GET', '/api/assets/library')
                if isinstance(data, dict) and isinstance(data.get('items'), list):
                    items, total, truncated = _clip_list(data['items'], query, limit)
                    return {
                        'ok': True,
                        'entity': kind,
                        'rel': data.get('rel', rel),
                        'total': total,
                        'truncated': truncated,
                        'items': items,
                    }
                return {'ok': True, 'entity': kind, 'data': data}
            if kind == 'media':
                if str(query or '').strip().lower() == 'tasks':
                    data = call_api('GET', '/api/media/tasks')
                    items, total, truncated = _clip_list(data if isinstance(data, list) else [], '', limit)
                    return {'ok': True, 'entity': 'media_tasks', 'total': total, 'truncated': truncated, 'items': items}
                qs = ('?projectId=' + quote(pid)) if pid else ''
                data = call_api('GET', '/api/media' + qs)
                rows = data if isinstance(data, list) else (data or {}).get('items', [])
                items, total, truncated = _clip_list(rows, query, limit)
                return {'ok': True, 'entity': kind, 'total': total, 'truncated': truncated, 'items': items}
            if kind == 'episodes':
                qs = ('?projectId=' + quote(pid)) if pid else ''
                data = call_api('GET', '/api/media/episodes' + qs)
                return {'ok': True, 'entity': kind, 'data': data}
            if kind == 'voices':
                data = call_api('GET', '/api/voices')
                voices = (data or {}).get('voices', []) if isinstance(data, dict) else []
                items, total, truncated = _clip_list(voices, query, limit)
                return {
                    'ok': True,
                    'entity': kind,
                    'engine': (data or {}).get('engine', ''),
                    'total': total,
                    'truncated': truncated,
                    'items': items,
                }
            if kind == 'jobs':
                data = call_api('GET', '/api/jobs')
                rows = data if isinstance(data, list) else (data or {}).get('jobs', [])
                items, total, truncated = _clip_list(rows, query, limit)
                return {'ok': True, 'entity': kind, 'total': total, 'truncated': truncated, 'items': items}
        except Exception as exc:
            return {'ok': False, 'entity': kind, 'error': str(exc)}
        return {'ok': False, 'error': '不支持的查询'}

    @tool
    def bind_asset_subject(rel: str, subject: str) -> dict:
        """给素材库中的图片绑定或修改主体名称（用于视频提示词里的 <Subject N> 引用）。rel 是素材相对路径（可从 studio_query(entity='assets') 获取）。"""
        if not perms.MODES[key]['write']:
            return {'ok': False, 'error': '当前是「仅查看」模式，不能修改素材主体；请切换到工作区或完全权限'}
        if not str(rel or '').strip():
            return {'ok': False, 'error': 'rel 不能为空'}
        try:
            data = call_api(
                'POST', '/api/assets/subject', {'rel': str(rel).strip(), 'subject': str(subject or '').strip()}
            )
            return {'ok': True, 'data': data}
        except Exception as exc:
            return {'ok': False, 'error': str(exc)}

    @tool
    def update_shot_slot(shot: str, slot: str, source: str, task_id: str = '', task_title: str = '') -> dict:
        """把已有素材或本地图片复制到指定分镜（shot）的槽位（slot，如首帧/参考图槽位）。source 传源素材相对路径或文件路径；task_id / task_title 指定所属分镜任务。"""
        if not perms.MODES[key]['write']:
            return {'ok': False, 'error': '当前是「仅查看」模式，不能修改分镜槽位；请切换到工作区或完全权限'}
        if not str(shot or '').strip() or not str(slot or '').strip() or not str(source or '').strip():
            return {'ok': False, 'error': 'shot、slot、source 均不能为空'}
        body = {'shot': str(shot).strip(), 'slot': str(slot).strip(), 'source': str(source).strip()}
        if task_id:
            body['taskId'] = str(task_id).strip()
        if task_title:
            body['taskTitle'] = str(task_title).strip()
        try:
            data = call_api('POST', '/api/assets/shot/slot', body)
            return {'ok': True, 'data': data}
        except Exception as exc:
            return {'ok': False, 'error': str(exc)}

    @tool
    def assign_media_episode(
        action: str, name: str = '', episode_id: str = '', rels: list[str] = [], number: int = 0
    ) -> dict:
        """管理媒体库分集归属（不搬移磁盘文件）。action 支持：create（新建分集，传 name/number）、rename（重命名，传 episode_id/name）、assign（把成片 rels 归入 episode_id）。"""
        if not perms.MODES[key]['write']:
            return {'ok': False, 'error': '当前是「仅查看」模式，不能修改媒体分集；请切换到工作区或完全权限'}
        act = str(action or '').strip().lower()
        if act not in ('create', 'rename', 'assign'):
            return {'ok': False, 'error': 'action 仅支持 create、rename、assign'}
        if not pid:
            return {'ok': False, 'error': '当前没有选定项目，无法操作分集'}
        body = {'action': act, 'projectId': pid}
        if act == 'create':
            if name:
                body['name'] = str(name).strip()
            if number:
                body['number'] = int(number)
        elif act == 'rename':
            if not episode_id or not name:
                return {'ok': False, 'error': 'rename 需要提供 episode_id 和 name'}
            body['id'] = str(episode_id).strip()
            body['name'] = str(name).strip()
        elif act == 'assign':
            if not rels:
                return {'ok': False, 'error': 'assign 需要提供至少一条媒体 rel'}
            body['episodeId'] = str(episode_id or '').strip()
            body['rels'] = [str(r) for r in rels if str(r).strip()]
        try:
            data = call_api('POST', '/api/media/episodes', body)
            return {'ok': True, 'data': data}
        except Exception as exc:
            return {'ok': False, 'error': str(exc)}

    return [studio_query, bind_asset_subject, update_shot_slot, assign_media_episode]
