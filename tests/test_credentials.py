"""Unit tests for claudlobby/credentials.py — the #1104 credential reconciler.

The properties under test are the ones the issue turns on: shape 3 is never
silently omitted, a shadowed value is never reported as merely missing, and no
credential VALUE ever reaches the output.
"""

from __future__ import annotations

import os
import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace

import pytest

from claudlobby import credentials as creds

FLEET_YAML = dedent("""\
    fleet:
      manager: worker
      name: t
      service_prefix: com.t
      accounts:
        default: ~/.claude
      bots:
        worker:
          expertise: [software-engineering]
          integrations: [acme]
""")


def test_generated_credentials_reconcile_selects_own_fleet(tmp_path, monkeypatch):
    from claudlobby import context
    from claudlobby.commands import host_credentials
    from tests.package_fixtures import source_package

    root = tmp_path / "data"
    own = root / "local" / "own"
    own.mkdir(parents=True)
    (root / "fleet.yaml").write_text(FLEET_YAML)
    (own / "fleet.yaml").write_text(FLEET_YAML.replace("name: t", "name: own"))
    monkeypatch.setattr(context, "get_resources", source_package)
    monkeypatch.setenv("FLEET_NAME", "own")
    checked = []
    monkeypatch.setattr(creds, "reconcile", lambda paths, fleet:
                        (checked.append(fleet.name) or [], {}))
    monkeypatch.setattr(creds, "format_report", lambda findings, scope: "checked")
    args = SimpleNamespace(root=root, fleet=None, seed=False,
                           public_command="host.credentials.reconcile")
    result = host_credentials.dispatch(args)
    assert checked == ["own"]
    assert result.data["fleet"] == "own"

INTEGRATION = dedent("""\
    ---
    title: Acme
    type: cli
    env_contract:
      ACME_TOKEN:
        description: Acme API token
        default_tier: fleet
    ---

    # Acme
""")


@pytest.fixture
def estate(tmp_path: Path, monkeypatch):
    """A root with a SEPARATE fleet dir, so tier shadowing is expressible.

    The shared `make_paths` helper sets root == fleet_dir, which collapses the
    two tiers into one file and makes the shadowing case — the one that bit the
    estate — impossible to write.
    """
    from claudlobby.config import load_fleet
    from tests.package_fixtures import source_package
    from claudlobby.paths import Paths

    root = tmp_path / "claudlobby"
    (root / "library").mkdir(parents=True)

    # The REAL runtime resolver, because this module now answers through it.
    # A stub would let this suite certify a cascade the runtime does not have,
    # which is the class of defect the whole change is about.
    repo = Path(__file__).resolve().parent.parent
    (root / "lib").mkdir(parents=True, exist_ok=True)
    # supervisor.sh is a third required sibling: lib-common.sh unconditionally
    # sources it from its own directory (#1573 task 6).
    for f in ("lib-common.sh", "env-tiers.sh", "supervisor.sh"):
        (root / "lib" / f).write_bytes((repo / "claudlobby/_runtime_scripts" / f).read_bytes())
    # An isolated HOST tier. Without this the tests would read the developer's
    # own ~/.env — non-hermetic, and on a machine that happens to define one of
    # these vars the suite would go green for the wrong reason.
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    fleet_dir = root / "local" / "t"
    fleet_dir.mkdir(parents=True)
    (fleet_dir / "fleet.yaml").write_text(FLEET_YAML)
    (fleet_dir / "library" / "integrations").mkdir(parents=True)
    (fleet_dir / "library" / "integrations" / "acme.md").write_text(INTEGRATION)

    fleet, _ = load_fleet(fleet_dir / "fleet.yaml")
    package = replace(source_package(), library=root / "library", native=root / "lib")
    paths = Paths(root=root, fleet_dir=fleet_dir, package=package)
    return root, fleet_dir, fleet, paths


def _write_env(path: Path, **vars_):
    path.write_text("".join(f"export {k}={v}\n" for k, v in vars_.items()))


def _shape(findings, n):
    return [f for f in findings if f.shape == n]


class TestShapeOne:
    def test_value_present_is_ok(self, estate):
        _root, fleet_dir, fleet, paths = estate
        _write_env(fleet_dir / ".env", ACME_TOKEN="sekrit")
        findings, _ = creds.reconcile(paths, fleet)
        row = next(f for f in _shape(findings, 1) if f.subject == "ACME_TOKEN")
        assert row.verdict == "OK"

    def test_absent_everywhere_is_fail(self, estate):
        _root, fleet_dir, fleet, paths = estate
        _write_env(fleet_dir / ".env", OTHER="x")
        findings, _ = creds.reconcile(paths, fleet)
        row = next(f for f in _shape(findings, 1) if f.subject == "ACME_TOKEN")
        assert row.verdict == "FAIL"
        assert "absent from every tier" in row.detail

    def test_present_but_empty_is_distinct_from_absent(self, estate):
        """Different diagnosis, different remedy — someone provisioned the slot
        and left it blank, rather than nobody knowing it was needed."""
        _root, fleet_dir, fleet, paths = estate
        _write_env(fleet_dir / ".env", ACME_TOKEN="")
        findings, _ = creds.reconcile(paths, fleet)
        row = next(f for f in _shape(findings, 1) if f.subject == "ACME_TOKEN")
        assert row.verdict == "FAIL"
        assert "EMPTY" in row.detail
        assert "absent from every tier" not in row.detail

    def test_a_value_at_a_less_specific_tier_simply_resolves(self, estate):
        """INVERTS `test_shadowed_by_tier_says_so`.

        WHY THE OLD ASSERTION WAS WRONG: it asserted FAIL / "shadowed, not
        missing" for a value at root while the fleet has its own `.env`. That
        was the best answer available to a reader that consulted ONE tier — it
        at least stopped someone re-adding a credential that existed. But the
        runtime sources root AND fleet, and the fleet file here does not assign
        ACME_TOKEN, so nothing shadows anything: the bot gets the value. The old
        test therefore certified a FAILURE THAT DOES NOT EXIST, and #1226's
        deliverable 5 says so in as many words — "shadowed, not missing" stops
        being a reported state and becomes a resolved one.

        Not a relaxation. The case it used to cover is now covered by
        `test_an_empty_assignment_that_blanks_a_real_value_fails`, which is the
        state that genuinely breaks a bot and that the old reader could not
        express at all.
        """
        root, fleet_dir, fleet, paths = estate
        _write_env(root / ".env", ACME_TOKEN="the-good-one")
        _write_env(fleet_dir / ".env", UNRELATED="x")
        findings, _ = creds.reconcile(paths, fleet)
        row = next(f for f in _shape(findings, 1) if f.subject == "ACME_TOKEN")
        assert row.verdict == "OK"
        assert "root" in row.detail

    def test_an_empty_assignment_that_blanks_a_real_value_fails(self, estate):
        """What replaces "shadowed, not missing", and it is strictly worse.

        An EMPTY assignment at a more specific tier beats a real value upstream,
        because sourcing is assignment. The key is set, so nothing calls it
        missing; a value exists, so nothing calls it unconfigured; and the
        integration gets "". Live on this estate: two fleets carry a pristine
        `export GITHUB_PAT=` scaffold stub.
        """
        root, fleet_dir, fleet, paths = estate
        _write_env(root / ".env", ACME_TOKEN="the-good-one")
        (fleet_dir / ".env").write_text("export ACME_TOKEN=\n")
        findings, _ = creds.reconcile(paths, fleet)
        row = next(f for f in _shape(findings, 1) if f.subject == "ACME_TOKEN")
        assert row.verdict == "FAIL"
        assert "BLANKS" in row.detail
        assert "root" in row.detail

    def test_a_host_tier_credential_is_not_called_missing(self, estate):
        """The defect alex found, as a unit test.

        A value in `~/.env` resolves at boot. The old reader enumerated root and
        fleet only and reported "absent from every tier" — false, and it sends
        an operator to provision a credential that is already there.
        """
        _root, _fleet_dir, fleet, paths = estate
        _write_env(Path(os.environ["HOME"]) / ".env", ACME_TOKEN="from-host")
        findings, _ = creds.reconcile(paths, fleet)
        row = next(f for f in _shape(findings, 1) if f.subject == "ACME_TOKEN")
        assert row.verdict == "OK", row.detail
        assert "host" in row.detail


