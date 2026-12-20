"""Operator-context guard uses the selected native ancestry verdict."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby.command_result import CommandFailure
from claudlobby.commands.operator_context import require_operator_context
from tests.settle_clock import settle_clock


def test_current_bot_ancestry_refuses_even_without_bot_environment(monkeypatch, tmp_path):
    from claudlobby import activation_state, config_plan, config_units, context, supervision_inventory

    installed = tmp_path / "worker.service"
    installed.write_text("[Service]\n")
    monkeypatch.setattr(activation_state, "read_selection", lambda _root: {"plan_id": "plan"})
    monkeypatch.setattr(config_plan, "read_plan", lambda *_: object())
    package = SimpleNamespace(installation=object(), source_revision="a" * 40)
    monkeypatch.setattr(context, "resolve_paths", lambda **_: SimpleNamespace(package=package))
    from claudlobby import active_config
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(tmp_path / "installation"))
    monkeypatch.setattr(activation_state, "read_selection", lambda *_: pytest.fail(
        "historical sealed selection must not gate Git operator commands"))
    monkeypatch.setattr(active_config, "read_current_config", lambda *_a, **_k: {})
    monkeypatch.setattr(config_units, "current_git_declarations", lambda *_: (object(),))
    monkeypatch.setattr(supervision_inventory, "_catalog", lambda _text: ("Linux", "", [], set(), {}))
    inventory = SimpleNamespace(units=(SimpleNamespace(installed=(SimpleNamespace(path=installed),),
                                                       target="worker.service"),),
                                require_complete=lambda: None)
    inventory.require_complete = lambda: inventory
    monkeypatch.setattr(supervision_inventory, "collect_enrollment", lambda *_args, **_kwargs: inventory)

    class Native:
        def __init__(self, _package):
            self.package = _package

        def read(self, function):
            assert function == "svc_inventory_catalog"
            return "catalog"

        def call(self, function, pid, file, target, timeout=30):
            # One question about every unit; this unit's line says it hosts the caller.
            assert (function, Path(file), target) == (
                "svc_activation_assert_external_each", installed, "worker.service")
            assert int(pid) > 0
            return SimpleNamespace(returncode=0, stdout="1\n")

    monkeypatch.setattr(supervision_inventory, "Adapter", Native)
    for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(CommandFailure, match="operator shell"):
        require_operator_context(tmp_path)


FAKE_SYSTEMCTL = """#!/bin/bash
# Stands in for the user manager: it answers only on the account's own bus.
uid=$(/usr/bin/id -u)
if [ "$XDG_RUNTIME_DIR" != "/run/user/$uid" ] || [ "$DBUS_SESSION_BUS_ADDRESS" != "unix:path=/run/user/$uid/bus" ]; then
    echo "Failed to connect to bus: No medium found" >&2
    exit 1
