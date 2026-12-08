"""Centralized SQLite DDL definitions and one-time schema initialization."""

import sqlite3

PRODUCTION_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS production_tasks(
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    chapter_count INTEGER NOT NULL,
    cover TEXT NOT NULL,
    mode TEXT NOT NULL,
    parameters TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    deleted_at REAL
);
CREATE TABLE IF NOT EXISTS production_episodes(
    task_id TEXT NOT NULL,
    episode_id TEXT NOT NULL,
    title TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(task_id, episode_id),
    FOREIGN KEY(task_id) REFERENCES production_tasks(id)
);
CREATE TABLE IF NOT EXISTS production_documents(
    task_id TEXT NOT NULL,
    episode_id TEXT NOT NULL,
    name TEXT NOT NULL,
    content TEXT NOT NULL,
    PRIMARY KEY(task_id, episode_id, name),
    FOREIGN KEY(task_id, episode_id) REFERENCES production_episodes(task_id, episode_id)
);
CREATE TABLE IF NOT EXISTS production_steps(
    task_id TEXT NOT NULL,
    episode_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY(task_id, episode_id, stage),
    FOREIGN KEY(task_id, episode_id) REFERENCES production_episodes(task_id, episode_id)
);
"""


PRODUCTION_DOCUMENT_FILES_SCHEMA = (
    'CREATE TABLE IF NOT EXISTS production_document_files('
    'task_id TEXT,episode_id TEXT,name TEXT,file_id TEXT NOT NULL,'
    'PRIMARY KEY(task_id,episode_id,name))'
)

CATALOG_FILE_VERSIONS_SCHEMA = (
    'CREATE TABLE IF NOT EXISTS file_versions ('
    'file_id TEXT,version INTEGER,relative_path TEXT NOT NULL,digest TEXT NOT NULL,'
    'PRIMARY KEY(file_id,version))'
)


def init_global_schema(db: sqlite3.Connection) -> None:
    """Initialize all tables and indexes in the global agent SQLite database."""
    db.execute(
        'CREATE TABLE IF NOT EXISTS conversations ('
        'project TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(project, id))'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS executions ('
        'project TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(project, id))'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS trajectory_events ('
        'project TEXT NOT NULL, session_id TEXT NOT NULL, run_id TEXT NOT NULL, '
        'seq INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(project, run_id, seq))'
    )
    db.execute('CREATE INDEX IF NOT EXISTS ix_trajectory_session ON trajectory_events(project, session_id)')
    db.execute(
        'CREATE TABLE IF NOT EXISTS compactions ('
        'project TEXT NOT NULL, session_id TEXT NOT NULL, payload TEXT NOT NULL, '
        'PRIMARY KEY(project, session_id))'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS run_events ('
        'project TEXT NOT NULL, run_id TEXT NOT NULL, seq INTEGER NOT NULL, '
        'payload TEXT NOT NULL, PRIMARY KEY(project, run_id, seq))'
    )
    db.execute('CREATE INDEX IF NOT EXISTS ix_run_events_run ON run_events(project, run_id)')
    db.execute(
        'CREATE TABLE IF NOT EXISTS goals ('
        'project TEXT NOT NULL, session_id TEXT NOT NULL, payload TEXT NOT NULL, '
        'PRIMARY KEY(project, session_id))'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS harness_runs ('
        'project TEXT NOT NULL, id TEXT NOT NULL, session_id TEXT NOT NULL, '
        'request_id TEXT NOT NULL, input_hash TEXT NOT NULL, status TEXT NOT NULL, '
        'lease_until INTEGER NOT NULL, payload TEXT NOT NULL, '
        'PRIMARY KEY(project, id), UNIQUE(project, session_id, request_id))'
    )
    db.execute(
        'CREATE UNIQUE INDEX IF NOT EXISTS ix_harness_active ON harness_runs(project, session_id) WHERE lease_until>0'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS harness_events ('
        'project TEXT NOT NULL, run_id TEXT NOT NULL, seq INTEGER NOT NULL, '
        'payload TEXT NOT NULL, PRIMARY KEY(project, run_id, seq))'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS harness_checkpoints ('
        'project TEXT NOT NULL, run_id TEXT NOT NULL, payload TEXT NOT NULL, '
        'PRIMARY KEY(project, run_id))'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS harness_tool_calls ('
        'project TEXT NOT NULL, run_id TEXT NOT NULL, call_key TEXT NOT NULL, '
        'name TEXT NOT NULL, is_write INTEGER NOT NULL, status TEXT NOT NULL, '
        'PRIMARY KEY(project, run_id, call_key))'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS workspace_files ('
        'id TEXT PRIMARY KEY, project TEXT NOT NULL, session_id TEXT, collection_id TEXT, '
        'name TEXT, suffix TEXT, size INTEGER, digest TEXT, status TEXT, text TEXT, '
        'error TEXT, created INTEGER, source TEXT)'
    )
    if 'source' not in {r[1] for r in db.execute('PRAGMA table_info(workspace_files)')}:
        db.execute('ALTER TABLE workspace_files ADD COLUMN source TEXT')
    db.execute('CREATE INDEX IF NOT EXISTS ix_workspace_project ON workspace_files(project)')
    db.execute(
        'CREATE TABLE IF NOT EXISTS knowledge (id TEXT PRIMARY KEY, project TEXT NOT NULL, payload TEXT NOT NULL)'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS plugins ('
        'id TEXT PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL)'
    )
    try:
        db.execute(
            'CREATE VIRTUAL TABLE IF NOT EXISTS file_index USING fts5('
            "text, project UNINDEXED, file_id UNINDEXED, part UNINDEXED, tokenize='trigram')"
        )
    except Exception:
        db.execute('CREATE TABLE IF NOT EXISTS file_index (text TEXT, project TEXT, file_id TEXT, part INTEGER)')
    db.execute(
        'CREATE TABLE IF NOT EXISTS workspace_locations ('
        'file_id TEXT PRIMARY KEY, project TEXT NOT NULL, relative_path TEXT NOT NULL, '
        'origin TEXT NOT NULL, category TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, '
        'UNIQUE(project, relative_path))'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS workspace_links ('
        'project TEXT NOT NULL, session_id TEXT NOT NULL, file_id TEXT NOT NULL, '
        'PRIMARY KEY(project, session_id, file_id))'
    )
    if 'role' not in {r[1] for r in db.execute('PRAGMA table_info(workspace_links)')}:
        db.execute('ALTER TABLE workspace_links ADD COLUMN role TEXT')
    db.execute(
        'CREATE TABLE IF NOT EXISTS workspace_versions ('
        'file_id TEXT NOT NULL, version INTEGER NOT NULL, relative_path TEXT NOT NULL, '
        'digest TEXT NOT NULL, PRIMARY KEY(file_id, version))'
    )
    db.commit()


def init_mirror_schema(db: sqlite3.Connection) -> None:
    """Initialize portable project workspace mirror database tables."""
    db.execute('CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)')
    db.execute("INSERT OR REPLACE INTO meta VALUES('schema_version', '1')")
    db.execute(
        'CREATE TABLE IF NOT EXISTS files('
        'file_id TEXT PRIMARY KEY, relative_path TEXT, origin TEXT, category TEXT, '
        'version INTEGER, name TEXT, digest TEXT)'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS links(session_id TEXT, file_id TEXT, role TEXT, PRIMARY KEY(session_id, file_id))'
    )
    if 'role' not in {r[1] for r in db.execute('PRAGMA table_info(links)')}:
        db.execute('ALTER TABLE links ADD COLUMN role TEXT')
    db.execute(
        'CREATE TABLE IF NOT EXISTS versions('
        'file_id TEXT, version INTEGER, relative_path TEXT, digest TEXT, PRIMARY KEY(file_id, version))'
    )
