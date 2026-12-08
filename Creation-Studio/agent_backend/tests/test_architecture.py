"""Architecture ratchet tests enforcing clean layering and preventing structural regressions."""

import ast
from contextlib import closing
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1] / 'app'
ALLOWED_TOP_LEVEL_DIRS = {'agent', 'api', 'core', 'persistence', 'schemas', 'services'}
ALLOWED_TOP_LEVEL_FILES = {'__init__.py', 'main.py'}


def _iter_py(root: Path):
    for path in sorted(root.rglob('*.py')):
        if '__pycache__' not in path.parts:
            yield path


def _imports_of(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding='utf-8'))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append(node.module)
    return found


def test_app_root_has_only_standard_subpackages_and_entrypoint():
    dirs = {p.name for p in APP_ROOT.iterdir() if p.is_dir() and p.name != '__pycache__'}
    files = {p.name for p in APP_ROOT.iterdir() if p.is_file()}
    assert dirs == ALLOWED_TOP_LEVEL_DIRS, f'Unexpected top-level directories: {dirs ^ ALLOWED_TOP_LEVEL_DIRS}'
    assert files == ALLOWED_TOP_LEVEL_FILES, f'Unexpected top-level files: {files ^ ALLOWED_TOP_LEVEL_FILES}'


def test_main_entrypoint_stays_slim():
    lines = (APP_ROOT / 'main.py').read_text(encoding='utf-8').splitlines()
    assert len(lines) < 100, f'app/main.py grew to {len(lines)} lines (limit: <100)'


def test_sqlite_and_ddl_stay_strictly_inside_persistence():
    offenders_sqlite: list[str] = []
    offenders_ddl: list[str] = []
    for path in _iter_py(APP_ROOT):
        rel = path.relative_to(APP_ROOT)
        text = path.read_text(encoding='utf-8')
        if ('CREATE TABLE' in text or 'CREATE VIRTUAL TABLE' in text) and rel.as_posix() != 'persistence/schema.py':
            offenders_ddl.append(rel.as_posix())
        if 'persistence' in rel.parts:
            continue
        imports = _imports_of(path)
        if any(mod == 'sqlite3' or mod.startswith('sqlite3.') for mod in imports):
            offenders_sqlite.append(rel.as_posix())
    assert not offenders_sqlite, f'Direct sqlite3 import outside persistence: {offenders_sqlite}'
    assert not offenders_ddl, f'DDL statement outside persistence/schema.py: {offenders_ddl}'


def test_sqlite_foreign_keys_enabled_on_every_connection(tmp_path, monkeypatch):
    from app.persistence import engine as db_engine

    monkeypatch.setattr(db_engine, 'DB', tmp_path / 'fk_check.db')
    with closing(db_engine.connect()) as first:
        assert first.execute('PRAGMA foreign_keys').fetchone()[0] == 1
    # Second connection hits the _INITIALIZED cache and must still enforce connection-scoped PRAGMAs.
    with closing(db_engine.connect()) as second:
        assert second.execute('PRAGMA foreign_keys').fetchone()[0] == 1


def test_core_layer_has_no_upward_dependencies():
    forbidden = ('app.agent', 'app.api', 'app.services', 'app.persistence', 'app.main')
    violations = [
        f'{path.relative_to(APP_ROOT)} -> {mod}'
        for path in _iter_py(APP_ROOT / 'core')
        for mod in _imports_of(path)
        if any(mod == prefix or mod.startswith(prefix + '.') for prefix in forbidden)
    ]
    assert not violations, f'Forbidden upward dependencies from app/core: {violations}'


def test_persistence_layer_never_depends_on_services_api_or_main():
    forbidden = ('app.services', 'app.api', 'app.main')
    violations = [
        f'{path.relative_to(APP_ROOT)} -> {mod}'
        for path in _iter_py(APP_ROOT / 'persistence')
        for mod in _imports_of(path)
        if any(mod == prefix or mod.startswith(prefix + '.') for prefix in forbidden)
    ]
    assert not violations, f'Forbidden upward dependencies from app/persistence: {violations}'


def test_services_layer_never_imports_api_or_main():
    forbidden = ('app.api', 'app.main')
    violations = [
        f'{path.relative_to(APP_ROOT)} -> {mod}'
        for path in _iter_py(APP_ROOT / 'services')
        for mod in _imports_of(path)
        if any(mod == prefix or mod.startswith(prefix + '.') for prefix in forbidden)
    ]
    assert not violations, f'Forbidden upward dependencies from app/services: {violations}'


def test_agent_core_never_depends_on_api_or_main():
    forbidden_prefixes = (
        'app.api',
        'app.main',
        'app.services.chat.orchestrator',
        'app.services.chat.streamer',
        'app.services.oneclick',
    )
    violations: list[str] = []
    for path in _iter_py(APP_ROOT / 'agent'):
        for mod in _imports_of(path):
            if any(mod == prefix or mod.startswith(prefix + '.') for prefix in forbidden_prefixes):
                violations.append(f'{path.relative_to(APP_ROOT)} -> {mod}')
    assert not violations, f'Forbidden upward dependencies from app/agent: {violations}'


def test_decomposed_runtime_and_fs_tools_stay_bounded():
    limits = {
        'agent/runtime/runtime.py': 450,
        'agent/runtime/exceptions.py': 200,
        'agent/runtime/decision.py': 450,
        'agent/runtime/executor.py': 450,
        'agent/tools/fs_tools.py': 150,
        'agent/tools/fs_common.py': 250,
        'agent/tools/fs_read_tools.py': 400,
        'agent/tools/fs_write_tools.py': 450,
        'agent/tools/shell_tools.py': 250,
    }
    oversized = []
    for rel, max_lines in limits.items():
        count = len((APP_ROOT / rel).read_text(encoding='utf-8').splitlines())
        if count > max_lines:
            oversized.append(f'{rel}: {count} > {max_lines}')
    assert not oversized, f'Decomposed modules exceeded line guardrails: {oversized}'


def test_core_json_routes_expose_explicit_openapi_response_schemas():
    from app.main import app

    spec = app.openapi()
    typed = []
    for path, ops in spec['paths'].items():
        for method, op in ops.items():
            schema = (
                op.get('responses', {}).get('200', {}).get('content', {}).get('application/json', {}).get('schema', {})
            )
            if '$ref' in schema or (schema.get('type') == 'array' and '$ref' in schema.get('items', {})):
                typed.append(f'{method.upper()} {path}')
    assert len(typed) >= 25, f'Expected >=25 typed core JSON routes, found {len(typed)}'


def test_no_router_for_dependency_closure_antipattern():
    offenders = [
        str(path.relative_to(APP_ROOT))
        for path in _iter_py(APP_ROOT)
        if 'def router_for(' in path.read_text(encoding='utf-8')
    ]
    assert not offenders, f'Deprecated router_for closure found in: {offenders}'


def test_legacy_oneclick_module_removed():
    assert not (APP_ROOT / 'oneclick.py').exists()
    assert not (APP_ROOT / 'oneclick_sql.py').exists()
    assert not (APP_ROOT / 'oneclick_upload.py').exists()


def test_all_app_files_use_lf_line_endings():
    crlf = [str(path.relative_to(APP_ROOT)) for path in _iter_py(APP_ROOT) if b'\r\n' in path.read_bytes()]
    assert not crlf, f'Files with CRLF line endings: {crlf}'