class TestShapeTwo:
    def test_value_with_no_equipped_consumer_fails(self, estate):
        _root, fleet_dir, fleet, paths = estate
        _write_env(fleet_dir / ".env", ACME_TOKEN="x", ORPHAN_TOKEN="y")
        findings, _ = creds.reconcile(paths, fleet)
        subjects = {f.subject for f in _shape(findings, 2)}
        assert "ORPHAN_TOKEN" in subjects
        assert "ACME_TOKEN" not in subjects

    def test_empty_orphan_is_not_reported(self, estate):
        """An empty key is not a stored credential — reporting it as dead weight
        would bury the real ones."""
        _root, fleet_dir, fleet, paths = estate
        _write_env(fleet_dir / ".env", ACME_TOKEN="x", ORPHAN_TOKEN="")
        findings, _ = creds.reconcile(paths, fleet)
        assert "ORPHAN_TOKEN" not in {f.subject for f in _shape(findings, 2)}


class TestShapeThreeIsNeverSilent:
    """The property the whole module turns on."""

    def test_unknown_is_emitted_for_every_equipped_integration(self, estate):
        _root, fleet_dir, fleet, paths = estate
        _write_env(fleet_dir / ".env", ACME_TOKEN="x")
        findings, _ = creds.reconcile(paths, fleet)
        rows = _shape(findings, 3)
        assert [r.verdict for r in rows] == ["UNKNOWN"]
        assert "no consumer contract published for acme" in rows[0].detail

    def test_unknown_is_counted_in_the_report(self, estate):
        _root, fleet_dir, fleet, paths = estate
        _write_env(fleet_dir / ".env", ACME_TOKEN="x")
        findings, scope = creds.reconcile(paths, fleet)
        text = creds.format_report(findings, scope)
        assert "unknown=1" in text
        assert "This is a gap, not a pass." in text

    def test_unknown_alone_does_not_fail_the_run(self, estate):
        """A disclosed gap is not a defect. If UNKNOWN exited nonzero, operators
        would suppress the check and lose shapes 1 and 2 with it."""
        _root, fleet_dir, fleet, paths = estate
        _write_env(fleet_dir / ".env", ACME_TOKEN="x")
        findings, _ = creds.reconcile(paths, fleet)
        assert not creds.exits_nonzero(findings)

    def test_a_failing_run_still_exits_nonzero(self, estate):
        _root, fleet_dir, fleet, paths = estate
        _write_env(fleet_dir / ".env", NOTHING="x")
        findings, _ = creds.reconcile(paths, fleet)
        assert creds.exits_nonzero(findings)


class TestRedaction:
    def test_no_credential_value_reaches_the_report(self, estate):
        """This output goes into PR bodies and chat."""
        root, fleet_dir, fleet, paths = estate
        _write_env(root / ".env", ACME_TOKEN="SUPERSECRETVALUE")
        _write_env(fleet_dir / ".env", ORPHAN="ANOTHERSECRET")
        findings, scope = creds.reconcile(paths, fleet)
        text = creds.format_report(findings, scope)
        assert "SUPERSECRETVALUE" not in text
        assert "ANOTHERSECRET" not in text
        # ...while still naming the KEY, which is the actionable half.
        assert "ACME_TOKEN" in text
        assert "ORPHAN" in text

    def test_public_reconcile_keeps_failures_and_unknown_without_values(
        self, estate, monkeypatch, capsys
    ):
        from claudlobby import context
        from claudlobby.__main__ import main

        root, fleet_dir, _fleet, paths = estate
        monkeypatch.setattr(context, "get_resources", lambda: paths.package)
        _write_env(root / ".env", ACME_TOKEN="SUPERSECRETVALUE")
        _write_env(fleet_dir / ".env", ORPHAN="ANOTHERSECRET")
        assert main(["--root", str(root), "--fleet", "t", "host", "credentials",
                     "reconcile", "--json"]) == 4
        output = capsys.readouterr().out
        result = json.loads(output)
        assert result["command"] == "host.credentials.reconcile"
        assert result["data"]["failed"] == 1
        assert result["data"]["unknown"] == 1
        assert {row["subject"] for row in result["data"]["findings"]} == {
            "ACME_TOKEN", "ORPHAN", "acme"}
        assert "SUPERSECRETVALUE" not in output and "ANOTHERSECRET" not in output
        with pytest.raises(SystemExit):
            main(["--root", str(root), "--fleet", "t", "creds-reconcile"])


def _admit(monkeypatch, check, release, root, tmp_path, package_dir):
    """Admit ``release`` and give the check a native environment, as the
    timer's unit has one."""
    @contextmanager
    def admitted(root, expected_release=None):
        yield release

    monkeypatch.delenv("CLAUDLOBBY_RELEASE_ID", raising=False)
    monkeypatch.delenv("CLAUDLOBBY_ARTIFACT_ID", raising=False)
    monkeypatch.setattr(check, "mutation_admission", admitted)
    monkeypatch.setattr(check, "native_environment", lambda paths, current: {
        "CLAUDLOBBY_ROOT": str(root), "FLEET_ROOT": str(paths.fleet_config_dir),
        "CLAUDLOBBY_NATIVE_DIR": str(paths.lib),
        "CLAUDLOBBY_CLI": str(tmp_path / "selected-cli"),
        "CLAUDLOBBY_INSTALLATION": str(package_dir)})


def _found(*results):
    from claudlobby.key_checks import FleetCheck
    return FleetCheck(tuple(results), None, len(results), 0.25)


