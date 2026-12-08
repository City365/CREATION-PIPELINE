"""Health, model catalog, slash commands, app-pack inspection, MCP probe, and spill stats API."""

from fastapi import APIRouter, Depends, Header, HTTPException

from app.agent.app_packs import current as current_app_pack
from app.agent.app_packs import load as load_app_pack
from app.agent.app_packs import names as app_pack_names
from app.agent.llm.factory import model_options, probe_tools_background, resolve_model
from app.agent.mcp import client as mcp
from app.agent.permissions import policy as perms
from app.agent.prompts.chat_policy import segments as prompt_segments
from app.agent.prompts.chat_policy import system_prompt
from app.agent.runtime import runtime
from app.agent.runtime import windows as harness_windows
from app.agent.skills import skills
from app.agent.tools import spill
from app.agent.tools.fs_tools import build_local_tools
from app.agent.tools.web_tools import build_web_tools
from app.core.config import get_active_model_name, get_provider_config
from app.core.deps import project_id
from app.core.logging import get_logger
from app.schemas.health import (
    AppPackPromptResponse,
    AppPackResponse,
    CatalogResponse,
    CommandsCatalogResponse,
    HealthResponse,
    McpServersResponse,
    ModelsResponse,
    SpillStatsResponse,
)
from app.services.chat.orchestrator import COMMANDS

logger = get_logger(__name__)
router = APIRouter(prefix='/agent', tags=['system'])


@router.get('/health', response_model=HealthResponse, response_model_exclude_unset=True)
def health(x_project_id: str = Header(default='wmd-local')):
    project = (x_project_id or 'wmd-local').strip()[:100] or 'wmd-local'
    name = get_active_model_name()
    cfg = get_provider_config(name)
    return {
        'status': 'ok',
        'model': cfg.get('model'),
        'provider': name,
        'workspace_search': True,
        'web_search': bool(build_web_tools()),
        'web_fetch': bool(build_web_tools()),
        'planning': True,
        'mcp_runtime': bool(current_app_pack().mcp_servers),
        'local_tools': True,
        'permissions': list(perms.MODE_ORDER),
        'default_permission': perms.DEFAULT_MODE,
        'harness_runtime': runtime.enabled(project),
        'engine_version': 'harness/2.0' if runtime.enabled(project) else 'legacy',
    }


@router.get('/models', response_model=ModelsResponse, response_model_exclude_unset=True)
def models(project: str = Depends(project_id)):
    data = model_options()
    for item in data.get('models', []):
        item['context_tokens'] = item.get('context_tokens') or harness_windows.context_tokens(
            item.get('model') or item.get('label')
        )
    for item in data.get('models', []):
        try:
            _, cfg_ = resolve_model(item.get('id'))
            probe_tools_background(item.get('provider'), cfg_)
        except Exception as exc:
            logger.debug('Background tool probe skipped model=%s err=%s', item.get('id'), exc)
    return data


@router.get('/commands', response_model=CommandsCatalogResponse, response_model_exclude_unset=True)
def commands_catalog(project: str = Depends(project_id)):
    return {'items': [dict(item) for item in COMMANDS]}


@router.get('/app-pack', response_model=AppPackResponse, response_model_exclude_unset=True)
def app_pack_info(project: str = Depends(project_id)):
    pack = current_app_pack()
    data = pack.envelope()
    data['available'] = app_pack_names()
    data['switch_note'] = '设置环境变量 WMD_APP_PACK 选择应用包后重启 agent 服务；留空即 creation-studio。'
    data['prompt_chars'] = len(system_prompt(pack=pack))
    return data


