"""What an ordinary update records in the plane registry (#3768).

Only the updater's last stage runs here, `restore_operation`, for small teams that the registry already holds. The
prepared configuration, the registry's database and its scans are the real ones; the services just say that they are
back. A whole update that changes a team is in tests/test_team_projects.py. The registry writes no second row for an
entry that did not change, so these tests count the finished scans as well.
"""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import replace
import json
import shutil
import signal

import pytest

from claudlobby import activation_identity, git_update as updater, update_operation
from claudlobby.standalone import resources
from claudlobby.commands.plane_registry import _verify
from claudlobby.config_plan import ConfigPlanBuilder
from claudlobby.standalone.installation import Installation
from claudlobby.paths import Paths
from claudlobby.plane import emit_api
from claudlobby.plane.db import connect_ro, db_file
from claudlobby.plane.registry_read import entity_history
from tests.package_fixtures import source_package
from tests.plane_setup import initialize_plane
from tests.test_add_team_or_bot import _Killed, _after
from tests.test_update_operation import Store, ended, record  # noqa: F401 (`ended` is a fixture)

REVISION = "a" * 40


class Computer:
    """A computer whose teams the registry holds as they are, and the last stage of an update that changes them."""

    def __init__(self, folder, monkeypatch, *teams, vaults=()):
        self.root = folder / "data"
        self.models = dict.fromkeys(teams, "opus")  # each lead's
        self.vaults = {team: folder / f"{team}-vault" for team in vaults}
        for vault in self.vaults.values():
            vault.mkdir()
        self.switches = {}  # by team, as an update was approved with them
        self.trace = []
        library = folder / "library"  # a small one: each scan reads all of it
        (library / "voices").mkdir(parents=True)
        self.voice = library / "voices/example.md"
        self.voice.write_text("a voice\n")
        self.package = replace(source_package(), library=library, voices=self.voice.parent, source_revision=REVISION,
                               installation=Installation(folder / "installation", self.root))
        initialize_plane(self.root)
        monkeypatch.setenv("PLANE_EMIT_DISABLED", "0")  # tests record nothing unless they say so
        monkeypatch.setattr(resources, "get_resources", lambda **_: self.package)
        monkeypatch.setattr(update_operation, "read_current_config", lambda *_, **__: self.store.record["candidate_config"])
        monkeypatch.setattr(update_operation, "restore_consumer", self._back)
        monkeypatch.setattr(update_operation, "_resume_restarted", lambda *_: self.trace.append("told"))
        activation_identity.scan_registry(self._plan(), package=self.package)

    def _back(self, store, key, *_, **__):
        current = store.load()
        current["consumers"][key]["restore"] = "done"
        store.save(current)
        self.trace.append("back")

    def _plan(self):
        """The prepared configuration, from the teams' files as they are now."""
        files = {}
        for name, model in self.models.items():
            files[name] = self.root / "local" / name / "fleet.yaml"
            files[name].parent.mkdir(parents=True, exist_ok=True)
            files[name].write_text(json.dumps({"fleet": {
                "name": name, "service_prefix": f"com.example.{name}", "manager": "lead", "system_defaults": False,
                "defaults": {"claudron_vault_path": str(self.vaults[name])} if name in self.vaults else {},
                "bots": {"lead": {"expertise": ["example"], "model": model}, "engineer": {"expertise": ["example"]}}}}))
        shutil.rmtree(self.root / "state/update-work/render", ignore_errors=True)  # the update before this one's
        builder = ConfigPlanBuilder(self.root, fleets=tuple(sorted(files)), effects={
            "fleet_manifests": {name: str(path) for name, path in files.items()},
            "switches": {"fleets": {name: self.switches.get(name, {}) for name in files}}})
        builder.effects["fleet_sources"] = {name: {
            kind: {"path": str(source), "sha256": builder.input_content(source)}
            for kind, source in (("fleet", path), ("projects", path.with_name("projects.yaml")))}
            for name, path in files.items()}
        return builder.freeze(REVISION)

    def prepare(self):
        """An update whose configuration is in place, and whose services are still to come back."""
        plan, data = self._plan(), record()
        data.update(phase="restore", config_fingerprint=plan.fingerprint, config_committed=True, maintenance=False,
                    candidate_config={"fingerprint": "candidate", "fleets": {name: {} for name in plan.fleets}})
        self.store, self.trace[:] = Store(data), []
        self.store.root, self.store.installation = self.root, self.package.installation
        self.store.state = self.root / "state"

    def restore(self):
        return update_operation.restore_operation(self.store, None)

    def update(self):
        self.prepare()
        return self.restore()

    def _plane(self):
        return closing(connect_ro(db_file(self.root)))

    def scans(self):
        """How many finished scans each team has."""
        with self._plane() as conn:
            details = [json.loads(row[0]) for row in conn.execute(
                "SELECT detail FROM events WHERE kind = 'declaration' AND event = 'scan_completed'")]
        return Counter(detail["scope"].removeprefix("host+shared+fleet:") for detail in details if detail["complete"])

    def rows(self, name):
        """What the registry holds for one entry, oldest first."""
        with self._plane() as conn:
            return [row["payload"] for row in entity_history(conn, name)]

    def recorded_models(self):
        """The model in each row of web-app's lead."""
        return [row["model"] for row in self.rows("bot:web-app/lead")]

    def agrees(self):
        """`plane registry --verify` for every team: it raises and names what differs."""
        with self._plane() as conn:
            return all(_verify(conn, Paths(self.root, package=self.package, fleet_dir=self.root / "local" / team))
                       .data["checked"] > 0 for team in self.models)


