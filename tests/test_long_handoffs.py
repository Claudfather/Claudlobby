"""The sizes `specialist-team-lead.md` names hold: a long text with line breaks is recorded and read back whole."""
import json
from uuid import uuid4

from claudlobby import assignment_delivery
from claudlobby.__main__ import main
from claudlobby.message_transport import TransportOutcome
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_message_write_cli import (  # noqa: F401
    _assigned, _call, _delivery_call, _generated, _human, _native, _reply_call, _show_call, no_receipt_to_wait_for)
from tests.test_task_read_cli import active  # noqa: F401

TEXT = "".join(f"Line {number}: open from nine to five, 7 € a visit.\n" for number in range(1, 400))
TEXT = TEXT.encode()[:15_990].decode(errors="ignore") + "\nThe end."


def _shown(capsys, root, message_id):
    assert main(["--root", str(root), "--json", "message", "show", message_id]) == 0
    return json.loads(capsys.readouterr().out)["data"]["message"]["body"]


def test_a_handoff_of_the_named_size_is_read_back_as_written(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    _generated(monkeypatch, root, host.installation)
    _, _, assigned = _assigned(root)
    real, typed = assignment_delivery.deliver, []

    def transport(_, destination, *, message_id, body, **_options):
        typed.append(body)
        return TransportOutcome("submitted", "sha256:" + "a" * 64, len(body.encode()), 0)

    monkeypatch.setattr(assignment_delivery, "deliver", lambda *args, **kwargs: real(*args, transport=transport, **kwargs))
    assert 15_990 < len(TEXT.encode()) <= 16_000
    _delivery_call(capsys, root, assigned.assignment_id, "--text", TEXT, "--request-id", str(uuid4()), expected=5)
    assert len(typed) == 1 and typed[0].endswith(TEXT)
    # The way the shared rules tell a bot to read it, as the bot that got the assignment.
    _generated(monkeypatch, root, host.installation, bot="worker")
    message = _show_call(capsys, root, assigned.assignment_id)["delivery"]["message_id"]
    assert _shown(capsys, root, message) == TEXT


def test_a_reply_of_the_named_size_reaches_the_person_whole(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    _human(monkeypatch, host.installation)
    _native(monkeypatch, [])
    question = _call(capsys, root, "--to", "worker", "--text", "Write the post", "--request-id", str(uuid4()),
                     expected=5)["data"]["message_id"]
    _generated(monkeypatch, root, host.installation, bot="worker")
    answer = _reply_call(capsys, root, question, "--text", TEXT, "--request-id", str(uuid4()), expected=0)["data"]
    _human(monkeypatch, host.installation)
    assert _shown(capsys, root, answer["message_id"]) == TEXT