fi
[ "$1 $2" = "--user show" ] || exit 1
target="${@: -1}"
printf 'Id=%s\\nLoadState=loaded\\nActiveState=inactive\\nSubState=dead\\nUnitFileState=enabled\\nFragmentPath=%s\\nControlGroup=\\nMainPID=0\\nControlPID=0\\n' "$target" "$INSTALLED_UNIT"
"""


@pytest.mark.parametrize("built", ["update", "prepare"])
def test_the_update_actions_environment_reaches_the_user_manager_for_the_operator_check(monkeypatch, tmp_path, built):
    """Why the preparation script's update actions set XDG_RUNTIME_DIR and
    DBUS_SESSION_BUS_ADDRESS: the operator check asks systemctl --user about each
    installed unit, through the real native adapter, before host update moves
    anything. Without the user bus it cannot verify, and refuses."""
    import os
    from claudlobby import activation_state, active_config, config_plan, config_units, context, supervision_inventory
    from tests.test_host_install import payload

    installed = tmp_path / "worker.service"
    installed.write_text("[Service]\n")
    tools = tmp_path / "tools"; tools.mkdir()
    (tools / "systemctl").write_text(FAKE_SYSTEMCTL); (tools / "systemctl").chmod(0o755)
    (tools / "uname").write_text("#!/bin/sh\necho Linux\n"); (tools / "uname").chmod(0o755)
    native = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts"
    package = SimpleNamespace(installation=object(), source_revision="a" * 40, native=native)
    monkeypatch.setattr(context, "resolve_paths", lambda **_: SimpleNamespace(package=package))
    monkeypatch.setattr(activation_state, "read_selection", lambda *_: pytest.fail("no sealed selection"))
    monkeypatch.setattr(config_plan, "read_plan", lambda *_: object())
    monkeypatch.setattr(active_config, "read_current_config", lambda *_a, **_k: {})
    monkeypatch.setattr(config_units, "current_git_declarations", lambda *_: (object(),))
    monkeypatch.setattr(supervision_inventory, "_catalog", lambda _text: ("Linux", "", [], set(), {}))
    inventory = SimpleNamespace(units=(SimpleNamespace(installed=(SimpleNamespace(path=installed),),
                                                       target="worker.service"),))
    inventory.require_complete = lambda: inventory
    monkeypatch.setattr(supervision_inventory, "collect_enrollment", lambda *_args, **_kwargs: inventory)
    adapter = supervision_inventory.Adapter
    monkeypatch.setattr(supervision_inventory.Adapter, "read", lambda self, function: (
        "catalog" if function == "svc_inventory_catalog" else pytest.fail(function)))
    assert supervision_inventory.Adapter is adapter  # the real call to supervisor.sh

    script = payload()
    monkeypatch.setattr(script.platform, "system", lambda: "Linux")
    home = tmp_path / "account"
    environment = (script.update_environment if built == "update" else script.fixed_environment)(home)
    for name in list(os.environ):  # the action's map is the whole environment
        monkeypatch.delenv(name)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    # The stand-in manager comes first, where /usr/bin/systemctl is on a real computer.
    monkeypatch.setenv("PATH", f"{tools}:{environment['PATH']}")
    monkeypatch.setenv("INSTALLED_UNIT", str(installed))
    assert ("PLANE_EMIT_DISABLED" in os.environ) == (built == "prepare")
    if built == "update":
        require_operator_context(tmp_path)
    else:
        with pytest.raises(CommandFailure, match="operator ancestry could not be verified"):
            require_operator_context(tmp_path)


def _gate_stand_ins(monkeypatch, tmp_path, answers):
    """The first test's stand-ins, with an inventory whose ``require_complete`` answers in turn."""
    from claudlobby import active_config, config_units, context, supervision_inventory

    installed = tmp_path / "worker.service"
    installed.write_text("[Service]\n")
    package = SimpleNamespace(installation=object(), source_revision="a" * 40)
    monkeypatch.setattr(context, "resolve_paths", lambda **_: SimpleNamespace(package=package))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(tmp_path / "installation"))
    monkeypatch.setattr(active_config, "read_current_config", lambda *_a, **_k: {})
    monkeypatch.setattr(config_units, "current_git_declarations", lambda *_: (object(),))
    monkeypatch.setattr(supervision_inventory, "_catalog", lambda _text: ("Linux", "", [], set(), {}))
    reads = []

    def complete():
        reads.append(len(reads))
        answer = answers[min(len(reads) - 1, len(answers) - 1)]
        if isinstance(answer, Exception):
            raise answer
        return inventory

    inventory = SimpleNamespace(units=(SimpleNamespace(installed=(SimpleNamespace(path=installed),),
                                                       target="worker.service"),), require_complete=complete)
    monkeypatch.setattr(supervision_inventory, "collect_enrollment", lambda *_args, **_kwargs: inventory)

    class Native:
        def __init__(self, _package):
            pass

        def read(self, function):
            return "catalog"

        def call(self, function, pid, file, target, timeout=30):
            return SimpleNamespace(returncode=0, stdout="0\n")

    monkeypatch.setattr(supervision_inventory, "Adapter", Native)
    for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE"):
        monkeypatch.delenv(name, raising=False)
    return reads


_clock = settle_clock


