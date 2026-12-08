"""Permission-guarded Git Bash command execution tool."""

import os
import subprocess
import time
from pathlib import Path

from langchain_core.tools import tool

from app.agent.permissions import policy as perms
from app.core.logging import get_logger

from .fs_common import MAX_OUTPUT, LocalToolContext, fail

logger = get_logger(__name__)


def build_shell_tools(ctx: LocalToolContext) -> list:
    @tool
    def run_command(command: str, cwd: str = '', timeout_seconds: int = 60) -> dict:
        """在 Git Bash 里执行一条命令，返回退出码和输出（超时自动结束整个进程树）。

        高危命令（格式化、分区、关机、删系统目录、编码载荷等）会被系统强制阻断；
        工作区权限下 cwd 和命令里的绝对路径都必须落在允许目录内。
        """
        try:
            text = perms.check_command(command, ctx.allowed, ctx.key, cwd)
        except PermissionError as exc:
            perms.audit(
                {
                    'tool': 'run_command',
                    'command': str(command or '')[:400],
                    'cwd': str(cwd or ''),
                    'mode': ctx.key,
                    'exit_code': None,
                    'blocked': True,
                    'reason': str(exc),
                }
            )
            return fail(str(exc), blocked=True)
        if ctx.key == 'workspace':
            from app.agent.runtime import runtime as harness_runtime

            rctx = harness_runtime.current.get()
            if not perms.is_command_allowed(text):
                if rctx is not None and hasattr(rctx, 'request_command_approval'):
                    if not rctx.is_command_approved_once(text):
                        raise harness_runtime.PermissionPaused(text, cwd=cwd, prefix=perms.command_prefix(text))
                else:
                    return fail('工作区权限只开放受路径校验的文件工具；执行任意脚本需明确切换完全权限', blocked=True)
        workdir = str(ctx.base)
        if cwd:
            try:
                workdir = str(ctx.resolve(cwd))
            except PermissionError as exc:
                return fail(str(exc))
        if not Path(workdir).is_dir():
            return fail('工作目录不存在：' + workdir)
        timeout = max(5, min(600, int(timeout_seconds or 60)))
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(('WMD_', 'AGENT_'))}
        try:
            project_dir = str(perms.project_dir(ctx.project) or '') if ctx.project else ''
        except Exception:
            project_dir = ''
        if project_dir:
            env['WMD_PROJECT_DIR'] = project_dir
            env['WMD_ASSETS_DIR'] = str(Path(project_dir) / 'assets' / '素材')
        bash = os.getenv('WMD_GIT_BASH') or r'D:\notebook\software\git\Git\bin\bash.exe'
        if not Path(bash).is_file():
            return fail('Git Bash 不可用：' + bash)
        argv = [bash, '--noprofile', '--norc', '-c', text]
        started = time.time()
        proc = subprocess.Popen(
            argv,
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            text=True,
            encoding='utf-8',
            errors='replace',
        )
        timed_out = False
        try:
            output, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            logger.warning('Command timed out after %ss cwd=%s cmd=%s', timeout, workdir, text[:120])
            try:
                subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)], capture_output=True, timeout=30)
            except Exception as exc:
                logger.warning('Failed to taskkill timed-out command pid=%s: %s', proc.pid, exc)
            try:
                output, _ = proc.communicate(timeout=15)
            except Exception as exc:
                logger.debug('Failed to drain timed-out command output pid=%s: %s', proc.pid, exc)
                output = ''
        duration = int((time.time() - started) * 1000)
        text_out = str(output or '')
        clipped = len(text_out) > MAX_OUTPUT
        payload = {
            'ok': (not timed_out) and proc.returncode == 0,
            'command': text,
            'cwd': workdir,
            'exit_code': proc.returncode,
            'duration_ms': duration,
            'timed_out': timed_out,
            'output': text_out[:MAX_OUTPUT],
            'truncated': clipped,
        }
        if timed_out:
            payload['error'] = '命令超过 ' + str(timeout) + ' 秒，已结束进程树'
        perms.audit(
            {
                'tool': 'run_command',
                'session': ctx.session_id or '',
                'mode': ctx.key,
                'command': text[:400],
                'cwd': workdir,
                'exit_code': proc.returncode,
                'duration_ms': duration,
                'timed_out': timed_out,
                'blocked': False,
            }
        )
        return payload

    return [run_command]