@pytest.fixture
def two_teams(tmp_path, monkeypatch):
    return Computer(tmp_path.resolve(), monkeypatch, "web-app", "docs-site")


def _status(done):
    return updater.status_view({**done, "job_outcome": {"attempt": 1, "at": 1, "result": "finished"}})


def test_an_update_records_one_scan_for_the_team_it_changed_and_none_for_another(two_teams):
    assert two_teams.scans() == {"web-app": 1, "docs-site": 1} and two_teams.recorded_models() == ["opus"]
    two_teams.models["web-app"] = "haiku"
    two_teams.voice.write_text("another voice\n")
    done = two_teams.update()
    assert two_teams.scans() == {"web-app": 2, "docs-site": 1} and two_teams.recorded_models() == ["opus", "haiku"]
    assert two_teams.agrees()
    assert updater.healthy_done(done) and done["registry_scans"] == {"web-app": "recorded"}
    assert _status(done)["update"]["registry_scans"] == {"web-app": "recorded"} and "finished" not in _status(done)
    # An update can only go forward. One that takes the change back is a change too.
    two_teams.models["web-app"] = "opus"
    two_teams.update()
    assert two_teams.scans() == {"web-app": 3, "docs-site": 1}
    assert two_teams.recorded_models() == ["opus", "haiku", "opus"] and two_teams.agrees()


def test_a_change_that_no_team_uses_is_one_scan_in_all(two_teams):
    two_teams.voice.write_text("another voice\n")
    done = two_teams.update()
    # The first team by name makes it, and it covers the others.
    assert two_teams.scans() == {"web-app": 1, "docs-site": 2} and two_teams.agrees()
    assert done["registry_scans"] == {"docs-site": "recorded"}


@pytest.mark.parametrize("vaults", [("docs-site", "web-app"), ("web-app",)], ids=["a-vault-each", "the-first-team-has-none"])
def test_the_row_of_a_vault_takes_the_scan_of_a_team_that_uses_it(tmp_path, monkeypatch, vaults):
    """A new version can change the row of every vault at once, and the library's rows with them."""
    computer = Computer(tmp_path.resolve(), monkeypatch, "web-app", "docs-site", vaults=vaults)
    computer.voice.write_text("another voice\n")
    for vault in computer.vaults.values():
        (vault / ".gitignore").write_text("runtime\n.env\n")
    done = computer.update()
    assert computer.agrees()
    # A team without a vault has only the library's row behind, and the other one's scan brings that in.
    assert computer.scans() == {team: 2 if team in vaults else 1 for team in computer.models}
    assert done["registry_scans"] == dict.fromkeys(vaults, "recorded")


def test_an_update_that_changes_no_row_records_none(two_teams):
    two_teams.models["web-app"] = "haiku"
    two_teams.update()
    assert two_teams.scans() == {"web-app": 2, "docs-site": 1}  # that change is in, so nothing is behind
    done = two_teams.update()
    assert two_teams.scans() == {"web-app": 2, "docs-site": 1} and "registry_scans" not in done and two_teams.agrees()


def test_a_scan_that_fails_is_reported_and_stops_nothing(two_teams, monkeypatch, capsys):
    two_teams.models["web-app"] = "haiku"

    def refused(_context):
        two_teams.trace.append("scan")
        raise activation_identity.ActivationError("the database is away")
    with monkeypatch.context() as patch:
        patch.setattr(activation_identity, "_registry_scan", refused)
        done = two_teams.update()
    # Every service was back, and the lead told, before the scan.
    assert two_teams.trace == ["back"] * len(done["consumers"]) + ["told", "scan"]
    assert updater.healthy_done(done) and two_teams.recorded_models() == ["opus"]
    why = done["registry_scans"]["web-app"]
    assert "the database is away" in why
    message = _status(done)["finished"]["message"]
    assert message == (
        "The update is done and its bots are back, but `claudlobby plane registry` was not brought up to date for "
        f"web-app: {why}. What it shows there is from before the update; the bots run as updated. The next update tries again.")
    updater._finish(two_teams.store)
    assert message in capsys.readouterr().err
    later = two_teams.update()
    assert later["registry_scans"] == {"web-app": "recorded"} and "finished" not in _status(later)
    assert two_teams.recorded_models() == ["opus", "haiku"] and two_teams.agrees()


