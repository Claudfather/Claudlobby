"""What the markers `quarantine` and `every_push` must name, shared by CI collection and its probes."""

import pytest


def quarantine_problem(mark) -> str | None:
    """Why a ``quarantine`` marker is refused, or None when it is fine.

    A quarantined test leaves CI's required lanes; it still runs, visibly, in
    the quarantine workflow that nothing requires. So the marker must name the
    issue that tracks bringing it back, ``quarantine(issue=<number>)``: one
    that names none has been removed from the gate with no way back."""
    issue = mark.kwargs.get("issue")
    if isinstance(issue, bool) or not isinstance(issue, int) or issue <= 0:
        return "must name its tracking issue: @pytest.mark.quarantine(issue=<number>)"
    return None


def every_push_problem(mark) -> str | None:
    """Why an ``every_push`` marker is refused, or None when it is fine.

    A slow test runs on a push only when it covers what changed (tests/linux_choice.py).
    This marker is the exception, and each one makes every push slower, so it says why."""
    reason = mark.kwargs.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return "must say why: @pytest.mark.every_push(reason=<text>)"
    return None


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """Refuse a quarantine that names no tracking issue, and an every_push without its reason, in
    every lane. It runs before -m deselects anything, so the required lane refuses it too."""
    refused = [
        f"{item.nodeid}: {problem}"
        for item in items
        for name, problem_of in (("quarantine", quarantine_problem), ("every_push", every_push_problem))
        for mark in item.iter_markers(name)
        if (problem := problem_of(mark))
    ]
    if refused:
        raise pytest.UsageError("test marker(s) without what they must name:\n  " + "\n  ".join(refused))