@pytest.mark.parametrize("other", [None, "foreign definition", "fake.plist: loaded ownership remained unobservable"])
def test_recorder_retry_uses_all_issues_before_display_truncation(monkeypatch, tmp_path, other):
    from claudlobby.commands.operator_context import require_operator_context
    from claudlobby.supervision_inventory import EnrollmentInventory, InventoryError, _UnobservableJob
    from claudlobby.canary import _Refusal

    issues = tuple(_UnobservableJob(f"transient.{n}.plist: loaded ownership remained unobservable")
                   for n in range(15))
    if other:
        issues += (other,)
    with pytest.raises(InventoryError) as failure:
        EnrollmentInventory(tmp_path, "Darwin", "catalog", (), (), (), issues).require_complete()
    _gate_stand_ins(monkeypatch, tmp_path, [failure.value])
    _clock(monkeypatch)  # the unobservable jobs are read again: no real waits
    with pytest.raises(CommandFailure) as refused:
        require_operator_context(tmp_path)
    result = refused.value
    assert len(result.data["cause"]) == 500 and result.data["cause"].endswith("...")
    refusal = _Refusal("host supervision", {
        "ok": False, "command": "host.supervision.stop", "data": result.data,
        "error": {"code": result.error.code, "message": result.error.message}})
    assert refusal.transient_recorder_inventory() is (other is None)


def _unobservable_refusal(tmp_path, other=None):
    """What a read's ``require_complete`` raises when its issues are loaded jobs that could not be
    observed (``UnobservableLoadedJobs``), or, with ``other``, when one more issue is beside them."""
    from claudlobby.supervision_inventory import EnrollmentInventory, InventoryError, _UnobservableJob

    issues = tuple(_UnobservableJob(f"transient.{n}.plist: loaded ownership remained unobservable")
                   for n in range(3))
    if other:
        issues += (other,)
    with pytest.raises(InventoryError) as failure:
        EnrollmentInventory(tmp_path, "Darwin", "catalog", (), (), (), issues).require_complete()
    return failure.value


def test_the_gate_reads_again_when_loaded_jobs_are_unobservable_and_a_later_read_is_clean(monkeypatch, tmp_path):
    from claudlobby.supervision_inventory import UnobservableLoadedJobs
    refusal = _unobservable_refusal(tmp_path)
    assert isinstance(refusal, UnobservableLoadedJobs)
    reads = _gate_stand_ins(monkeypatch, tmp_path, [refusal, refusal, None])
    waits = _clock(monkeypatch)
    require_operator_context(tmp_path)
    assert len(reads) == 3 and waits == [1.0, 2.0]


def test_the_gate_gives_up_after_bounded_rereads_of_unobservable_jobs(monkeypatch, tmp_path):
    """The refusal keeps its message and data, so the canary's own check still reads it; its hint names every
    job and the number of reads."""
    from claudlobby.canary import _Refusal
    from claudlobby.commands.operator_context import UNOBSERVABLE_REREAD_S, UNOBSERVABLE_REREADS
    refusal = _unobservable_refusal(tmp_path)
    reads = _gate_stand_ins(monkeypatch, tmp_path, [refusal])
    waits = _clock(monkeypatch)
    with pytest.raises(CommandFailure) as refused:
        require_operator_context(tmp_path)
    failure = refused.value
    assert failure.error.code == "unavailable" and failure.error.retryable is False
    assert failure.error.message == f"operator ancestry could not be verified: {failure.data['cause']}"
    assert failure.data.keys() == {"cause", "loaded_ownership_unobservable"}
    assert failure.data["loaded_ownership_unobservable"] is True
    assert failure.__cause__ is refusal
    assert "4 reads" in failure.error.hint
    for n in range(3):
        assert f"transient.{n}.plist: loaded ownership remained unobservable" in failure.error.hint
    assert UNOBSERVABLE_REREADS == 3 and UNOBSERVABLE_REREAD_S == 5.0
    assert len(reads) == 4 and len(waits) == 3 and sum(waits) <= UNOBSERVABLE_REREAD_S
    assert waits == [1.0, 2.0, 2.0]
    canary = _Refusal("host supervision", {
        "ok": False, "command": "host.supervision.stop", "data": failure.data,
        "error": {"code": failure.error.code, "message": failure.error.message}})
    assert canary.transient_recorder_inventory() is True


def test_the_gate_never_reads_again_when_another_issue_is_beside_the_unobservable_jobs(monkeypatch, tmp_path):
    refusal = _unobservable_refusal(tmp_path, other="worker.service: loaded data/fleet/release identity differs")
    reads = _gate_stand_ins(monkeypatch, tmp_path, [refusal])
    waits = _clock(monkeypatch)
    with pytest.raises(CommandFailure) as refused:
        require_operator_context(tmp_path)
    assert refused.value.error.hint is None
    assert len(reads) == 1 and waits == []