@pytest.mark.parametrize("model, order, behind", [("haiku", ["web-app", "docs-site"], ["web-app"]),
                                                  ("opus", ["docs-site", "web-app"], [])],
                         ids=["with-a-row-of-its-own", "with-shared-rows-only"])
def test_the_next_team_brings_in_what_a_failed_first_scan_left(two_teams, monkeypatch, model, order, behind):
    """The library's text changed for both teams. Only a team that the registry still shows as it was is named."""
    two_teams.models["web-app"] = model
    two_teams.voice.write_text("another voice\n")
    real, scanned = activation_identity._registry_scan, []

    def first_fails(context):
        scanned.append(context.fleet.name)
        if len(scanned) == 1:
            raise activation_identity.ActivationError("the database is away")
        return real(context)
    with monkeypatch.context() as patch:
        patch.setattr(activation_identity, "_registry_scan", first_fails)
        done = two_teams.update()
    assert scanned == order and len(two_teams.rows("shared/voices/example")) == 2
    assert [team for team in order if done["registry_scans"][team] != "recorded"] == behind
    message = _status(done).get("finished", {}).get("message", "")
    assert [team for team in order if team in message] == behind


@pytest.mark.parametrize("switch, off", [("PLANE_EMIT_ENABLED", "0"), ("PLANE_EMIT_DISABLED", "1")])
def test_a_team_whose_recording_is_switched_off_keeps_its_rows(two_teams, switch, off):
    two_teams.models["web-app"] = "haiku"
    (two_teams.root / ".env").write_text(f"{switch}={off}\n")
    # An update goes by the switches it was approved with, so the line counts from the next one on (#3401).
    assert two_teams.update().get("registry_scans") == {"web-app": "recorded"}
    two_teams.models["web-app"], two_teams.switches["web-app"] = "opus", {switch: off}
    done = two_teams.update()
    assert updater.healthy_done(done) and "finished" not in _status(done)
    assert done["registry_scans"] == {"web-app": "switched off"}
    assert two_teams.scans() == {"web-app": 2, "docs-site": 1} and two_teams.recorded_models() == ["opus", "haiku"]


def _cut_in_the_scan(patch):
    """The process ends between two of the scan's transactions: the team's own rows are in, the shared ones aren't."""
    real = emit_api.emit_batch

    def dying(root, events, **options):
        own = [event for event in events
               if (event.get("payload") or {}).get("entity_type") in ("fleet", "project", "bot")]
        if not own:
            return real(root, events, **options)
        real(root, own, **options)
        raise _Killed("emit_batch")
    patch.setattr(emit_api, "emit_batch", dying)


def _asked_to_end_in_the_scan(patch):
    """SIGTERM, as when the computer shuts down."""
    real = activation_identity._registry_scan

    def asked(context):
        signal.raise_signal(signal.SIGTERM)
        return real(context)
    patch.setattr(activation_identity, "_registry_scan", asked)


#: Where the run ends, and what is recorded by then: the finished scans, the rows of the team's lead, and those of the
#: library text that every team shares. One of each is from before the update.
CUTS = {
    "before the scan": (lambda patch: _after(patch, update_operation, "_resume_restarted"), (1, 1, 1)),
    "in the scan": (_cut_in_the_scan, (1, 2, 1)),
    "asked to end in the scan": (_asked_to_end_in_the_scan, (2, 2, 2)),
    "after the scan": (lambda patch: _after(patch, update_operation, "scan_registry"), (2, 2, 2)),
}


@pytest.mark.parametrize("cut", CUTS)
def test_an_update_that_was_cut_off_and_goes_on_records_once(tmp_path, monkeypatch, ended, cut):  # noqa: F811
    computer, (end, by_then) = Computer(tmp_path.resolve(), monkeypatch, "web-app"), CUTS[cut]

    def recorded():
        return computer.scans()["web-app"], len(computer.rows("bot:web-app/lead")), len(computer.rows("shared/voices/example"))
    computer.models["web-app"] = "haiku"
    computer.voice.write_text("another voice\n")
    computer.prepare()
    with monkeypatch.context() as patch:
        end(patch)
        with pytest.raises((_Killed, ended)):
            computer.restore()
    assert computer.store.record["phase"] == "restore" and recorded() == by_then
    done = computer.restore()
    assert updater.healthy_done(done) and "finished" not in _status(done)
    assert recorded() == (2, 2, 2) and computer.recorded_models() == ["opus", "haiku"] and computer.agrees()
    # Held messages and the lead's notice go out once, unless the run ended in that very step.
    assert computer.trace.count("told") == (2 if cut == "before the scan" else 1)
