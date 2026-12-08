"""Lazy loader for vendor short-drama canonical parsers (no import-time side effects)."""

import importlib.util
import sys
from functools import lru_cache

from app.core.config import STUDIO_ROOT

SKILL_DIR = STUDIO_ROOT / 'vendor' / 'drama-skills' / 'short-drama'


@lru_cache(maxsize=1)
def get_canonical():
    """Load the vendor short-drama dashboard module on first use."""
    existing = sys.modules.get('oneclick_canonical_desk')
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(
        'oneclick_canonical_desk',
        SKILL_DIR / 'scripts' / 'dashboard_server.py',
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f'无法加载短剧解析模块：{SKILL_DIR}')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module
