"""文件与命令工具组装入口：受三档权限约束的本地操作能力。

具体实现按职责拆分至：
- fs_common.py：共享上下文、路径/写入辅助与安全常量
- fs_read_tools.py：read_permission / list_dir / find_files / grep_files / read_file
- fs_write_tools.py：edit_file / write_file / make_dir / move_file / copy_file / delete_file / publish_artifact
- shell_tools.py：run_command
"""

from pathlib import Path

from app.agent.permissions import policy as perms
from app.services.workspace import project_files

from .fs_common import (
    MAX_LIST_ENTRIES,
    MAX_OUTPUT,
    MAX_READ_BYTES,
    MAX_TEXT_CHARS,
    SKIP_DIRS,
    LocalToolContext,
)
from .fs_read_tools import build_read_tools
from .fs_write_tools import build_publish_tool, build_write_tools
from .shell_tools import build_shell_tools


def build_local_tools(
    project=None, session_id=None, mode=None, roots=None, publish=None, receipt=None, available_sources=None
):
    """按当前权限档位构建本地文件 / 命令工具。

    传入 publish / receipt 时额外提供 publish_artifact：把磁盘上已有的文件挂到对话里出卡片。
    传入 available_sources 时，read_file / grep_files / edit_file / write_file / publish_artifact
    会自动登记并返回 source_id，使本地文件操作结果可直接作为 record_step_result 的合法来源依据。
    """
    key = perms.normalize(mode)
    allowed = perms.allowed_roots(project, roots)
    base = allowed[0] if allowed else Path.cwd()
    frozen_root = project_files.project_root(project) if project else None
    if project:
        base = project_files.session_dir(project, session_id, frozen_root)
        # Project scope must not include the shared legacy backend directory.
        allowed = [frozen_root] + [p for p in allowed if p != perms.AGENT_WORKSPACE.resolve()]

    ctx = LocalToolContext(
        project=project,
        session_id=session_id,
        key=key,
        allowed=allowed,
        base=base,
        frozen_root=frozen_root,
        publish=publish,
        receipt=receipt,
        available_sources=available_sources,
    )

    tools = [
        *build_read_tools(ctx),
        *build_write_tools(ctx),
        *build_shell_tools(ctx),
    ]
    publish_tool = build_publish_tool(ctx)
    if publish_tool is not None:
        tools.append(publish_tool)

    note = (
        '\n【权限】当前档位：'
        + perms.MODES[key]['label']
        + '。'
        + perms.MODES[key]['hint']
        + (
            '可用根目录：' + '、'.join(str(item) for item in allowed[:6])
            if key != 'full'
            else '可写本机任意路径（系统目录除外）'
        )
        + '。高危命令在任何档位都被强制阻断。'
    )
    for item in tools:
        item.description = (item.description or '') + note
    return tools


__all__ = [
    'MAX_LIST_ENTRIES',
    'MAX_OUTPUT',
    'MAX_READ_BYTES',
    'MAX_TEXT_CHARS',
    'SKIP_DIRS',
    'build_local_tools',
]