def test_selected_credential_check_checks_exact_fleet_and_refuses_foreign_bot(
    tmp_path, monkeypatch
):
    """The check runs in this process on the selected fleet's own bots and
    paths, records what it found, and forgets the shell probe's state file."""
    from claudlobby import credential_check as check
    from claudlobby.config import BotConfig, FleetConfig
    from claudlobby.credentials import DeclarationsUnreadable
    from claudlobby.env_tiers import ResolverUnavailable
    from claudlobby.key_checks import KeyResult
    from claudlobby.paths import Paths
    from tests.package_fixtures import git_package
    from claudlobby.runtime_admission import GitCurrentRuntime

    root = tmp_path / "root"
    fleet_root = root / "local" / "f"
    fleet_root.mkdir(parents=True)
    manifest = fleet_root / "fleet.yaml"
    manifest.write_text("fleet: {name: f}\n")
    other_root = root / "local" / "g"
    other_root.mkdir(parents=True)
    other_manifest = other_root / "fleet.yaml"
    other_manifest.write_text("fleet: {name: g}\n")
    package = git_package(root)
    package = replace(package, native=package.runtime_native)
    paths = Paths(root=root, fleet_dir=fleet_root, package=package)
    other_paths = Paths(root=root, fleet_dir=other_root, package=package)
    fleet = FleetConfig(name="f", manager="manager", service_prefix="test",
                        bots={name: BotConfig(bot_id=name, name=name, expertise=["x"])
                              for name in ("manager", "worker")})
    destination = SimpleNamespace(paths=paths, fleet=fleet)
    other_fleet = FleetConfig(name="g", manager="manager", service_prefix="test",
                              bots={"manager": BotConfig(bot_id="manager", name="manager",
                                                         expertise=["x"])})
    other_destination = SimpleNamespace(paths=other_paths, fleet=other_fleet)
    release = GitCurrentRuntime(paths.package.installation, paths.package.source_revision,
        "c" * 64, {"fleets": {"f": {"manifest": str(manifest), "fleet": manifest.read_text()},
                              "g": {"manifest": str(other_manifest), "fleet": other_manifest.read_text()}}})
    _admit(monkeypatch, check, release, root, tmp_path, paths.package.installation.directory)
    checked, recorded = [], []
    answer = KeyResult("worker", "ACME_TOKEN", "acme", "fleet", "works", "HTTP 200")

    def fake_check(paths, fleet):
        checked.append((paths, fleet))
        return _found(answer)

    def fake_record(destination, found):
        recorded.append((destination, found))
        return "the report"

    monkeypatch.setattr(check, "resolve_operation_scope", lambda **kwargs: (
        destination, SimpleNamespace(bot_id="worker")))
    with pytest.raises(check.CredentialCheckError, match="only the selected fleet manager"):
        check.check_credentials(root=root, fleet="f", check=fake_check, record=fake_record)
    assert not checked and not recorded

    old_state = root / "state/creds-check"
    old_state.mkdir(parents=True)
    (old_state / "f.json").write_text("{}")
    (old_state / "g.json").write_text("{}")
    monkeypatch.setattr(check, "resolve_operation_scope", lambda **kwargs: (
        destination, SimpleNamespace(bot_id="manager")))
    result = check.check_credentials(root=root, fleet="f", check=fake_check, record=fake_record)
    assert result.fleet == "f" and result.release_id is None
    assert result.source_revision == release.revision
    assert result.config_fingerprint == release.config_fingerprint
    assert checked[-1] == (paths, fleet) and recorded[-1] == (destination, _found(answer))
    assert result.found == _found(answer) and result.report == "the report"
    # The shell probe's state is not carried over; another fleet's stays.
    assert not (old_state / "f.json").exists() and (old_state / "g.json").exists()

    monkeypatch.setattr(check, "resolve_operation_scope", lambda **kwargs: (
        other_destination, SimpleNamespace(bot_id="manager")) if kwargs["fleet"] == "g" else (
        destination, SimpleNamespace(bot_id="manager")))
    other_result = check.check_credentials(root=root, fleet="g", check=fake_check, record=fake_record)
    assert other_result.fleet == "g" and checked[-1] == (other_paths, other_fleet)
    assert not old_state.exists()

    # A bot whose declarations or levels cannot be read stops the run: it is
    # not a bot that needs nothing, and nothing is recorded for it (#2968).
    recorded.clear()
    for failure, message in (
            (DeclarationsUnreadable("worker", OSError("unreadable")),
             "the credentials bot worker declares cannot be read: unreadable"),
            (ResolverUnavailable("bash is missing"),
             "credential levels cannot be read: bash is missing")):
        def broken(paths, fleet, failure=failure):
            raise failure

        with pytest.raises(check.CredentialCheckError) as stopped:
            check.check_credentials(root=root, fleet="f", check=broken, record=fake_record)
        assert str(stopped.value) == message
    assert not recorded


ACTIVATED_FLEET = dedent("""\
    fleet:
      name: f
      manager: manager
      service_prefix: test
      telegram_group_chat_id: "-1001111111111"
      accounts:
        default: ~/.claude
      bots:
        manager:
          expertise: [x]
        worker:
          expertise: [x]
""")


def test_selected_credential_check_checks_the_activated_roster_after_a_fleet_yaml_edit(
    tmp_path, monkeypatch
):
    """#2515: an edit to fleet.yaml after activation is not live until the next
    activation, so the hourly check tests the roster and alert chat frozen in the
    activated plan, and says the source has changed. The destination is read from
    the plan's frozen bytes by context_from_plan, as resolve_operation_scope reads
    it, so the edit below changes the file on disk and nothing the check is given."""
    from claudlobby import credential_check as check
    from claudlobby.active_config import context_from_plan
    from tests.package_fixtures import git_package
    from claudlobby.runtime_admission import GitCurrentRuntime

    root = tmp_path.resolve() / "root"
    fleet_root = root / "local" / "f"
    fleet_root.mkdir(parents=True)
    manifest = fleet_root / "fleet.yaml"
    manifest.write_text(ACTIVATED_FLEET)
    frozen = {"path": str(manifest), "sha256": "activated"}
    projects = {"path": str(fleet_root / "projects.yaml"), "sha256": None}
    plan = SimpleNamespace(
        fleets=["f"], data_root=root,
        effects={"fleet_sources": {"f": {"fleet": frozen, "projects": projects}},
                 "fleet_manifests": {"f": str(manifest)}},
        frozen_input=lambda item, required=False: (
            (manifest, ACTIVATED_FLEET.encode()) if item is frozen
            else (fleet_root / "projects.yaml", None)))
    package = git_package(root)
    package = replace(package, native=package.runtime_native)
    release = GitCurrentRuntime(package.installation, package.source_revision, "c" * 64,
        {"fleets": {"f": {"manifest": str(manifest), "fleet": ACTIVATED_FLEET}}})
    _admit(monkeypatch, check, release, root, tmp_path, package.installation.directory)
    # The timer's scope: no generated bot origin, and a destination read from the
    # plan's frozen bytes on each call.
    monkeypatch.setattr(check, "resolve_operation_scope", lambda **kwargs: (
        context_from_plan(plan, kwargs["fleet"], package=package), None))
    checked = []

    def fake_check(paths, fleet):
        checked.append((sorted(fleet.bots), fleet.telegram_group_chat_id))
        return _found()

    def run():
        return check.check_credentials(root=root, fleet="f", check=fake_check,
                                       record=lambda destination, found: None)

    activated = (["manager", "worker"], "-1001111111111")
    first = run()
    assert checked[-1] == activated

    # The edit adds a bot and moves the chat; neither is live before activation.
    manifest.write_text(ACTIVATED_FLEET.replace("-1001111111111", "-1002222222222")
                        + "    intruder:\n      expertise: [x]\n")
    result = run()
    assert len(checked) == 2, "an edit pending activation must not stop the check"
    assert checked[-1] == activated
    assert not first.fleet_source_changed and result.fleet_source_changed

    # A source that is gone, or one that cannot be fingerprinted, has changed too.
    manifest.unlink()
    assert run().fleet_source_changed
    os.mkfifo(manifest)
    assert run().fleet_source_changed
    assert len(checked) == 4 and checked[-1] == activated


