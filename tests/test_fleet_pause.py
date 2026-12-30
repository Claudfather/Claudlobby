"""`fleet pause` and `fleet resume` (#2065): who may, what is recorded and what each view says."""

from functools import partial
import json
import os
import sqlite3
import stat
from types import SimpleNamespace

import pytest

from claudlobby import brief, env_tiers, fleet_pause as operation, pause_record, status, switches
from claudlobby.__main__ import main
from claudlobby.brief import BOOT_CHAR_BUDGET
from claudlobby.paths import load_lib_module
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.spool import spool_path
from tests.conftest import read_fleet_events
from tests.package_fixtures import source_package
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — selected activation and short paths
from tests.test_releases import installed  # noqa: F401 — cold fixture dependency
from tests.test_task_write_cli import _call, active  # noqa: F401 — real selected activation fixture

DENIED = "only a person at this computer or this fleet's manager may pause or resume it"
KEPT = "a person set this pause, so a bot cannot take it back"
HOLDS = ["The check-in beat starts no new work until `fleet resume`. No bot is stopped: running "
         "work goes on, and alerts, the overdue digest and messages still come. Only a worker's "
         "report that could not be typed into the manager's box waits in `brief` until then.",
         "Other timers keep running: the health check, scheduled briefings, and the audit sweep where it is on."]
UNREADABLE = ("Paused: the pause record cannot be read. The check-in beat holds, but for one "
              "check-in every six hours by default; `fleet resume` removes the record.")


def _record(root):
    return root / "state/fleet-pause/example.json"


def _events(root):
    rows = map(json.loads, read_fleet_events(root).splitlines())
    return [row for row in rows if row["type"] in {"fleet_paused", "fleet_resumed"}]


def _say(capsys, root, *argv):
    assert main(["--root", str(root), *argv]) == 0
    return capsys.readouterr().out.splitlines()


def _generated(monkeypatch, root, release):
    for key, value in {"CLAUDLOBBY_ROOT": str(root), "FLEET_ROOT": str(root), "FLEET_NAME": "example",
                       "CLAUDLOBBY_INSTALLATION": str(release.directory)}.items():
        monkeypatch.setenv(key, value)


def _as_bot(monkeypatch, root, bot):
    monkeypatch.setenv("BOT_ID", bot)
    monkeypatch.setenv("BOT_DIR", str(root / "runtime/bots" / bot))


def _manager(monkeypatch, capsys, root, release):
    """Runs a `fleet` command as the fleet's manager; around it, a person at this computer asks."""
    def run(*argv, **options):
        with monkeypatch.context() as env:
            _generated(env, root, release)
            _as_bot(env, root, "manager")
            return _call(capsys, root, "fleet", *argv, **options)
    return run


def _line(**changes):
    record = {"by": "operator", "reason": "hold", "request_id": "r", "since": "2026-12-25T14:00:00Z"}
    record.update(changes)
    return json.dumps({k: v for k, v in record.items() if v is not None}, sort_keys=True) + "\n"


def _closed_folder(path):
    path.write_text(_line())
    path.parent.chmod(0)


def _no_permission(path):
    path.write_text(_line())
    path.chmod(0)


SPOILS = {
    "damaged": lambda path: path.write_text('{"by": "operator", \n'),
    "missing-key": lambda path: path.write_text(_line(since=None)),
    "not-a-string": lambda path: path.write_text(_line(request_id=7)),
    "two-lines": lambda path: path.write_text(_line() * 2),
    "by-not-an-alias": lambda path: path.write_text(_line(by="bot f")),
    "since-not-a-time": lambda path: path.write_text(_line(since="yesterday")),
    "reason-of-two-lines": lambda path: path.write_text(_line(reason="two\nlines")),
    "other-spacing": lambda path: path.write_text(
        json.dumps(json.loads(_line()), sort_keys=True, separators=(",", ":")) + "\n"),
    "over-the-size-limit": lambda path: path.write_text(_line(request_id="r" * 20000)),
    "a-folder-in-its-place": lambda path: path.mkdir(),
    "dangling-link": lambda path: path.symlink_to(path.with_name("nowhere")),
}
if os.geteuid() != 0:  # root reads and searches past mode 000
    SPOILS.update({"no-read-permission": _no_permission, "closed-folder": _closed_folder})