def _slow_reads(monkeypatch, seconds):
    """The settled read's clock, moved by its waits and by ``seconds`` for each whole read of the gate (after
    ``_gate_stand_ins``); returns the time (a one-item list), the waits and the time each read starts."""
    from claudlobby import supervision_inventory
    now, starts = [0.0], []
    waits = settle_clock(monkeypatch, now)
    collect = supervision_inventory.collect_enrollment

    def slow(*args, **kwargs):
        starts.append(now[0])
        now[0] += seconds
        return collect(*args, **kwargs)
    monkeypatch.setattr(supervision_inventory, "collect_enrollment", slow)
    return now, waits, starts


def test_the_unobservable_rereads_stop_at_their_window_when_reads_take_time(monkeypatch, tmp_path):
    """Each read takes 2 s: the window runs from the first refusal, each wait is cut to the time left, and
    a refusal once the window is spent stands."""
    from claudlobby.commands.operator_context import UNOBSERVABLE_REREAD_S
    refusal = _unobservable_refusal(tmp_path)
    reads = _gate_stand_ins(monkeypatch, tmp_path, [refusal])
    now, waits, starts = _slow_reads(monkeypatch, 2.0)
    with pytest.raises(CommandFailure) as refused:
        require_operator_context(tmp_path)
    assert "3 reads" in refused.value.error.hint
    assert len(reads) == 3 and waits == [1.0, 2.0] and sum(waits) <= UNOBSERVABLE_REREAD_S
    assert starts == [0.0, 3.0, 7.0] and now[0] == 9.0


def test_a_caller_s_settle_budget_bounds_the_unobservable_rereads(monkeypatch, tmp_path):
    """Each read takes 2 s and the caller passes 5 s, as the owner action gate does: no re-read starts once those
    are spent, though the window from the first refusal has time left, so the refusal comes at 5 s, within the
    budget plus one read."""
    refusal = _unobservable_refusal(tmp_path)
    reads = _gate_stand_ins(monkeypatch, tmp_path, [refusal])
    now, waits, starts = _slow_reads(monkeypatch, 2.0)
    with pytest.raises(CommandFailure) as refused:
        require_operator_context(tmp_path, settle_s=5)
    assert "2 reads" in refused.value.error.hint
    assert len(reads) == 2 and waits == [1.0] and starts == [0.0, 3.0] and now[0] == 5.0


def test_a_moving_catalog_and_unobservable_jobs_share_one_settle_budget(monkeypatch, tmp_path):
    """The catalog moves for the whole budget, then the read at its end finds only unobservable jobs: that
    refusal stands at once, at the budget plus that one read, and no re-read starts after the budget."""
    from claudlobby.supervision_inventory import CatalogChanged
    changed = CatalogChanged("incomplete enrollment inventory: installed/loaded catalog changed during inventory")
    refusal = _unobservable_refusal(tmp_path)
    reads = _gate_stand_ins(monkeypatch, tmp_path, [changed, changed, changed, refusal])
    now, waits, starts = _slow_reads(monkeypatch, 0.5)
    with pytest.raises(CommandFailure) as refused:
        require_operator_context(tmp_path, settle_s=5)
    assert refused.value.__cause__ is refusal and "could not be observed" in refused.value.error.hint
    assert len(reads) == 4 and waits == [1.0, 2.0, 0.5] and starts == [0.0, 1.5, 4.0, 5.0] and now[0] == 5.5


def test_the_settled_reads_of_a_re_read_stop_at_the_caller_s_deadline(monkeypatch, tmp_path):
    """The first read finds only loaded jobs it could not observe, then the catalog moves under every re-read:
    the re-read's settled reads get what is left of the caller's 5 s, not a whole ``settle_s`` from the
    re-read's start, so the last starts at 5 s and the moved catalog's refusal stands at once after it."""
    from claudlobby.supervision_inventory import CatalogChanged
    changed = CatalogChanged("incomplete enrollment inventory: installed/loaded catalog changed during inventory")
    refusal = _unobservable_refusal(tmp_path)
    reads = _gate_stand_ins(monkeypatch, tmp_path, [refusal, changed])
    now, waits, starts = _slow_reads(monkeypatch, 0.5)
    with pytest.raises(CommandFailure) as refused:
        require_operator_context(tmp_path, settle_s=5)
    assert refused.value.__cause__ is changed
    assert len(reads) == 4 and waits == [1.0, 1.0, 1.5] and starts == [0.0, 1.5, 3.0, 5.0] and now[0] == 5.5