def _checked(*, failing: bool, changed: bool = False, unusable: str | None = None):
    """What ``check_credentials`` returns, built from real records: one key
    that works or is refused, one with no check, and the alert chat. With
    ``unusable``, the Plane's record could not be read and the one message
    reached no carrier, as a canary with no channel and no database saw it."""
    from datetime import datetime, timezone

    from claudlobby import key_problems as kp
    from claudlobby.credential_check import CredentialCheckResult
    from claudlobby.key_checks import ALERT_CHAT, AlertRoute, Answer, FleetCheck, KeyResult

    rows = (KeyResult("worker", "ACME_TOKEN", "acme", "fleet", "rejected" if failing else "works",
                      "api.acme.test: HTTP 401: the provider refused the key" if failing
                      else "HTTP 200 from api.acme.test"),
            KeyResult("worker", "SPOTIFY_TOKEN", "spotify", "bot", "unknown",
                      "Not checked: no check is written for this key", checked=False),
            KeyResult("manager", ALERT_CHAT, "telegram", "computer", "works",
                      "sent as manager: the sender can see the alert chat"))
    groups = kp.group_results(rows)
    notices = kp.decide(groups, kp.Record({}, {}, {}, {}), datetime(2026, 12, 1, tzinfo=timezone.utc), "t")
    report = kp.Report(tuple(groups), tuple(notices), None, ("manager",) if notices else ())
    if unusable is not None:
        report = kp.Report(tuple(groups), (), unusable,
                           ("key_record_unusable: manager failed, telegram unconfigured",))
    route = AlertRoute("-1001234567890", "manager", {}, Answer("works", "the sender can see the alert chat"))
    return CredentialCheckResult("t", "r-selected", FleetCheck(rows, route, 2, 0.5), report,
                                 fleet_source_changed=changed)


