"""轻量确定性校验器：替代重型 hooks.json 引擎，零子进程、零配置框架。

三条高价值防线：
1. validate_prompt_file：写入分镜/提示词文档后软检查标签语法、编号上限与占位符残留（只返回 warnings，绝不阻断写入）。
2. validate_local_media_paths：生图/提交视频前校验本地参考图/音频路径是否存在且非空，避免带着坏路径排队列或计费。
3. probe_video_summary：wait_video_job 成功拿到成片时自动附带 FFprobe 基础摘要，异常静默忽略。
"""

from __future__ import annotations

import re
from pathlib import Path

_PROMPT_PATH_HINTS = ('提示词', '分镜', 'prompt', 'storyboard')
_PROMPT_SUFFIXES = frozenset({'.md', '.txt'})
_TAG_REF_RE = re.compile(r'<(Picture|Subject|Audio)\s+([^<>]+?)>', re.I)
_UNCLOSED_TAG_RE = re.compile(r'<(Picture|Subject|Audio)\b[^>\n]{0,24}(?:\n|$)', re.I)
_CN_BRACKET_TAG_RE = re.compile(r'[《＜](Picture|Subject|Audio)\s*\d+[》＞]', re.I)
_PLACEHOLDER_RE = re.compile(r'(?:\bTODO\b|\bTBD\b|待补充|待填写|\[请填写[^\]]*\])', re.I)

_MAX_PICTURE_INDEX = 9
_MAX_AUDIO_INDEX = 3


def is_prompt_document(path) -> bool:
    p = Path(str(path or ''))
    if p.suffix.lower() not in _PROMPT_SUFFIXES:
        return False
    haystack = p.as_posix().lower()
    return any(hint in haystack for hint in _PROMPT_PATH_HINTS)


def validate_prompt_file(path, content: str) -> list[str]:
    """对分镜/视频提示词文本做确定性软校验，返回可读警告列表。"""
    if not is_prompt_document(path):
        return []
    text = str(content or '')
    if not text.strip():
        return []
    warnings: list[str] = []

    if _UNCLOSED_TAG_RE.search(text):
        warnings.append('检测到疑似未闭合的引用标签（如 <Picture N> 缺少右尖括号 >），请核对标签格式')
    if _CN_BRACKET_TAG_RE.search(text):
        warnings.append('检测到中文尖括号引用标签（如《Picture 1》），请改为英文尖括号 <Picture 1>')

    bad_pic, bad_aud, bad_num = set(), set(), set()
    for match in _TAG_REF_RE.finditer(text):
        kind = match.group(1).lower()
        raw_num = match.group(2).strip()
        if not raw_num.isdigit() or int(raw_num) <= 0:
            bad_num.add(match.group(0))
            continue
        num = int(raw_num)
        if kind == 'picture' and num > _MAX_PICTURE_INDEX:
            bad_pic.add(match.group(0))
        elif kind == 'audio' and num > _MAX_AUDIO_INDEX:
            bad_aud.add(match.group(0))
    if bad_num:
        warnings.append('引用标签编号须为正整数：' + '、'.join(sorted(bad_num)[:5]))
    if bad_pic:
        warnings.append('Picture 引用超出 9 张参考图上限：' + '、'.join(sorted(bad_pic)[:5]))
    if bad_aud:
        warnings.append('Audio 引用超出 3 段音频上限：' + '、'.join(sorted(bad_aud)[:5]))

    placeholders = sorted({m.group(0) for m in _PLACEHOLDER_RE.finditer(text)})
    if placeholders:
        warnings.append('正文残留占位标记：' + '、'.join(placeholders[:5]))

    return warnings


def validate_local_media_paths(paths, field_name: str = 'image_paths') -> str | None:
    """发请求前检查本地参考媒体路径是否存在且非空。通过返回 None，失败返回错误文案。"""
    if not paths:
        return None
    missing = []
    empty = []
    for raw in paths:
        text = str(raw or '').strip()
        if not text:
            continue
        # 远程 URL 或由 Node 侧解析的相对路径不在这里拦截
        if text.lower().startswith(('http://', 'https://', 'data:')):
            continue
        point = Path(text)
        if not point.is_absolute():
            continue
        if point.exists():
            if not point.is_file():
                missing.append(text)
                continue
            try:
                if point.stat().st_size <= 0:
                    empty.append(text)
            except OSError:
                missing.append(text)
            continue
        # 仅当父目录真实存在时硬拦截（捕获真实目录里的文件名拼写错误/漏生成，不误伤单测里的虚拟路径）
        if point.parent.is_dir():
            missing.append(text)
    if missing:
        return f'{field_name} 中有本地文件不存在，已阻止提交：' + '、'.join(missing[:4])
    if empty:
        return f'{field_name} 中有 0 字节空文件，已阻止提交：' + '、'.join(empty[:4])
    return None


def probe_video_summary(path: str, http_fn) -> tuple[dict | None, list[str]]:
    """成片完成后顺手读取 FFprobe 摘要；接口不可用时静默跳过，绝不阻断主结果。"""
    target = str(path or '').strip()
    if not target:
        return None, []
    try:
        info = http_fn('POST', '/api/tools/probe', {'path': target}, timeout=30)
    except Exception:
        return None, []
    if not isinstance(info, dict):
        return None, []
    summary = {}
    for key in ('duration', 'width', 'height', 'fps', 'codec', 'has_audio', 'hasAudio', 'size', 'size_bytes'):
        if key in info and info[key] is not None:
            summary[key] = info[key]
    if not summary:
        return None, []
    warnings: list[str] = []
    duration = summary.get('duration')
    if isinstance(duration, (int, float)) and duration <= 0:
        warnings.append('成片时长异常（<= 0 秒），请抽帧或用播放器核对')
    has_audio = summary.get('has_audio') if 'has_audio' in summary else summary.get('hasAudio')
    if has_audio is False:
        warnings.append('成片未检测到音轨（静音视频），如需配音/台词请核对')
    return summary, warnings