@router.get('/app-pack/prompt', response_model=AppPackPromptResponse, response_model_exclude_unset=True)
def app_pack_prompt(pack: str | None = None, compare: str | None = None, project: str = Depends(project_id)):
    try:
        chosen = current_app_pack() if not pack else load_app_pack(pack)
        other = load_app_pack(compare) if compare else None
    except KeyError as exc:
        raise HTTPException(422, str(exc))
    parts = prompt_segments(chosen)
    live = [item for item in parts if item.get('enabled', True)]
    body = {
        'pack': {'id': chosen.id, 'name': chosen.name, 'product': chosen.product},
        'chars': sum(item['chars'] for item in live),
        'retained_chars': sum(item['chars'] for item in parts),
        'application_chars': sum(item['chars'] for item in live if item['layer'] == 'application'),
        'framework_chars': sum(item['chars'] for item in live if item['layer'] == 'framework'),
        'segments': parts,
        'prompt': ''.join(item['text'] for item in live),
    }
    if other is not None:
        other_parts = prompt_segments(other)
        here = {item['id'] for item in parts}
        there = {item['id'] for item in other_parts}
        body['compare'] = {
            'pack': other.id,
            'chars': sum(i['chars'] for i in other_parts if i.get('enabled', True)),
            'removed': [item for item in parts if item['id'] not in there],
            'removed_chars': sum(i['chars'] for i in parts if i['id'] not in there),
            'added': [item for item in other_parts if item['id'] not in here],
            'kept': sorted(here & there),
        }
    return body


@router.get('/mcp/servers', response_model=McpServersResponse, response_model_exclude_unset=True)
def mcp_servers(project: str = Depends(project_id)):
    configs = list(current_app_pack().mcp_servers)
    items = []
    for config in configs:
        if not isinstance(config, dict):
            continue
        probe = mcp.probe(config)
        items.append(
            {
                'name': probe.get('name'),
                'command': config.get('command'),
                'ok': probe.get('ok'),
                'tools': probe.get('tools', 0),
                'items': probe.get('items') or [],
                'error': probe.get('error'),
            }
        )
    return {'items': items, 'count': len(items), 'available': sum(1 for item in items if item['ok'])}


@router.get('/spill/stats', response_model=SpillStatsResponse, response_model_exclude_unset=True)
def spill_stats(project: str = Depends(project_id)):
    return {
        **spill.stats(),
        'retention_days': spill.RETENTION_DAYS,
        'preview_chars': spill.PREVIEW_CHARS,
    }


@router.get('/catalog', response_model=CatalogResponse, response_model_exclude_unset=True)
def catalog(project: str = Depends(project_id)):
    pack = current_app_pack()
    envelope = pack.envelope()
    builtin = [
        {'name': item['name'], 'description': item.get('description') or '', 'topic': item.get('topic') or ''}
        for item in skills.catalog(project)
    ]
    local = [
        tool.name
        for tool in build_local_tools(
            project=project, session_id='', mode='readonly', roots=[], publish=lambda e: None, receipt={}
        )
    ]
    base_tools = sorted(
        set(local)
        | {
            'create_task_plan',
            'record_step_result',
            'read_analysis_guidance',
            'create_workspace_artifact',
            'publish_artifact',
            'ask_choice',
            'read_tool_output',
            'mcp__*',
            'spawn_subagent',
            'run_parallel_subagents',
            'set_goal',
            'add_goal_progress',
            'complete_goal',
        }
    )
    return {
        'app_pack': {**envelope, 'prompt_chars': len(system_prompt(pack=pack))},
        'layers': {
            'framework': [
                'session/run/turn/step/event 投影',
                '工具与技能注册表',
                '模型路由与预算',
                '权限档位',
                '执行中追加',
                '跨轮目标',
                '子智能体',
                '输出落盘',
                'MCP 客户端',
            ],
            'application': {
                'identity': pack.product,
                'policies': [p['id'] for p in envelope['policies']],
                'skill_topics': envelope['skill_topics'],
                'tool_groups': envelope['tool_groups'],
            },
            'external': [item.get('name') for item in pack.mcp_servers],
        },
        'skills': builtin,
        'tools': base_tools,
        'commands': [{'name': item['name'], 'description': item['description']} for item in COMMANDS],
        'mcp_servers': [{'name': item.get('name'), 'command': item.get('command')} for item in pack.mcp_servers],
        'switch_notes': {
            'application': '改环境变量 WMD_APP_PACK 后重启 agent 服务',
            'skill': '把技能放进 skill_library 目录，或走插件管理',
            'tool': 'MCP server 写进应用包的 mcp_servers，不用改后端代码',
            'framework': '这套能力不随应用变，也不由应用关闭',
        },
    }
