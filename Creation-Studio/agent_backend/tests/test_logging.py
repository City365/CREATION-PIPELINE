"""Unit tests for structured logging context propagation and async isolation."""

import asyncio
import logging

import pytest

from app.core.logging import ContextFilter, bind_log_context, configure_logging, current_log_context, get_logger


def test_bind_log_context_nests_and_restores():
    assert current_log_context() == {'project_id': '-', 'session_id': '-', 'run_id': '-'}
    with bind_log_context(project_id='p1', session_id='s1'):
        assert current_log_context() == {'project_id': 'p1', 'session_id': 's1', 'run_id': '-'}
        with bind_log_context(run_id='r1'):
            assert current_log_context() == {'project_id': 'p1', 'session_id': 's1', 'run_id': 'r1'}
        assert current_log_context() == {'project_id': 'p1', 'session_id': 's1', 'run_id': '-'}
    assert current_log_context() == {'project_id': '-', 'session_id': '-', 'run_id': '-'}


def test_context_filter_injects_fields_into_log_record():
    configure_logging('INFO')
    logger = get_logger('app.test.structured')
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Capture()
    handler.addFilter(ContextFilter())
    logger.addHandler(handler)
    try:
        with bind_log_context(project_id='proj-x', session_id='sess-y', run_id='run-z'):
            logger.info('hello structured log')
    finally:
        logger.removeHandler(handler)

    assert len(records) == 1
    rec = records[0]
    assert rec.project_id == 'proj-x'
    assert rec.session_id == 'sess-y'
    assert rec.run_id == 'run-z'


@pytest.mark.asyncio
async def test_bind_log_context_isolated_across_concurrent_tasks():
    observed = {}

    async def worker(tag: str, delay: float):
        with bind_log_context(project_id=f'p-{tag}', session_id=f's-{tag}', run_id=f'r-{tag}'):
            await asyncio.sleep(delay)
            observed[tag] = current_log_context()

    await asyncio.gather(worker('a', 0.03), worker('b', 0.01))
    assert observed['a'] == {'project_id': 'p-a', 'session_id': 's-a', 'run_id': 'r-a'}
    assert observed['b'] == {'project_id': 'p-b', 'session_id': 's-b', 'run_id': 'r-b'}