def test_a_moving_catalog_still_takes_the_settled_reads_path_through_the_gate(monkeypatch):
    from claudlobby.commands import operator_context
    from claudlobby.supervision_inventory import SETTLE_S
    from tests.settle_clock import moving_catalog_gate
    reads, waits = moving_catalog_gate(monkeypatch, moves=2)
    operator_context.require_operator_context()
    assert len(reads) == 3 and waits == [1.0, 2.0]
    reads, waits = moving_catalog_gate(monkeypatch, moves=None)
    with pytest.raises(CommandFailure):
        operator_context.require_operator_context()
    assert sum(waits) == SETTLE_S and len(reads) == len(waits) + 1


def test_the_gate_reads_again_while_only_the_catalog_changes(monkeypatch, tmp_path):
    """Units still loading after a Launch or a services restart change the catalog under the read; a later
    read passes. Every caller of the gate reads it so: the update's authorize, a team start, Link Claude, the
    computer run's admission and the setup finish."""
    from claudlobby.commands.operator_context import require_operator_context
    from claudlobby.supervision_inventory import CatalogChanged
    changed = CatalogChanged("incomplete enrollment inventory: installed/loaded catalog changed during inventory")
    reads = _gate_stand_ins(monkeypatch, tmp_path, [changed, changed, None])
    waits = _clock(monkeypatch)
    require_operator_context(tmp_path)
    assert len(reads) == 3 and waits == [1.0, 2.0]


def test_the_gate_gives_up_with_the_same_refusal_when_the_catalog_never_holds_still(monkeypatch, tmp_path):
    """The last refusal stands, naming the units its last read saw appear or go."""
    from claudlobby.commands.operator_context import require_operator_context
    from claudlobby.supervision_inventory import SETTLE_S, CatalogChanged
    moved = "installed/loaded catalog changed during inventory: appeared loaded worker-run.service"
    reads = _gate_stand_ins(monkeypatch, tmp_path, [CatalogChanged(moved)])
    waits = _clock(monkeypatch)
    with pytest.raises(CommandFailure) as refused:
        require_operator_context(tmp_path)
    assert refused.value.error.message == "operator ancestry could not be verified: " + moved
    assert refused.value.data == {"cause": moved}
    assert SETTLE_S == 120 and sum(waits) == SETTLE_S
    assert waits[:5] == [1.0, 2.0, 4.0, 8.0, 15.0] and max(waits) == 15.0
    assert len(reads) == len(waits) + 1


@pytest.mark.parametrize("refusal", ["other_issue", "bot_ancestry"])
def test_the_gate_never_reads_again_after_any_other_refusal(monkeypatch, tmp_path, refusal):
    """A real refusal stays a refusal: a read whose catalog held still is not read again."""
    from claudlobby.commands.operator_context import require_operator_context
    from claudlobby import supervision_inventory
    answers = [supervision_inventory.InventoryError(
        "incomplete enrollment inventory: worker.service: loaded data/fleet/release identity differs")
               ] if refusal == "other_issue" else [None]
    reads = _gate_stand_ins(monkeypatch, tmp_path, answers)
    if refusal == "bot_ancestry":
        class Inside(supervision_inventory.Adapter):
            def call(self, *_args, **_kwargs):
                return SimpleNamespace(returncode=1)
        monkeypatch.setattr(supervision_inventory, "Adapter", Inside)
    waits = _clock(monkeypatch)
    with pytest.raises(CommandFailure):
        require_operator_context(tmp_path)
    assert len(reads) == 1 and waits == []


def test_a_catalog_change_beside_a_unit_issue_is_read_again_until_a_clean_read(monkeypatch, tmp_path):
    """A unit seen half loaded in the read whose catalog moved is the same movement: read again;
    the next read, complete, passes."""
    from claudlobby.commands.operator_context import require_operator_context
    from claudlobby.supervision_inventory import CatalogChanged
    mixed = CatalogChanged("incomplete enrollment inventory: worker.timer: timer activates a different service; "
                           "installed/loaded catalog changed during inventory")
    reads = _gate_stand_ins(monkeypatch, tmp_path, [mixed, None])
    waits = _clock(monkeypatch)
    require_operator_context(tmp_path)
    assert len(reads) == 2 and waits == [1.0]