def test_public_credential_check_reports_each_key_and_fails_on_a_problem(estate, monkeypatch, capsys):
    """By hand, each key reads as one line with its level and bots, never a
    value, and a key that fails is the command's answer: it exits 4."""
    from claudlobby import context
    from claudlobby.__main__ import main
    from claudlobby import credential_check

    root, _fleet_dir, _fleet, paths = estate
    monkeypatch.setattr(context, "get_resources", lambda: paths.package)
    command = ["--root", str(root), "--fleet", "t", "host", "credentials", "check"]

    monkeypatch.setattr(credential_check, "check_credentials", lambda **kwargs: _checked(failing=False))
    assert main([*command, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["command"] == "host.credentials.check"
    data = result["data"]
    assert (data["failing"], data["requests"], data["notices"], data["record_unusable"]) == (0, 2, [], None)
    assert [(k["key"], k["level"], k["result"], k["checked"]) for k in data["keys"]] == [
        ("ACME_TOKEN", "fleet", "works", True), ("SPOTIFY_TOKEN", "bot", "unknown", False),
        ("alert-chat", "computer", "works", True)]
    assert data["alert_chat"] == {"sender": "manager", "source": "chosen", "result": "works",
                                  "detail": "the sender can see the alert chat"}
    assert main(command) == 0
    out = capsys.readouterr().out
    assert "t: 3 key answer(s) from 2 request(s) in 0.5 s." in out
    assert "works            ACME_TOKEN (fleet): HTTP 200 from api.acme.test [worker]" in out
    assert "not checked      SPOTIFY_TOKEN (bot worker): Not checked" in out
    alert = [line for line in out.splitlines() if "The fleet's Telegram alert chat" in line]
    assert len(alert) == 1 and "sent as manager: the sender can see" in alert[0]

    monkeypatch.setattr(credential_check, "check_credentials", lambda **kwargs: _checked(failing=True))
    assert main([*command, "--json"]) == 4
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["message"] == "1 key problem(s) in t"
    assert result["data"]["failing"] == 1
    assert result["data"]["notices"] == [{"event": "key_problem_opened", "problem": "ACME_TOKEN@fleet"}]
    assert main(command) == 4
    captured = capsys.readouterr()
    assert "rejected         ACME_TOKEN (fleet): api.acme.test: HTTP 401" in captured.out
    assert "t: key_problem_opened: ACME_TOKEN (fleet)" in captured.out
    assert "1 key problem(s) in t" in captured.err


def test_the_fix_line_a_problem_message_gives_is_a_command_that_runs(estate, monkeypatch, capsys):
    """A person told "run `claudlobby ...`" runs exactly that. On a
    canary the first form, with ``--fleet`` after the command, was refused as
    command syntax (exit 2), so the line is run here through the real parser."""
    import re
    import shlex

    from claudlobby import context
    from claudlobby.__main__ import main
    from claudlobby.command_result import CommandOutput
    from claudlobby.commands import connector_keys

    root, _fleet_dir, _fleet, paths = estate
    monkeypatch.setattr(context, "get_resources", lambda: paths.package)
    asked = []
    monkeypatch.setattr(connector_keys, "dispatch", lambda args: (
        asked.append((args.public_command, args.fleet, args.names)) or CommandOutput({}, lines=("asked",))))
    texts = [n.text for n in _checked(failing=True).report.notices]
    commands = [c for text in texts for c in re.findall(r"`(claudlobby [^`]+)`", text)]
    assert commands == ["claudlobby --fleet t connector keys set ACME_TOKEN"]
    assert main(["--root", str(root), *shlex.split(commands[0])[1:]]) == 0
    assert asked == [("connector.keys.set", "t", ["ACME_TOKEN"])] and "asked" in capsys.readouterr().out


def test_an_unusable_record_says_where_its_message_went(estate, monkeypatch, capsys):
    """When the Plane's record cannot be read, the line says what became of
    the one message listing the failing keys, as the carrier answered: a
    message no carrier took is never reported as sent."""
    from claudlobby import context
    from claudlobby.__main__ import main
    from claudlobby import credential_check

    root, _fleet_dir, _fleet, paths = estate
    monkeypatch.setattr(context, "get_resources", lambda: paths.package)
    monkeypatch.setattr(credential_check, "check_credentials",
                        lambda **kwargs: _checked(failing=True, unusable="plane db unreadable"))
    assert main(["--root", str(root), "--fleet", "t", "host", "credentials", "check"]) == 4
    out = capsys.readouterr().out
    assert ("t: the record of key problems could not be used (plane db unreadable); the message "
            "listing the failing keys: manager failed, telegram unconfigured.") in out
    assert "one message listed" not in out


def test_hourly_job_runs_the_same_check_and_fails_only_when_it_cannot_run(estate, monkeypatch, capsys):
    """``_creds-check-tick FLEET`` is the hourly job: the same check and lines,
    but a failing key is reported by the messages it sends, so the job itself
    fails only when the check could not run."""
    from claudlobby import context
    from claudlobby.__main__ import main
    from claudlobby import credential_check

    root, _fleet_dir, _fleet, paths = estate
    monkeypatch.setattr(context, "get_resources", lambda: paths.package)
    seen = []

    def checked(**kwargs):
        seen.append(kwargs["fleet"])
        return _checked(failing=True)

    monkeypatch.setattr(credential_check, "check_credentials", checked)
    assert main(["--root", str(root), "_creds-check-tick", "t"]) == 0
    assert seen == ["t"]
    assert "rejected         ACME_TOKEN (fleet)" in capsys.readouterr().out

    def unable(**kwargs):
        raise credential_check.CredentialCheckError("fleet bot runtime is redirected")

    monkeypatch.setattr(credential_check, "check_credentials", unable)
    assert main(["--root", str(root), "_creds-check-tick", "t"]) == 4
    assert "fleet bot runtime is redirected" in capsys.readouterr().err
    with pytest.raises(SystemExit) as usage:
        main(["--root", str(root), "_creds-check-tick"])
    assert usage.value.code == 2


def test_public_credential_check_says_when_fleet_yaml_changed_since_activation(
        estate, monkeypatch, capsys):
    """#2515: a run after an edit checks the activated roster and says so, in the JSON
    and in the line its unit writes to the journal; a run with no edit says nothing."""
    from claudlobby import context
    from claudlobby.__main__ import main
    from claudlobby import credential_check

    root, _fleet_dir, _fleet, paths = estate
    monkeypatch.setattr(context, "get_resources", lambda: paths.package)
    for changed in (False, True):
        monkeypatch.setattr(credential_check, "check_credentials", lambda **kwargs:
                            _checked(failing=False, changed=changed))
        assert main(["--root", str(root), "--fleet", "t", "host", "credentials",
                     "check", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["data"]["fleet_source_changed"] is changed
        assert main(["--root", str(root), "--fleet", "t", "host", "credentials",
                     "check"]) == 0
        line = capsys.readouterr().out
        assert ("fleet.yaml has changed since activation" in line) is changed, line
        assert ("activated roster" in line) is changed, line


def test_public_credential_check_names_config_apply_for_an_edit_of_a_published_fleet(
        estate, monkeypatch, capsys):
    """On a Git installation an edit of fleet.yaml goes in with `config apply`, which takes no bot or
    team added or removed by hand, so the line says both."""
    from dataclasses import replace
    from claudlobby import context
    from claudlobby.__main__ import main
    from claudlobby import credential_check

    root, _fleet_dir, _fleet, paths = estate
    monkeypatch.setattr(context, "get_resources", lambda: paths.package)
    monkeypatch.setattr(credential_check, "check_credentials", lambda **kwargs: replace(
        _checked(failing=False, changed=True), source_revision="a" * 40, config_fingerprint="b" * 64))
    assert main(["--root", str(root), "--fleet", "t", "host", "credentials", "check"]) == 0
    line = capsys.readouterr().out
    assert "fleet.yaml differs from current configuration; this run checked the committed roster." in line, line
    assert ("Apply the edit with `claudlobby config apply`. A bot or a team added or removed by hand "
            "is not applied that way.") in line, line
    assert "host update" not in line, line


def test_public_credential_check_names_why_it_stopped_before_probing(estate, monkeypatch, capsys):
    """#2515: a run that stops before probing fails its unit, whose failure alert points
    at the unit's journal. What the CLI writes there names the cause beside the refusal,
    here an activation holding the host."""
    from claudlobby import context
    from claudlobby.__main__ import main
    from claudlobby import credential_check
    from claudlobby.activation_state import ActivationError

    root, _fleet_dir, _fleet, paths = estate
    monkeypatch.setattr(context, "get_resources", lambda: paths.package)

    def held(**kwargs):
        raise ActivationError("host activation is running; no mutation performed")

    monkeypatch.setattr(credential_check, "check_credentials", held)
    assert main(["--root", str(root), "--fleet", "t", "host", "credentials", "check"]) == 4
    assert capsys.readouterr().err.splitlines() == [
        "selected credential scope cannot be verified",
        "host activation is running; no mutation performed"]


class TestTierResolution:
    def test_resolution_reads_every_tier_the_runtime_reads(self, estate):
        """INVERTS `test_visible_tier_follows_the_shipped_resolver`.

        WHY THE OLD ASSERTION WAS WRONG — the claim a reviewer should check,
        rather than whether the new one looks right. It asserted that the label
        is "root" when only root holds a value and "fleet:t" once the fleet does
        — i.e. that exactly ONE tier is consulted and which one flips. The
        runtime consults FOUR and merges them, so that assertion certified a
        narrower reader than the system has. It was not a weak test; it was an
        accurate description of the defect, which is why the suite stayed green
        while `~/.env` credentials were reported "absent from every tier".

        The name carried the premise too: "the shipped resolver" meant
        `Paths.env_file` when it was written, and `Paths.env_file` is the WRITE
        target. Leaving the name would hand the next reader the old framing as
        intent.
        """
        root, fleet_dir, _fleet, paths = estate
        _write_env(Path(os.environ["HOME"]) / ".env", HOST_ONLY="h")
        _write_env(root / ".env", ROOT_ONLY="r")
        _write_env(fleet_dir / ".env", FLEET_ONLY="f")
        _label, values, resolutions = creds.resolved_view(paths)
        assert values["HOST_ONLY"] == "h"
        assert values["ROOT_ONLY"] == "r"
        assert values["FLEET_ONLY"] == "f"
        assert resolutions["HOST_ONLY"].tier == "host"
        assert resolutions["FLEET_ONLY"].tier == "fleet"

    def test_the_most_specific_assignment_decides(self, estate):
        """The half the old one-tier reader could not express at all."""
        root, fleet_dir, _fleet, paths = estate
        _write_env(Path(os.environ["HOME"]) / ".env", A="host")
        _write_env(root / ".env", A="root")
        _write_env(fleet_dir / ".env", A="fleet")
        _label, values, resolutions = creds.resolved_view(paths)
        assert values["A"] == "fleet"
        assert resolutions["A"].shadowed == ("host", "root")

    def test_all_four_tiers_enumerated_not_two(self, estate):
        """INVERTS `test_both_tiers_enumerated_even_though_one_is_read`.

        WHY THE OLD ASSERTION WAS WRONG: it pinned the enumeration to exactly
        `["root", "fleet:t"]`, so a host-tier credential could not appear in the
        inventory even in principle. The equality made it a ceiling, not a
        floor — adding the tier the runtime reads first would have failed it.
        """
        root, fleet_dir, _fleet, paths = estate
        _write_env(Path(os.environ["HOME"]) / ".env", H="0")
        _write_env(root / ".env", A="1")
        _write_env(fleet_dir / ".env", B="2")
        assert [t[0] for t in creds.env_tiers(paths)] == ["host", "root", "fleet:t"]


def _refleet(estate, extra: str):
    """The estate's fleet with `extra` lines added to its one bot."""
    from claudlobby.config import load_fleet

    _root, fleet_dir, _fleet, paths = estate
    (fleet_dir / "fleet.yaml").write_text(FLEET_YAML + extra)
    fleet, _ = load_fleet(fleet_dir / "fleet.yaml")
    return fleet_dir, fleet, paths


class TestAProjectsDeclaredKeyIsDeclared:
    """#2489: a key a project declares in projects.yaml
    (`validation.preview.bypass_env`) is declared by the bots whose
    `scope.repos` reach the project. A stored value for it is not an orphan,
    and a missing one is reported like any other declared key."""

    PROJECTS = dedent("""\
        projects:
          shop:
            title: Shop
            repos: [acme/storefront]
            validation:
              tier: preview
              preview: {source: vercel, bypass_env: SHOP_BYPASS_SECRET}
    """)

    def _estate(self, estate, *, scope: bool = True):
        from claudlobby.config import load_fleet

        _root, fleet_dir, _fleet, paths = estate
        (fleet_dir / "projects.yaml").write_text(self.PROJECTS)
        extra = "      scope: {org: acme, repos: [storefront]}\n" if scope else ""
        (fleet_dir / "fleet.yaml").write_text(FLEET_YAML + extra)
        fleet, _ = load_fleet(fleet_dir / "fleet.yaml")
        assert set(fleet.projects) == {"shop"}
        return fleet_dir, fleet, paths

    def test_a_stored_value_is_not_an_orphan(self, estate):
        fleet_dir, fleet, paths = self._estate(estate)
        _write_env(fleet_dir / ".env", ACME_TOKEN="x", SHOP_BYPASS_SECRET="y")
        rows, scope = creds.reconcile(paths, fleet)
        assert "SHOP_BYPASS_SECRET" not in {f.subject for f in _shape(rows, 2)}
        row = next(f for f in _shape(rows, 1) if f.subject == "SHOP_BYPASS_SECRET")
        assert row.verdict == "OK" and "declared by project:shop" in row.detail, row
        assert scope["declarations"] == 2

    def test_a_missing_value_is_a_shape_1_failure(self, estate):
        fleet_dir, fleet, paths = self._estate(estate)
        _write_env(fleet_dir / ".env", ACME_TOKEN="x")
        rows, _scope = creds.reconcile(paths, fleet)
        row = next(f for f in _shape(rows, 1) if f.subject == "SHOP_BYPASS_SECRET")
        assert row.verdict == "FAIL" and "declared by project:shop" in row.detail, row
        assert "absent from every tier" in row.detail

    def test_the_bots_whose_repos_reach_the_project_declare_it(self, estate):
        """A surface of the one walk (`declared_by_bot`), so env-vars and the
        key check count it for the same bots."""
        _fleet_dir, fleet, paths = self._estate(estate)
        declared, _ = creds.declared_for_fleet(fleet, paths)
        (decl,) = [d for d in declared if d.var == "SHOP_BYPASS_SECRET"]
        assert (decl.source, decl.kind, decl.equipped_by) == ("shop", "project", ["worker"])
        _fleet_dir, fleet, paths = self._estate(estate, scope=False)
        declared, _ = creds.declared_for_fleet(fleet, paths)
        assert "SHOP_BYPASS_SECRET" not in {d.var for d in declared}

    def test_a_value_only_a_bot_outside_the_project_could_use_is_an_orphan(self, estate):
        fleet_dir, fleet, paths = self._estate(estate, scope=False)
        _write_env(fleet_dir / ".env", ACME_TOKEN="x", SHOP_BYPASS_SECRET="y")
        rows, _scope = creds.reconcile(paths, fleet)
        assert "SHOP_BYPASS_SECRET" in {f.subject for f in _shape(rows, 2)}

    def test_a_value_that_is_not_a_variable_name_declares_nothing(self, estate):
        self.PROJECTS = self.PROJECTS.replace("SHOP_BYPASS_SECRET", "'not a name'")
        _fleet_dir, fleet, paths = self._estate(estate)
        declared, _ = creds.declared_for_fleet(fleet, paths)
        assert {d.kind for d in declared} == {"integration"}


class TestWhatTheGitRoutingReadsIsDeclared:
    """#2968, #2969: a bot's `github_app:` and `git_credentials` declare what its
    composed git config reads, and its `telegram.token_env` the variable its
    Telegram channel reads, through the walk the daily check reads. Before,
    this door declared none of them, so a stored push token or Telegram token
    read as a value no bot declares, and a missing App variable went
    unreported."""

    def test_a_push_token_is_declared_by_its_org(self, estate):
        fleet_dir, fleet, paths = _refleet(
            estate, "      git_credentials: {Acme-Org: ACMEORG_PUSH_TOKEN}\n")
        _write_env(fleet_dir / ".env", ACME_TOKEN="x", ACMEORG_PUSH_TOKEN="y")
        rows, scope = creds.reconcile(paths, fleet)
        assert "ACMEORG_PUSH_TOKEN" not in {f.subject for f in _shape(rows, 2)}
        row = next(f for f in _shape(rows, 1) if f.subject == "ACMEORG_PUSH_TOKEN")
        assert row.verdict == "OK" and "declared by git_credentials:Acme-Org" in row.detail, row
        assert scope["declarations"] == 2

    def test_a_telegram_token_variable_is_declared_by_its_bot(self, estate):
        fleet_dir, fleet, paths = _refleet(
            estate, "      telegram: {handle: w_bot, token_env: WORKER_TG_TOKEN}\n")
        _write_env(fleet_dir / ".env", ACME_TOKEN="x", WORKER_TG_TOKEN="y")
        rows, scope = creds.reconcile(paths, fleet)
        assert "WORKER_TG_TOKEN" not in {f.subject for f in _shape(rows, 2)}
        row = next(f for f in _shape(rows, 1) if f.subject == "WORKER_TG_TOKEN")
        assert row.verdict == "OK" and "declared by telegram:worker" in row.detail, row
        assert scope["declarations"] == 2

    def test_an_app_routed_bot_declares_the_apps_variables(self, estate):
        fleet_dir, fleet, paths = _refleet(estate, "      github_app: {enabled: true}\n")
        _write_env(fleet_dir / ".env", ACME_TOKEN="x", GITHUB_APP_ID="1")
        rows, scope = creds.reconcile(paths, fleet)
        assert "GITHUB_APP_ID" not in {f.subject for f in _shape(rows, 2)}
        shape1 = {f.subject: f for f in _shape(rows, 1)}
        assert shape1["GITHUB_APP_ID"].verdict == "OK"
        assert shape1["GITHUB_APP_INSTALLATION_ID"].verdict == "FAIL"
        assert "declared by mcp:github-app" in shape1["GITHUB_APP_INSTALLATION_ID"].detail
        assert "github-app" not in scope["mcp_equipped"], "no bot is equipped with the App fragment"

    @pytest.mark.parametrize("listed,equipped", [("integrations: [acme, github-app]", []), ("mcp: [github-app]", ["github-app"])])
    def test_a_bot_with_the_apps_guide_alone_is_not_equipped_with_its_server(self, estate, listed, equipped):
        _root, fleet_dir, _fleet, _paths = estate
        (fleet_dir / "fleet.yaml").write_text(
            FLEET_YAML.replace("integrations: [acme]", listed) + "      github_app: {enabled: true}\n")
        from claudlobby.config import load_fleet
        fleet, _ = load_fleet(fleet_dir / "fleet.yaml")
        assert creds.reconcile(estate[3], fleet)[1]["mcp_equipped"] == equipped

    def test_a_bot_whose_declarations_cannot_be_read_refuses_the_reconcile(
        self, estate, monkeypatch, capsys
    ):
        from claudlobby import context
        from claudlobby.__main__ import main

        root, _fleet_dir, _fleet, paths = estate
        monkeypatch.setattr(context, "get_resources", lambda: paths.package)

        def unreadable(bot, paths, **_):
            raise ValueError("a fragment that cannot be read")

        monkeypatch.setattr("claudlobby.mcp_resolve.required_vars", unreadable)
        assert main(["--root", str(root), "--fleet", "t", "host", "credentials",
                     "reconcile", "--json"]) == 6
        result = json.loads(capsys.readouterr().out)
        assert result["ok"] is False and result["error"]["code"] == "unavailable"
        assert result["error"]["message"] == (
            "the credentials bot worker declares cannot be read: a fragment that cannot be read")


def _with_tool(estate, extra: str = "", *, name: str = "bank", env: str = "[BANK_ACCESS_KEY]", secret: bool = True):
    """The estate's fleet, whose bot has a tool that lists `env` in its tool.yaml, and a connector that says whether
    its own value is a key: the key check takes only those that are."""
    (estate[1] / "library/integrations/acme.md").write_text(INTEGRATION.replace(
        "    default_tier: fleet\n", f"    default_tier: fleet\n    secret: {str(secret).lower()}\n"))
    folder = estate[1] / "library/tools" / name
    folder.mkdir(parents=True)
    (folder / "tool.yaml").write_text(f"type: script\nenv: {env}\n")
    (folder / f"{name}.py.j2").write_text("print(1)\n")
    return _refleet(estate, f"      tools: [{name}]\n{extra}")


class TestAToolsKeysAreDeclared:
    """#3401: what a bot's tool lists under `env:` in its tool.yaml is a key that bot needs, through the one walk.
    Before, a key that only a tool reads had no bot, so a stored one read as an orphan and a missing one as fine."""

    def test_a_tools_key_is_declared_by_the_bots_that_have_the_tool(self, estate):
        fleet_dir, fleet, paths = _with_tool(
            estate, "    idle:\n      expertise: [software-engineering]\n", env="[BANK_ACCESS_KEY, 'not a name', 7]")
        declared, _ = creds.declared_for_fleet(fleet, paths)
        assert [(d.var, d.source, d.kind, d.equipped_by) for d in declared if d.kind == "tool"] == [
            ("BANK_ACCESS_KEY", "bank", "tool", ["worker"])]
        rows, _scope = creds.reconcile(paths, fleet)
        row = next(f for f in _shape(rows, 1) if f.subject == "BANK_ACCESS_KEY")
        assert row.verdict == "FAIL" and "declared by tool:bank; absent from every tier" in row.detail, row
        _write_env(fleet_dir / ".env", ACME_TOKEN="x", BANK_ACCESS_KEY="y")
        rows, _scope = creds.reconcile(paths, fleet)
        assert not _shape(rows, 2)
        row = next(f for f in _shape(rows, 1) if f.subject == "BANK_ACCESS_KEY")
        assert row.verdict == "OK" and "declared by tool:bank" in row.detail, row

    def test_a_tool_that_reads_a_connectors_value_adds_a_need_and_no_other_meaning(self, estate):
        """It can even have the connector's name. The list says nothing about which one is a key."""
        _fleet_dir, fleet, paths = _with_tool(estate, name="acme", env="[ACME_TOKEN, ACME_KEY]", secret=False)
        declared, _ = creds.declared_for_fleet(fleet, paths)
        assert {(d.var, d.kind) for d in declared} == {
            ("ACME_TOKEN", "integration"), ("ACME_TOKEN", "tool"), ("ACME_KEY", "tool")}
        needs = creds.declared_by_bot("worker", fleet.bots["worker"], paths, projects={})
        assert {(need.origin, need.name): need.secret for need in needs} == {
            ("integration/acme", "ACME_TOKEN"): False, ("tool/acme", "ACME_TOKEN"): False, ("tool/acme", "ACME_KEY"): True}

    def test_one_name_that_is_no_list_is_a_list_of_one(self, estate):
        _fleet_dir, fleet, paths = _with_tool(estate, env="BANK_ACCESS_KEY")
        needs = creds.declared_by_bot("worker", fleet.bots["worker"], paths, projects={})
        assert [need.name for need in needs] == ["ACME_TOKEN", "BANK_ACCESS_KEY"] and not needs.unread

    def test_what_every_bot_is_given_is_no_key_to_set_when_a_tool_reads_it(self, estate, monkeypatch):
        """Its `bot.conf`, its launch or its Telegram channel gives it, so nothing calls it missing. Only a bot that
        has the channel needs that token, and the channel asks for it."""
        from claudlobby import connector_changes, doctor, key_checks
        from claudlobby.command_result import CommandFailure

        names = ("BOT_DIR", "FLEET_NAME", "FLEET_ROOT", "HOME", "CLAUDRON_VAULT_PATH", "TELEGRAM_BOT_TOKEN",
                 "TELEGRAM_GROUP_CHAT_ID")
        fleet_dir, fleet, paths = _with_tool(estate, "      channels: []\n", env=f"[{', '.join(names)}, BANK_ACCESS_KEY]")
        _write_env(fleet_dir / ".env", ACME_TOKEN="x", BANK_ACCESS_KEY="y")
        keys = {"ACME_TOKEN", "BANK_ACCESS_KEY"}
        read = creds.declared_and_resolved(fleet, paths)
        assert {need.name for need in read["worker"][0]} == keys
        assert {target.key for target in key_checks.plan_fleet(paths, fleet, gh=None, declared=read).targets} == keys
        report = doctor.DoctorReport()
        doctor.check_env_vars(fleet, paths, report, doctor._Declared(read))
        assert [(rung.status, rung.detail) for rung in report.checks] == [("pass", "2 contracted vars present for 1 bot(s)")]
        assert {row.subject: row.verdict for row in creds.reconcile(paths, fleet)[0] if row.shape < 3} == dict.fromkeys(keys, "OK")
        monkeypatch.setattr(connector_changes, "resolve_operation_scope",
                            lambda **_k: (SimpleNamespace(paths=paths, fleet=fleet), None))
        for name in names:
            with pytest.raises(CommandFailure) as refused:
                connector_changes.begin_set(root=paths.root, fleet="t", names=[name])
            assert refused.value.error.code == ("not_found" if name == "TELEGRAM_BOT_TOKEN" else "invalid_argument")

    @pytest.mark.parametrize("manifest, why", [
        (None, "missing tool.yaml manifest"),
        ("type: script\nenv: [hushword\n", "tool.yaml, line 3, cannot be read (ParserError)"),
        ("type: script\nenv: {BANK_ACCESS_KEY: hushword}\n", "env: is not a list of names")])
    def test_a_tool_that_cannot_be_read_is_named_and_every_other_key_goes_on(self, estate, monkeypatch, manifest, why):
        """Which keys it reads is not known, so only the command that has to know who uses a key refuses."""
        from claudlobby import connector_changes, doctor, key_checks

        fleet_dir, fleet, paths = _with_tool(estate, "      channels: []\n    idle:\n      integrations: [acme]\n"
                                                     "      expertise: [x]\n      channels: []\n")
        _write_env(fleet_dir / ".env", ACME_TOKEN="x", BANK_ACCESS_KEY="y")
        path = fleet_dir / "library/tools/bank/tool.yaml"
        path.unlink() if manifest is None else path.write_text(manifest)

        read = creds.declared_and_resolved(fleet, paths)
        rows = key_checks.plan_fleet(paths, fleet, gh=None, declared=read).run().results
        assert [(row.bot, row.key, row.where, row.result, row.checked) for row in rows] == [
            ("idle", "ACME_TOKEN", "fleet", "unknown", False), ("worker", "ACME_TOKEN", "fleet", "unknown", False),
            ("worker", "tool bank", "tool.yaml", "unknown", True)]
        report = doctor.DoctorReport()
        doctor.check_env_vars(fleet, paths, report, doctor._Declared(read))
        (rung,) = report.checks
        assert rung.status == "warn" and rung.detail.startswith("1 contracted vars present for 2 bot(s); 1 tool(s) that")
        assert "(for worker)" in rung.detail
        found, _scope = creds.reconcile(paths, fleet)
        # A key that only it may read is no orphan that anybody can be told of.
        assert {(row.shape, row.subject): row.verdict for row in found if row.shape < 3} == {
            (1, "tool bank"): "UNKNOWN", (1, "ACME_TOKEN"): "OK", (2, "BANK_ACCESS_KEY"): "UNKNOWN"}
        assert not creds.exits_nonzero(found)
        monkeypatch.setattr(connector_changes, "resolve_operation_scope",
                            lambda **_k: (SimpleNamespace(paths=paths, fleet=fleet), None))
        with pytest.raises(creds.DeclarationsUnreadable, match="bot worker declares cannot be read: tool 'bank'") as refused:
            connector_changes.begin_set(root=paths.root, fleet="t", names=["ACME_TOKEN"])
        for text in (rows[-1].detail, rung.detail, found[0].detail, str(refused.value)):
            assert "tool 'bank'" in text and why in text and "hushword" not in text


class TestWhatABotGetsOutsideTheFleetsOwnLevels:
    """#3401: a key that a bot has in its own `.env`, by `env:` or `secret_files:` in fleet.yaml, or, for its Telegram
    token, in its channel's folder, is one it gets. The reconcile, doctor and the key check all say so, and each
    still says when a bot gets one nowhere."""

    NAMES = ("ACME_TOKEN", "BANK_ACCESS_KEY", "WORKER_TG_TOKEN")  # a connector's, a tool's, and the bot's Telegram token
    TELEGRAM = "      channels: [telegram]\n      telegram: {handle: w_bot, token_env: WORKER_TG_TOKEN}\n"

    @pytest.mark.parametrize("place, where", [
        ("its own .env", "bot worker"), ("env", "env: of worker in fleet.yaml"),
        ("secret_files", "secret_files: of worker, or of defaults:, in fleet.yaml"), ("channel", "the channel of worker"),
        ("env, empty", None), ("nowhere", None)])
    def test_a_key_is_missing_only_for_a_bot_that_gets_it_nowhere(self, estate, place, where):
        from claudlobby import doctor, key_checks

        given = {"env": "made-up-{}", "env, empty": "", "secret_files": "secrets/{}"}.get(place)
        part = "secret_files" if place == "secret_files" else "env"
        lines = [] if given is None else [f"      {part}:\n", *(f"        {name}: '{given.format(name.lower())}'\n"
                                                                for name in self.NAMES)]
        _fleet_dir, fleet, paths = _with_tool(estate, self.TELEGRAM + "".join(lines))
        bot_dir, channel = paths.bot_runtime("worker"), Path(os.environ["HOME"]) / ".claude/channels/telegram-w_bot"
        for folder in (bot_dir, channel):
            folder.mkdir(parents=True)
        if place == "its own .env":
            _write_env(bot_dir / ".env", **{name: f"made-up-{at}" for at, name in enumerate(self.NAMES)})
        if place == "channel":
            _write_env(channel / ".env", TELEGRAM_BOT_TOKEN="made-up-token")
        gets = set(self.NAMES if place != "channel" else self.NAMES[2:]) if where else set()

        rows, _scope = creds.reconcile(paths, fleet)
        said = {row.subject: row for row in _shape(rows, 1)}
        assert {name for name in self.NAMES if said[name].verdict == "OK"} == gets
        for name in self.NAMES:
            assert (where in said[name].detail if name in gets else
                    "absent from every tier" in said[name].detail and said[name].detail.endswith("found for worker"))

        read = creds.declared_and_resolved(fleet, paths)
        report = doctor.DoctorReport()
        doctor.check_env_vars(fleet, paths, report, doctor._Declared(read))
        (rung,) = report.checks
        assert rung.status == ("pass" if len(gets) == 3 else "fail")
        without = rung.detail.partition("token(s) read from")[0]
        for name in self.NAMES:
            assert (f"{name} (" in without) == (name not in gets)
        assert ("set empty under env: of worker in fleet.yaml" in rung.detail) == (place == "env, empty")

        targets = key_checks.plan_fleet(paths, fleet, gh=None, declared=read).targets
        missing = {t.key for t in targets if t.answer and t.answer.result == "missing"}
        assert missing == set(self.NAMES) - gets
        if place != "channel":
            assert {t.level for t in targets} == {{"its own .env": "bot", "nowhere": "", "env, empty": "env"}.get(place, place)}
        for text in (repr(rows), rung.detail, repr([t.answer for t in targets])):
            assert "made-up" not in text and "secrets/" not in text

    def test_the_bots_that_get_a_key_nowhere_are_named(self, estate):
        _fleet_dir, fleet, paths = _refleet(
            estate, "      env: {ACME_TOKEN: made-up}\n    second:\n      integrations: [acme]\n      expertise: [x]\n")
        rows, _scope = creds.reconcile(paths, fleet)
        row = next(f for f in _shape(rows, 1) if f.subject == "ACME_TOKEN")
        assert row.verdict == "FAIL" and row.detail.endswith("none of its own was found for second"), row

    def test_the_values_are_those_a_shell_gets_from_the_composed_bot_conf(self, estate):
        """The composer decides what wins and how a value is written, so its file is asked, by the shell that reads it."""
        import subprocess

        from claudlobby import env_tiers
        from claudlobby.composer import compose_bot_conf

        texts = {"ONE": "it's \"$HOME\" `id` #1 ", "TWO": "${FLEET_ROOT}/keys/two", "THREE": "$BOT_DIR/three", "FOUR": "",
                 "FIVE": "$OTHER/five", "SIX": "both", "SEVEN": "${CLAUDLOBBY_ROOT}"}
        extra = "".join(f"        {name}: {json.dumps(text)}\n" for name, text in texts.items())
        _fleet_dir, fleet, paths = _refleet(
            estate, f"      env:\n        EIGHT: '8'\n{extra}      secret_files: {{SIX: keys/six, NINE: keys/nine}}\n")
        names = [*texts, "EIGHT", "NINE"]
        conf = estate[0] / "bot.conf"
        conf.write_text(compose_bot_conf(fleet.bots["worker"], fleet, paths))
        levels = {name: env_tiers.Resolution(name, "from a level", "bot", None, (("bot", True),)) for name in (*names, "TEN")}
        shell = subprocess.run(["bash", "-c", f"set -a; . '{conf}'; env -0"], capture_output=True, text=True, check=True,
                               env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "TEN": "from a level"}).stdout
        gets = dict(one.split("=", 1) for one in shell.split("\0") if "=" in one)
        found = env_tiers.with_fleet_yaml(levels, "worker", fleet.bots["worker"], paths)
        assert {name: found[name].value for name in (*names, "TEN")} == {name: gets[name] for name in (*names, "TEN")}
        assert {name: found[name].tier for name in ("ONE", "SIX", "NINE", "TEN")} == {
            "ONE": "env", "SIX": "secret_files", "NINE": "secret_files", "TEN": "bot"}
        assert found["SIX"].assigned_by == ("bot", "env", "secret_files") and found.levels is levels
