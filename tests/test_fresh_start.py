"""#2713: `bot start --fresh`, the way out for a bot whose start refuses to continue.

A start that cannot continue the retained session refuses, and systemd retries
it, which leaves its Linux unit `activating` between tries, or `failed`. A start
takes the fresh path a restart takes (#2696): it renews the receipt last before
the effect, starts the unit, and proves that SessionStart confirmed the new
identity. A plain start of such a unit still refuses, as before.
"""

import pytest

from claudlobby import native_session
from claudlobby.__main__ import main
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_bot_operations import _worker_cli


def _older_bot(bot_dir):
    """A bot from before receipts, whose launch refuses (the refusal production saw)."""
    native_session._path(bot_dir).unlink()
    (bot_dir / "data/.spawn").touch()


@pytest.mark.parametrize("left", ["stopped", "failed", "activating"])
@pytest.mark.parametrize("receipt", ["retained", "older bot"])
def test_a_fresh_start_of_a_bot_that_is_down_starts_a_new_session(
        cold, monkeypatch, capsys, left, receipt):  # noqa: F811
    worker = _worker_cli(cold, monkeypatch, capsys)
    native, target = worker.native, worker.native.target
    bot_dir = worker.root / "runtime/bots/worker"
    if left == "stopped":
        assert worker.call("bot", "stop", "worker")["data"]["state"] == "stopped"
    else:
        worker.host.states[target] = f"enabled loaded {left}"
    original = native_session.read(bot_dir)
    if receipt == "older bot":
        _older_bot(bot_dir)
    before = list(native.actions)
    started = worker.call("bot", "start", "worker", "--fresh")["data"]
    assert started["state"] == "running" and started["changed"] is True
    assert started["handoff"] == "fresh_session"
    renewed = native_session.read(bot_dir)
    assert renewed["session_id"] != original["session_id"] and renewed["pending"] is False
    if receipt == "retained":
        # The fresh session's resume reads the handoff of the session it replaced (#2924).
        assert native_session.predecessor(bot_dir, renewed["session_id"]) == original["session_id"]
    assert native.actions == before + ["start"]
    assert worker.host.states[target] == "enabled loaded active"


def test_the_fresh_start_says_it_started_a_fresh_session(cold, monkeypatch, capsys):  # noqa: F811
    worker = _worker_cli(cold, monkeypatch, capsys)
    worker.host.states[worker.native.target] = "enabled loaded activating"
    assert main(["--root", str(worker.root), "bot", "start", "worker", "--fresh"]) == 0
    assert "example/worker: started into a fresh session; readiness=bridge_ready" in capsys.readouterr().out


@pytest.mark.parametrize("left", ["failed", "activating"])
def test_a_plain_start_keeps_the_retained_session(cold, monkeypatch, capsys, left):  # noqa: F811
    """Without --fresh nothing renews: a failed unit starts on the same session, and an
    activating one still refuses as before."""
    worker = _worker_cli(cold, monkeypatch, capsys)
    bot_dir = worker.root / "runtime/bots/worker"
    worker.host.states[worker.native.target] = f"enabled loaded {left}"
    original = native_session.read(bot_dir)["session_id"]
    if left == "failed":
        started = worker.call("bot", "start", "worker")["data"]
        assert started["handoff"] == "not_applicable" and worker.native.actions == ["start"]
    else:
        refused = worker.call("bot", "start", "worker", expected=4)
        assert "activating" in refused["error"]["message"] and worker.native.actions == []
    assert native_session.read(bot_dir)["session_id"] == original


def test_a_fresh_start_of_a_running_bot_points_at_a_fresh_restart(cold, monkeypatch, capsys):  # noqa: F811
    """A start leaves a running session alone, so --fresh there would be ignored: it is
    refused before any effect, and the receipt is not renewed."""
    worker = _worker_cli(cold, monkeypatch, capsys)
    receipt = native_session._path(worker.root / "runtime/bots/worker").read_bytes()
    refused = worker.call("bot", "start", "worker", "--fresh", expected=4)
    assert refused["error"]["code"] == "conflict"
    assert "bot restart --fresh" in refused["error"]["message"]
    assert worker.native.actions == []
    assert native_session._path(worker.root / "runtime/bots/worker").read_bytes() == receipt