def test_any_catalog_change_in_the_read_reads_as_catalog_changed(tmp_path):
    from claudlobby.supervision_inventory import (CatalogChanged, EnrollmentInventory, InventoryError,
                                                  _ChangedIssue)
    changed = _ChangedIssue("installed/loaded catalog changed during inventory")
    alone = EnrollmentInventory(tmp_path, "Linux", "catalog", (), (), (), (changed,))
    with pytest.raises(CatalogChanged, match="^incomplete enrollment inventory: installed/loaded catalog changed"):
        alone.require_complete()
    beside = EnrollmentInventory(tmp_path, "Linux", "catalog", (), (), (),
                                 ("worker.service: timer activates a different service", changed))
    with pytest.raises(CatalogChanged, match="^incomplete enrollment inventory: worker.service: timer"):
        beside.require_complete()
    still = EnrollmentInventory(tmp_path, "Linux", "catalog", (), (), (),
                                ("worker.service: timer activates a different service",))
    with pytest.raises(InventoryError) as raised:
        still.require_complete()
    assert not isinstance(raised.value, CatalogChanged)
    assert alone.payload()["issues"] == ["installed/loaded catalog changed during inventory"]


def test_a_caller_s_settle_budget_bounds_the_gate(monkeypatch, tmp_path):
    """A caller whose page gives up sooner passes a shorter budget: the gate gives up within it, and its last
    refusal still names the units that moved."""
    from claudlobby.commands.operator_context import require_operator_context
    from claudlobby.supervision_inventory import CatalogChanged
    moved = "installed/loaded catalog changed during inventory: went loaded worker-run.service"
    reads = _gate_stand_ins(monkeypatch, tmp_path, [CatalogChanged(moved)])
    waits = _clock(monkeypatch)
    with pytest.raises(CommandFailure) as refused:
        require_operator_context(tmp_path, settle_s=5)
    assert refused.value.data == {"cause": moved}
    assert waits == [1.0, 2.0, 2.0] and len(reads) == 4


def test_a_settled_read_finds_a_moved_catalog_at_any_depth_but_only_in_a_refusal(monkeypatch):
    """A refusal raised from a refusal raised from ``CatalogChanged`` is still the catalog moving; an error that
    is not a refusal is never read again, whatever it was raised from."""
    from claudlobby.supervision_inventory import CatalogChanged, InventoryError, read_settled
    waits = _clock(monkeypatch)

    def deep():
        try:
            try:
                raise CatalogChanged("installed/loaded catalog changed during inventory")
            except CatalogChanged as moved:
                raise InventoryError("incomplete enrollment inventory") from moved
        except InventoryError as refused:
            raise CommandFailure("unavailable", "operator ancestry could not be verified") from refused
    answers = [deep, lambda: "admitted"]
    assert read_settled(lambda: answers.pop(0)()) == "admitted" and waits == [1.0]

    def broken():
        raise RuntimeError("not a refusal") from CatalogChanged("installed/loaded catalog changed")
    with pytest.raises(RuntimeError):
        read_settled(broken)
    assert waits == [1.0]


def test_a_settled_read_reads_again_while_the_inventory_itself_refuses_with_a_moved_catalog(monkeypatch):
    """The updater's own inventory (its prepare stage) raises ``CatalogChanged`` bare, not inside the
    gate's refusal: it is read again the same way, and any other inventory refusal stands at once."""
    from claudlobby.supervision_inventory import CatalogChanged, InventoryError, read_settled
    answers = [CatalogChanged("incomplete enrollment inventory: installed/loaded catalog changed during inventory"),
               "inventory"]
    waits = _clock(monkeypatch)

    def read():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    assert read_settled(read) == "inventory" and waits == [1.0]
    answers[:] = [InventoryError("incomplete enrollment inventory: worker.service: foreign definition")]
    with pytest.raises(InventoryError, match="foreign definition"):
        read_settled(read)
    assert waits == [1.0]