def _spoil(root, name):
    _record(root).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    SPOILS[name](_record(root))


@pytest.mark.parametrize("name", SPOILS)
def test_a_record_that_is_not_exactly_one_reads_as_unreadable(tmp_path, name):
    _spoil(tmp_path, name)
    try:
        read = pause_record.read_pause(tmp_path, "example")
    finally:
        _record(tmp_path).parent.chmod(0o700)
    assert read == {"state": "unreadable"}
    assert pause_record.pause_line(read) == UNREADABLE


def test_a_folder_that_links_to_nothing_reads_as_unreadable(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state/fleet-pause").symlink_to(tmp_path / "nowhere")
    assert pause_record.read_pause(tmp_path, "example") == {"state": "unreadable"}


def test_a_record_corrected_by_hand_with_a_plain_letter_reads_as_paused(tmp_path):
    typed = _line(reason="café").replace(json.dumps("é")[1:-1], "é")
    _record(tmp_path).parent.mkdir(parents=True)
    _record(tmp_path).write_text(typed, encoding="utf-8")
    assert pause_record.read_pause(tmp_path, "example")["reason"] == "café"


def test_pause_replaces_an_unreadable_record_and_resume_removes_it(active, capsys):  # noqa: F811
    root, _release = active
    for name in SPOILS:
        _spoil(root, name)
        paused = _call(capsys, root, "fleet", "pause", "--reason", "again")["data"]
        assert paused["changed"] is True and paused["pause"]["reason"] == "again", name
        assert pause_record.read_pause(root, "example")["state"] == "paused", name
        _record(root).unlink()
        _spoil(root, name)
        assert _say(capsys, root, "fleet", "resume") == [
            "example: resumed. The pause record could not be read; it is removed."], name
        assert not os.path.lexists(_record(root)), name
    removed = _events(root)[-1]["data"]
    assert removed["paused_since"] is removed["paused_by"] is removed["reason"] is None


def test_a_second_pause_or_resume_changes_nothing(active, capsys):  # noqa: F811
    root, _release = active
    assert _say(capsys, root, "fleet", "resume") == ["example: not paused. Nothing changed."]
    assert not _record(root).parent.exists()

    first = _say(capsys, root, "fleet", "pause", "--reason", "hold everything")
    record = json.loads(_record(root).read_text())
    since = f"since {record['since']}, by operator, because hold everything"
    assert first == [f"example: paused {since}", *HOLDS]
    assert stat.S_IMODE(_record(root).parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(_record(root).stat().st_mode) == 0o600
    assert _say(capsys, root, "fleet", "pause", "--reason", "again") == [
        f"example: already paused {since}. Nothing changed."]
    assert json.loads(_record(root).read_text()) == record
    assert _say(capsys, root, "fleet", "resume") == [f"example: resumed. It was paused {since}"]
    assert not _record(root).exists()
    assert _say(capsys, root, "fleet", "resume") == ["example: not paused. Nothing changed."]

    # One event each, with who and why.
    paused, resumed = _events(root)
    assert paused["type"] == "fleet_paused" and paused["source"] == "fleet-pause"
    assert paused["data"] == {"by": "operator", "reason": "hold everything",
                              "request_id": record["request_id"]}
    assert resumed["type"] == "fleet_resumed"
    assert {k: v for k, v in resumed["data"].items() if k != "request_id"} == {
        "by": "operator", "reason": "hold everything",
        "paused_since": record["since"], "paused_by": "operator"}


def test_a_worker_is_refused_and_the_manager_is_recorded_by_name(active, monkeypatch, capsys):  # noqa: F811
    root, release = active
    _generated(monkeypatch, root, release)
    _as_bot(monkeypatch, root, "worker")
    refused = _call(capsys, root, "fleet", "pause", "--reason", "hold", expected=4)
    assert refused["error"]["message"] == DENIED
    assert not _record(root).parent.exists() and _events(root) == []

    _as_bot(monkeypatch, root, "manager")
    paused = _call(capsys, root, "fleet", "pause", "--reason", "hold")["data"]
    assert paused["pause"]["by"] == "bot:example/manager" and paused["recording"] == "committed"

    _as_bot(monkeypatch, root, "worker")
    refused = _call(capsys, root, "fleet", "resume", expected=4)
    assert refused["error"]["message"] == DENIED
    assert _record(root).exists() and len(_events(root)) == 1

    _as_bot(monkeypatch, root, "manager")
    assert _call(capsys, root, "fleet", "resume")["data"]["changed"] is True


def test_a_manager_may_end_its_own_pause(active, monkeypatch, capsys):  # noqa: F811
    root, release = active
    manager = _manager(monkeypatch, capsys, root, release)
    manager("pause", "--reason", "mine")
    assert manager("resume")["data"]["pause"]["by"] == "bot:example/manager"
    assert not _record(root).exists() and len(_events(root)) == 2


def test_a_manager_cannot_end_a_persons_pause(active, monkeypatch, capsys):  # noqa: F811
    root, release = active
    manager = _manager(monkeypatch, capsys, root, release)
    _call(capsys, root, "fleet", "pause", "--reason", "hold")
    record = _record(root).read_text()
    assert manager("resume", expected=4)["error"]["message"] == KEPT
    assert manager("pause", "--reason", "mine")["data"]["changed"] is False
    assert _record(root).read_text() == record and len(_events(root)) == 1


def test_a_persons_pause_takes_over_a_managers(active, monkeypatch, capsys):  # noqa: F811
    """Otherwise the person's own "hold" would last only as long as the manager wants."""
    root, release = active
    manager = _manager(monkeypatch, capsys, root, release)
    manager("pause", "--reason", "mine")
    taken = _call(capsys, root, "fleet", "pause", "--reason", "hold")["data"]
    assert (taken["changed"], taken["pause"]["by"], taken["pause"]["reason"]) == (True, "operator", "hold")
    assert manager("resume", expected=4)["error"]["message"] == KEPT
    assert [event["data"]["by"] for event in _events(root)] == ["bot:example/manager", "operator"]
    assert _call(capsys, root, "fleet", "resume")["data"]["changed"] is True


def test_a_manager_may_remove_a_record_that_cannot_be_read(active, monkeypatch, capsys):  # noqa: F811
    """It names nobody."""
    root, release = active
    _spoil(root, "damaged")
    removed = _manager(monkeypatch, capsys, root, release)("resume")["data"]
    assert removed["pause"] == {"state": "unreadable"} and not _record(root).exists()


def test_a_timer_is_refused(active, monkeypatch, capsys):  # noqa: F811
    root, release = active
    _generated(monkeypatch, root, release)
    monkeypatch.setenv("CLAUDLOBBY_TIMER_CONTEXT", "1")
    refused = _call(capsys, root, "fleet", "pause", "--reason", "hold", expected=4)
    assert refused["error"]["message"] == DENIED
    assert not _record(root).parent.exists() and _events(root) == []


def test_a_manager_of_another_fleet_is_refused(active, monkeypatch):  # noqa: F811
    root, _release = active
    selected, _ = operation.resolve_operation_scope(root=root, fleet="example")
    foreign = SimpleNamespace(fleet=SimpleNamespace(name="other"), bot_id=selected.fleet.manager)
    monkeypatch.setattr(operation, "resolve_operation_scope", lambda **_: (selected, foreign))
    with pytest.raises(pause_record.FleetPauseError, match="may pause or resume"):
        operation.pause_fleet(root=root, fleet="example", reason="hold")
    assert not _record(root).parent.exists()


def _down():
    raise sqlite3.OperationalError("unable to open database file")


def _broken(*_args, **_kwargs):
    raise RuntimeError("no recorder")


WAITS = "The shared record is not available now; the event waits and is recorded later."


@pytest.mark.parametrize(("emit", "queued", "paused", "resumed"), [
    (partial(emit_batch, conn_factory=_down), True, WAITS, WAITS),
    (_broken, False, "The shared record did not take the event.",
     "The shared record did not take the event, so the next check-in may wait for a change "
     "or for the beat's quiet ceiling."),
], ids=["plane-down", "emit-fails"])
def test_without_the_shared_record_pause_and_resume_still_work(active, monkeypatch, capsys,  # noqa: F811
                                                               emit, queued, paused, resumed):
    root, _release = active
    for name in ("pause_fleet", "resume_fleet"):
        monkeypatch.setattr(operation, name, partial(getattr(operation, name), emit=emit))
    assert _say(capsys, root, "fleet", "pause", "--reason", "hold")[-1] == paused
    assert pause_record.read_pause(root, "example")["state"] == "paused"
    assert _say(capsys, root, "fleet", "resume")[-1] == resumed
    assert not _record(root).exists()
    waiting = "".join(path.read_text() for path in spool_path(root).rglob("*") if path.is_file())
    assert ("fleet_paused" in waiting, "fleet_resumed" in waiting) == (queued, queued)


def test_fleet_status_says_the_pause_above_the_table(active, monkeypatch, capsys):  # noqa: F811
    root, _release = active
    monkeypatch.setattr(status, "collect_fleet_status",
                        lambda fleet, paths, only=None: [status.BotStatus(name="worker")])
    monkeypatch.setattr(switches, "resolve", lambda paths, fleet: [])
    assert _call(capsys, root, "fleet", "status")["data"]["pause"] is None

    since = pause_record.write_pause(root, "example", by="operator", reason="hold everything",
                                     request_id="r")["since"]
    assert _call(capsys, root, "fleet", "status")["data"]["pause"] == {
        "state": "paused", "since": since, "by": "operator", "reason": "hold everything"}
    assert _say(capsys, root, "fleet", "status")[0] == (
        f"Paused since {since}, by operator, because hold everything")
    assert "pause" not in _call(capsys, root, "bot", "status", "worker")["data"]


def test_the_brief_says_the_pause_and_the_boot_view_clips_the_reason(active, monkeypatch, capsys):  # noqa: F811
    root, _release = active
    # The fixture seals a minimal native artifact: use the real matcher and no .env tiers.
    monkeypatch.setattr(brief, "load_dispatch_doors",
                        lambda paths: load_lib_module(source_package().native, "dispatch-overdue.py"))
    monkeypatch.setattr(env_tiers, "resolve", lambda paths, bot_name=None, fleet_name=None: {})
    assert _call(capsys, root, "brief")["data"]["brief"]["pause"] is None

    reason = "x" * 2000
    since = pause_record.write_pause(root, "example", by="bot:example/manager", reason=reason,
                                     request_id="r")["since"]
    start = f"Paused since {since}, by bot:example/manager, because "
    assert _call(capsys, root, "brief")["data"]["brief"]["pause"]["reason"] == reason
    text = _say(capsys, root, "brief")
    header = next(i for i, line in enumerate(text) if line.startswith("BRIEF — "))
    assert text[header + 1] == f"  {start}{reason}; start no new work"
    boot = _say(capsys, root, "brief", "--boot")
    assert boot[1] == f"{start}{'x' * 80}…; start no new work"
    assert len("\n".join(boot)) <= BOOT_CHAR_BUDGET
    assert pause_record.brief_pause_line({"state": "unreadable"}) == f"{UNREADABLE} Start no new work."


@pytest.mark.parametrize("reason", ["", "  ", "two\nlines", "x" * 2001])
def test_a_reason_is_one_printable_line(tmp_path, reason):
    with pytest.raises(pause_record.FleetPauseInputError, match="one printable line"):
        operation.pause_fleet(root=tmp_path, fleet="example", reason=reason)
    assert not (tmp_path / "state").exists()


def test_the_help_says_what_a_pause_leaves_alone_and_the_reason_is_required(capsys):
    with pytest.raises(SystemExit) as shown:
        main(["fleet", "pause", "--help"])
    assert shown.value.code == 0
    said = " ".join(capsys.readouterr().out.split())
    for words in ("until `fleet resume`", "restart or an update", "No bot is stopped",
                  "running work goes on", "alerts", "the overdue digest and messages still come",
                  "waits in `brief` until then",
                  "Other timers keep running: the health check, scheduled briefings, and the audit sweep",
                  "--reason TEXT"):
        assert words in said, words
    with pytest.raises(SystemExit) as refused:
        main(["fleet", "pause"])
    assert refused.value.code == 2
