"""SQLite connection factory and low-level database utilities."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from app.core.config import BACKEND_ROOT
from app.core.logging import get_logger
from app.persistence.schema import init_global_schema

logger = get_logger(__name__)

DB = Path(os.getenv('WMD_AGENT_DB') or BACKEND_ROOT / 'data' / 'conversations.db')
_INITIALIZED: set[tuple[str, int]] = set()


def connect() -> sqlite3.Connection:
    """Open a connection to the global agent SQLite DB, initializing schema once per DB file."""
    path = Path(DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    # Connection-scoped PRAGMAs must be applied on every new connection (SQLite defaults foreign_keys=OFF).
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA busy_timeout=10000')
    db.execute('PRAGMA synchronous=NORMAL')
    try:
        stat = path.stat()
        key = (str(path.resolve()), stat.st_ino)
    except OSError:
        key = None
    if key is None or key not in _INITIALIZED:
        init_global_schema(db)
        try:
            stat = path.stat()
            _INITIALIZED.add((str(path.resolve()), stat.st_ino))
        except OSError:
            pass
    return db


def init_database() -> None:
    """Eagerly initialize the configured database during application startup."""
    with closing(connect()):
        pass
    logger.info('Initialized global SQLite database path=%s', DB)


def backup_database(dst_path: Path) -> None:
    """Perform a consistent online SQLite backup (safe under WAL mode)."""
    with closing(connect()) as src, closing(sqlite3.connect(dst_path)) as dst:
        src.backup(dst)


def query_readonly(db_path: Path, query: str) -> list[tuple]:
    """Run a read-only immutable SQLite query against an arbitrary database file."""
    if not db_path.is_file():
        return []
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        return db.execute(query).fetchall()
