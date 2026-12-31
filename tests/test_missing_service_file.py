"""`claudlobby config apply` puts a missing published service file back, and names each generated file that a yes
puts back, replaces or removes. A service file changed by hand still refuses, and every other update stays strict."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import git_update as updater, supervision_inventory, update_entry
from claudlobby.active_config import read_current_config
from claudlobby.command_result import CommandFailure
from claudlobby.commands import operator_context
from claudlobby.commands.operator_context import require_operator_context
from claudlobby.config_units import UnitDriftError
from claudlobby.git_update import UpdateError
from claudlobby.supervision_inventory import AbsentSource, InventoryError, collect_enrollment
from tests.fixtures.current_runtime import current_runtime, tmp_path  # noqa: F401
from tests.test_config_apply_open_settings import team  # noqa: F401
from tests.test_supervision_inventory import Observations
from tests.test_update_refusal_causes import _linux_units, _operator_reads

GO = "un claudlobby config apply: it puts a missing file back as it was published"


@pytest.mark.parametrize(("states", "said"), [
    (["missing"], "R" + GO),
    (["missing", "changed: other bytes"], "Move your version of a changed file away, then r" + GO),
    (["missing with the bot's folder"], "Bring a missing bot folder back from a backup"),
    (["missing with the bot's folder", "changed: other mode"],
     "Bring a missing bot folder back from a backup, then move your version of a changed file away, then r" + GO)])
def test_a_refusal_says_what_puts_the_files_right(states, said):
    assert UnitDriftError([{"path": f"/{n}.service", "state": state} for n, state in enumerate(states)]).way_out == said


def test_the_operator_check_of_config_apply_reads_on_past_a_missing_file_alone(current_runtime, monkeypatch):  # noqa: F811
    root, _installation, _rendered, host = current_runtime
    _operator_reads(monkeypatch, host.snapshot)
    monkeypatch.setattr(supervision_inventory, "Adapter", lambda _package: SimpleNamespace(
        read=lambda _name: "catalog", call=lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout="0\n")))
    monkeypatch.setattr(supervision_inventory, "_catalog", lambda _text: ("Linux", "", [], set(), {}))
    reads = []

    def collect(_root, declarations, *, adapter, absent):
        reads.append(([item.source for item in declarations], absent))
        unit = SimpleNamespace(target="worker.service", installed=(SimpleNamespace(path="/units/worker.service"),))
        return SimpleNamespace(require_complete=lambda: SimpleNamespace(units=(unit,)))
    monkeypatch.setattr(supervision_inventory, "collect_enrollment", collect)
    missing, other = _linux_units(host)
    content, mode = missing.read_bytes(), missing.stat().st_mode & 0o777
    missing.unlink()
    with pytest.raises(CommandFailure) as refused:  # the check of every other command
        require_operator_context(root)
    assert refused.value.error.hint == "R" + GO and not reads
    require_operator_context(root, puts_back=True)
    assert reads == [([missing, other], {str(missing): AbsentSource(hashlib.sha256(content).hexdigest(), mode)})]

    other.write_bytes(other.read_bytes() + b"# by hand\n")
    with pytest.raises(CommandFailure, match=r"^a service file is not as it was published: .*\(changed: other bytes\)$") as refused:
        require_operator_context(root, puts_back=True)
    assert refused.value.error.hint == "Move your version of a changed file away, then r" + GO
    other.parent.rename(other.parent.with_name("gone"))  # with all that the bot kept there
    with pytest.raises(CommandFailure, match="missing with the bot's folder"):
        require_operator_context(root, puts_back=True)
    assert len(reads) == 1


def test_only_a_review_of_settings_reads_on_past_a_missing_file(monkeypatch):
    asked = []

    def check(_root, *, puts_back):
        asked.append(puts_back)
        raise CommandFailure("conflict", "far enough")
    monkeypatch.setattr(operator_context, "require_operator_context", check)
    waiting = {"phase": "prepare", "update_intent": "settings"}  # its answer, or going on with it
    for settings, record in ((True, None), (False, waiting), (False, None), (False, {**waiting, "update_intent": "software"})):
        with pytest.raises(UpdateError, match="far enough"):
            update_entry._authorize(SimpleNamespace(root=None), None, None, record, None, SimpleNamespace(
                convert_sealed=False, mission_owner=False, settings=settings))
    assert asked == [True, True, False, False]


@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
def test_the_service_managers_own_copy_answers_for_a_missing_file(tmp_path, manager):  # noqa: F811
    obs = Observations(tmp_path)
    obs.manager = manager
    name = "worker.service" if manager == "Linux" else "com.fixture.worker.plist"
    installed = obs.add(name, scope="bot")
    source, content = obs.declarations[0].source, installed.read_bytes()
    gone = AbsentSource(hashlib.sha256(content).hexdigest(), 0o644)
    source.unlink()

    def collect(file=gone):
        return collect_enrollment(obs.root, tuple(obs.declarations), package=obs.package, runner=obs.runner,
                                  absent={str(source): file} if file else None).require_complete()

    with pytest.raises(InventoryError, match=name):
        collect(None)
    unit, = collect().units
    assert (unit.generated.path, unit.generated.content, unit.generated.mode) == (str(source), content, 0o644)
    assert unit.installed[0].path == str(installed)
    again = AbsentSource(gone.sha256, gone.mode, content)  # what the render writes helps nobody in these three
    installed.write_bytes(content + b"\n")
    for file in (gone, again):
        with pytest.raises(InventoryError, match=f"the copy at {installed} is another version: bring {source} back"):
            collect(file)
    installed.unlink()
    for file in (gone, again):
        with pytest.raises(InventoryError, match="loaded"):
            collect(file)
    installed.symlink_to("/dev/null")
    with pytest.raises(InventoryError, match="is no copy of its missing published file" if manager == "Linux" else
                       "does not resolve to a regular file"):
        collect()
    installed.unlink()
    # Not loaded and no copy: nothing to ask about it, and the render answers where there is one.
    obs.launchd.pop(name, None)
    obs.properties.pop(name)
    obs.extra[name] = {"Id": name, "LoadState": "not-found", "ActiveState": "inactive", "UnitFileState": "", "FragmentPath": "",
                       "DropInPaths": "", "NeedDaemonReload": "no", "Triggers": "", "TriggeredBy": "", "WorkingDirectory": "",
                       "Environment": "", "ExecStart": ""}
    other = obs.add("other" + Path(name).suffix, scope="host")
    assert [unit.declaration.source.name for unit in collect().units] == [other.name]
    unit, = (unit for unit in collect(again).units if unit.declaration.source == source)
    assert (unit.generated.content, unit.installed) == (content, ())
    source.write_bytes(content)
    with pytest.raises(InventoryError, match="is there again: run the command again"):
        collect()


def test_a_timer_whose_service_file_is_missing_is_still_ours(tmp_path):  # noqa: F811
    obs = Observations(tmp_path)
    service = obs.add("alpha.watch.service", "fleet")
    obs.add("alpha.watch.timer", "fleet", service=service.name)
    source = obs.declarations[0].source
    absent = {str(source): AbsentSource(hashlib.sha256(source.read_bytes()).hexdigest(), 0o644)}
    source.unlink()
    read = collect_enrollment(obs.root, tuple(obs.declarations), package=obs.package, runner=obs.runner, absent=absent)
    assert [unit.target for unit in read.require_complete().units] == ["alpha.watch.service", "alpha.watch.timer"]
    service.write_bytes(service.read_bytes() + b"# by hand\n")
    with pytest.raises(InventoryError, match="is another version"):
        collect_enrollment(obs.root, tuple(obs.declarations), package=obs.package, runner=obs.runner,
                           absent=absent).require_complete()


def _units(at):
    return {row["bot"] or row["scope"]: row for row in read_current_config(
        at.case.root, installation=at.case.installation)["units"] if row["platform"] == "Linux"}


def test_config_apply_puts_missing_service_files_back(team):  # noqa: F811
    at = team()
    units = _units(at)
    files = [Path(units[name]["source"]) for name in ("engineer", "lead")]
    contents = [file.read_bytes() for file in files]
    for file in files:
        file.unlink()
    # Nothing is left of one of them: no copy with the service manager, and nothing there that runs.
    (at.case.directory / files[1].name).unlink()
    at.case.native.states[files[1].name] = "not-found not-found inactive"
    asked, authorize = [], updater._authorize_operator
    at.monkeypatch.setattr(updater, "_authorize_operator", lambda store, **said: asked.append(said) or authorize(store, **said))

    code, review = at.apply()
    assert code == 6 and review["outcome"] == "review_needed", review
    assert asked == [{"settings": True}]
    assert review["outputs"] == sorted(({"path": str(file), "state": "missing"} for file in files), key=lambda row: row["path"])
    code, said = at.text()
    assert all(f"Missing, goes back as it was published: {file}\n" in said for file in files)
    assert said.index("Missing, goes back") < said.index("A yes stops what runs on this computer and starts it again.")
    at.approved(review)
    assert [file.read_bytes() for file in files] == contents
    assert [file.stat().st_mode & 0o777 for file in files] == [units[name]["mode"] for name in ("engineer", "lead")]

    files[0].unlink()
    updater._fetch_prepared_target(at.case.installation, at.later)
    asked.clear()
    with pytest.raises(UpdateError, match=rf"{files[0].name} \(missing; .*Nothing was stopped"):  # as all but `config apply`
        updater.apply_or_continue(at.case.installation, target=at.later)
    assert asked and {"settings": True} not in asked


def test_a_yes_names_every_file_that_it_replaces_or_removes(team):  # noqa: F811
    """Beside a waiting edit too, with one yes. A service file that was changed by hand still refuses."""
    at = team()
    units = _units(at)
    bot, lead = (Path(units[name]["source"]).parent for name in ("engineer", "lead"))
    conf, rules, skills, gone = bot / "bot.conf", bot / "CLAUDE.md", bot / ".claude/skills", lead / ".claude"
    published, had = conf.read_bytes(), sorted(gone.rglob("*"))
    assert had
    at.edit(guardrails=["verify-rollout"])
    conf.write_bytes(published + b"OWN=1\n")
    rules.unlink()
    (skills / "mine\nMissing.md").write_text("my own\n")
    gone.rename(lead / "elsewhere")
    # Neither is a change of somebody's: an empty folder for the bot's own files, and a stamp that each compose writes.
    (bot / "logs").rmdir()
    stamp = bot.parents[1] / "composed.json"
    stamp.write_bytes(stamp.read_bytes() + b"\n")
    code, review = at.apply()
    assert code == 6 and review["outcome"] == "review_needed", review
    states = {rules: "missing_changed", skills / "mine\nMissing.md": "removed", conf: "replaced", gone: "missing"}
    assert review["outputs"] == [{"path": path, "state": state} for path, state in sorted(
        (str(path), state) for path, state in states.items())]
    code, said = at.text()
    assert (f"Missing, goes back with the changes above: {rules}\n" in said and f"Changed by hand, this yes replaces it: {conf}\n"
            in said and "Changed by hand, this yes removes it: '" in said and "\nMissing.md" not in said)
    at.approved(review)
    assert conf.read_bytes() == published and rules.exists() and sorted(gone.rglob("*")) == had
    assert not (skills / "mine\nMissing.md").exists()

    unit = Path(units["engineer"]["source"])
    unit.write_bytes(unit.read_bytes() + b"# by hand\n")
    code, answer = at.apply()
    assert code == 6 and answer["outcome"] == "refused" and f"{unit.name} (changed: other bytes" in answer["why"], answer
