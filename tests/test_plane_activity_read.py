"""What the channel read says about a nudge and a comment; private synthetic data only."""
import json
from uuid import uuid4

import pytest

from tests.plane_fixtures import ro
from tests.test_task_operations import estate, _manager_route  # noqa: F401
from tests.test_task_operations import _feedback_human
from claudlobby.message_payload import MessageBody
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.view import _fetch_channel
from claudlobby import task_operations


@pytest.mark.parametrize('assigned', [False, True])
def test_a_nudge_reads_as_a_question_about_its_task(estate, assigned):
    ctx, _ = estate
    task = task_operations.admit(ctx, str(uuid4()), title='Fixture task')
    if assigned:
        task_operations.assign(ctx, str(uuid4()), task.task_id, bot_id='worker')
    reason = 'Check\nfixture <status> — please.'
    nudge = task_operations.nudge(ctx, str(uuid4()), task.task_id, reason=reason, route=_manager_route(ctx))
    with ro(ctx.root) as conn:
        thread = _fetch_channel(conn, {}, 10, 'example')['threads'][0]
    (message,) = [m for m in thread['messages'] if m['msg_id'] == nudge.message_id]
    assert (message['emitter'], message['message_class'], message['command_type']) == (
        'claudlobby.tasks.v1', 'task_request', 'query')
    assert message['work_item_id'] == thread['work_item_id'] and not message['truncated']
    assert (message['assignment_id'] is not None) is assigned
    body = json.loads(message['body'])
    assert body['kind'] == 'task_nudge' and body['reason'] == reason and body['task_id'] == task.task_id


def test_a_comment_on_queued_work_is_chat_and_never_a_dispatch(estate):
    ctx, conn = estate
    task = task_operations.admit(ctx, str(uuid4()), title='Queued work')
    human = _feedback_human(ctx, conn)
    feedback = task_operations.feedback(human, str(uuid4()), task.task_id,
        body=MessageBody('Consider <this> next.'), expected_assignment_id=None,
        route=_manager_route(human))
    emit_batch(ctx.root, [{'event_type': 'transmission', 'emitter': 'synthetic-carrier',
        'event_id': 'ev_' + uuid4().hex, 'occurred_at': '2026-10-10T00:00:00Z',
        'fleet': 'example', 'payload': {'msg_id': feedback.message_id, 'attempt_no': 1,
            'carrier': 'tmux', 'destination': 'bot:example/manager', 'state': 'pane_submitted'}}])
    with ro(ctx.root) as reader:
        thread = _fetch_channel(reader, {}, 10, 'example')['threads'][0]
    assert thread['delivered'] and feedback.task.state == 'queued'
    assert feedback.task.current_assignment is None
    message = thread['messages'][0]
    assert message['message_class'] == 'chat' and message['assignment_id'] is None
    assert message['body'] == 'Consider <this> next.'
