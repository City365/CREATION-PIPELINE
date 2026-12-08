"""Structured logging setup with request/run context propagation via contextvars."""

import contextvars
import logging
import os
from contextlib import contextmanager

_PROJECT_ID: contextvars.ContextVar[str] = contextvars.ContextVar('log_project_id', default='-')
_SESSION_ID: contextvars.ContextVar[str] = contextvars.ContextVar('log_session_id', default='-')
_RUN_ID: contextvars.ContextVar[str] = contextvars.ContextVar('log_run_id', default='-')

_CONFIGURED = False


class ContextFilter(logging.Filter):
    """Inject project_id, session_id, and run_id into every LogRecord."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.project_id = _PROJECT_ID.get()
        record.session_id = _SESSION_ID.get()
        record.run_id = _RUN_ID.get()
        return True


def current_log_context() -> dict[str, str]:
    return {
        'project_id': _PROJECT_ID.get(),
        'session_id': _SESSION_ID.get(),
        'run_id': _RUN_ID.get(),
    }


@contextmanager
def bind_log_context(
    *,
    project_id: str | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
):
    """Temporarily bind request/run tracing identifiers for the current async task or thread."""
    tokens = []
    if project_id is not None:
        tokens.append((_PROJECT_ID, _PROJECT_ID.set(str(project_id) or '-')))
    if session_id is not None:
        tokens.append((_SESSION_ID, _SESSION_ID.set(str(session_id) or '-')))
    if run_id is not None:
        tokens.append((_RUN_ID, _RUN_ID.set(str(run_id) or '-')))
    try:
        yield
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)


def configure_logging(level: str | None = None) -> None:
    """Configure the 'app' logger hierarchy once with structured tracing metadata."""
    global _CONFIGURED
    raw_level = (level or os.getenv('WMD_AGENT_LOG_LEVEL') or 'INFO').strip().upper()
    numeric_level = getattr(logging, raw_level, logging.INFO)
    app_logger = logging.getLogger('app')
    app_logger.setLevel(numeric_level)
    if _CONFIGURED:
        return
    context_filter = ContextFilter()
    handler = logging.StreamHandler()
    handler.setLevel(numeric_level)
    handler.addFilter(context_filter)
    handler.setFormatter(
        logging.Formatter(
            fmt='%(asctime)s %(levelname)s [%(name)s] '
            '[project=%(project_id)s session=%(session_id)s run=%(run_id)s] %(message)s',
            datefmt='%Y-%m-%d %H:%M:%S',
        )
    )
    app_logger.addHandler(handler)
    app_logger.propagate = False
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    """Return a module logger under the app hierarchy with tracing context filter attached."""
    logger = logging.getLogger(name)
    if not any(isinstance(f, ContextFilter) for f in logger.filters):
        logger.addFilter(ContextFilter())
    return logger
