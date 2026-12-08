"""Session management helpers."""

from app.agent.runtime import runtime
from app.persistence import conversations as conv_db
from app.persistence import harness_runs as run_store


def canonical_session(project: str, conversation: dict) -> dict:
    for message in conversation.get('messages', []):
        receipt = message.get('execution')
        if not receipt or not receipt.get('id'):
            continue
        durable = run_store.get(project, receipt['id'])
        canonical = (durable or {}).get('execution') or conv_db.get_run(project, receipt['id'])
        if canonical and canonical.get('session_id') == conversation['id']:
            message['execution'] = canonical
        elif runtime.enabled(project):
            message.pop('execution', None)
    return conversation
