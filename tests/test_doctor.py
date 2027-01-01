"""Tests for claudlobby host doctor — pre-flight fleet health diagnostic."""

from __future__ import annotations

from tests.plane_setup import initialize_plane

import json
import os
import re
import shlex
import subprocess
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from textwrap import dedent

import pytest

import claudlobby.doctor as doctor_module
from claudlobby.claudron_compat import COMPAT_FLOOR, VaultMigrationState
from claudlobby.config import load_fleet
from claudlobby.doctor import (
    DoctorReport,
    check_claudron,
    check_env_vars,
    check_ignition,
    check_mcp_configs,
    check_npx_cache,
    check_services,
    format_report,
    run_doctor,
)
from tests.package_fixtures import source_package
from tests.fixtures.current_runtime import current_runtime  # noqa: F401
from tests.fixtures.fake_provider import fake  # noqa: F401 - the local fake provider
from claudlobby.paths import Paths

REPO = Path(__file__).resolve().parent.parent


def test_generated_host_doctor_only_checks_its_fleet(current_runtime, monkeypatch):
    from types import SimpleNamespace
    from claudlobby import doctor
    from claudlobby.commands import host_doctor
    from claudlobby.paths import load_lib_module
    from claudlobby.active_config import read_current_config
    import shutil

    root, installation, rendered, host = current_runtime
    own = root / "local" / "own"
    own.mkdir(parents=True)
    (own / "fleet.yaml").write_text(
        "fleet:\n  name: own\n  manager: worker\n  bots:\n    worker:\n      expertise: [software-engineering]\n")
    # The fixture's first publication is complete; prepare the next one in its
    # existing private render slot rather than replacing a pending render.
    shutil.rmtree(rendered.directory)
    fixture = load_lib_module(REPO / "harness", "compose.py")
    fixture.publish_fixture(installation, "own")
    snapshot = read_current_config(root, installation=installation,
                                   revision=host.package.source_revision)
    assert set(snapshot["fleets"]) == {"example", "own"}
    monkeypatch.setenv("FLEET_NAME", "own")
    checked = []
    monkeypatch.setattr(doctor, "run_doctor", lambda fleet, paths, **_:
                        checked.append(fleet.name) or DoctorReport())
    args = SimpleNamespace(root=root, fleet=None, seed=False, markdown=False,
                           switches=False, delivery=False, live=False)
    result = host_doctor.dispatch(args)
    assert checked == ["own"]
    assert [row["fleet"] for row in result.data["fleets"]] == ["own"]


@pytest.fixture
def doctor_fleet(tmp_path: Path) -> tuple[Path, "FleetConfig", Paths]:
    """Minimal fleet layout for doctor tests."""
    root = tmp_path / "claudlobby"
    root.mkdir()

    (root / "fleet.yaml").write_text(
        dedent("""\
        fleet:
          manager: worker
          name: test-fleet
          service_prefix: com.test
          bots:
            worker:
              expertise: [eng]
              mcp: [github]
              telegram:
                handle: w_bot
    """)
    )

    for kind in (
        "expertise",
        "mcp",
        "integrations",
        "guardrails",
        "protocols",
        "skills",
        "resources",
        "lessons",
    ):
        (root / "library" / kind).mkdir(parents=True)

    (root / "library" / "expertise" / "eng.md").write_text("# Eng\n\nBuild.\n")
    (root / "library" / "mcp" / "github.json").write_text(
        json.dumps(
            {
                "github": {"command": "gh", "args": ["mcp"]},
                "_env_contract": {
                    # `secret` required on every entry since #1214 Phase 1.
                    "GITHUB_PAT": {
                        "description": "GitHub PAT",
                        "default_tier": "fleet",
                        "secret": True,
                    },
                },
            }
        )
    )

    (root / "templates").mkdir()
    (root / "templates" / "claude.md.j2").write_text("# {{ bot.name }}\n")
    (root / "runtime" / "bots").mkdir(parents=True)
    (root / "lib").mkdir()

    paths = Paths(root=root, fleet_dir=root, package=source_package())
    fleet, _md = load_fleet(root / "fleet.yaml")
    return root, fleet, paths


class TestCheckEnvVars:
    """Each declared key resolved through the four `.env` levels a bot's
    session reads, missing and empty keys reported in one run (#1661, #1662).
    The real resolver, `env-tiers.sh`, reads them; HOME is a fixture's, so the
    host level is never the developer's own."""

    @staticmethod
    def _home(tmp_path: Path, monkeypatch) -> Path:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        return home

    @staticmethod
    def _run(fleet, paths):
        report = DoctorReport()
        check_env_vars(fleet, paths, report)
        (row,) = report.checks
        return row

    @staticmethod
    def _declare_acme(root: Path):
        """A second MCP fragment, so the worker needs two keys."""
        (root / "library" / "mcp" / "acme.json").write_text(json.dumps({
            "acme": {"command": "acme-mcp", "args": []},
            "_env_contract": {"ACME_TOKEN": {"description": "Acme token",
                                             "default_tier": "fleet", "secret": True}}}))
        text = (root / "fleet.yaml").read_text().replace("mcp: [github]", "mcp: [github, acme]")
        (root / "fleet.yaml").write_text(text)
        fleet, _md = load_fleet(root / "fleet.yaml")
        return fleet

    def test_a_key_at_the_computer_wide_level_reads_as_present(self, doctor_fleet, tmp_path,
                                                               monkeypatch):
        _, fleet, paths = doctor_fleet
        home = self._home(tmp_path, monkeypatch)
        (home / ".env").write_text("export GITHUB_PAT=ghp_xxxxxxxxxxxxxxxxxxxx\n")
        monkeypatch.delenv("GITHUB_PAT", raising=False)
        row = self._run(fleet, paths)
        assert (row.status, row.detail) == ("pass", "1 contracted vars present for 1 bot(s)")

    def test_one_missing_and_one_empty_key_are_both_reported(self, doctor_fleet, tmp_path,
                                                             monkeypatch):
        root, _, paths = doctor_fleet
        fleet = self._declare_acme(root)
        self._home(tmp_path, monkeypatch)
        monkeypatch.delenv("GITHUB_PAT", raising=False)
        monkeypatch.delenv("ACME_TOKEN", raising=False)
        bot_dir = paths.bot_runtime("worker")
        bot_dir.mkdir(parents=True, exist_ok=True)
        (bot_dir / ".env").write_text("export ACME_TOKEN=\n")
        row = self._run(fleet, paths)
        assert row.status == "fail"
        assert row.detail == (
            "1 missing: GITHUB_PAT (mcp/github) (for worker); "
            "1 empty: ACME_TOKEN (mcp/acme, set empty at the bot worker level) (for worker)")

    def test_an_empty_key_fails_as_a_missing_one_does(self, doctor_fleet, tmp_path, monkeypatch):
        """The bot runs without an empty key as without a missing one, which
        is how the key check reads it too (`credentials.unset`)."""
        root, _, paths = doctor_fleet
        fleet = self._declare_acme(root)
        home = self._home(tmp_path, monkeypatch)
        (home / ".env").write_text("export GITHUB_PAT=ghp_xxxxxxxxxxxxxxxxxxxx\nexport ACME_TOKEN=\n")
        row = self._run(fleet, paths)
        assert row.status == "fail"
        assert row.detail == "1 empty: ACME_TOKEN (mcp/acme, set empty at the host level) (for worker)"

    def test_a_value_only_in_the_shell_is_missing_and_says_where_it_is(self, doctor_fleet,
                                                                       tmp_path, monkeypatch):
        """No bot reads the operator's shell, so the key is missing; the line
        says the shell has it, since that is what confuses people."""
        _, fleet, paths = doctor_fleet
        self._home(tmp_path, monkeypatch)
        monkeypatch.setenv("GITHUB_PAT", "ghp_xxxxxxxxxxxxxxxxxxxx")
        row = self._run(fleet, paths)
        assert row.status == "fail"
        assert "GITHUB_PAT (mcp/github, set only in your shell)" in row.detail
        assert "ghp_" not in row.detail

    def test_a_token_env_token_only_the_channels_env_holds_is_present(self, doctor_fleet,
                                                                      tmp_path, monkeypatch):
        """No level sets the `token_env` variable, but the channel's own .env
        holds a token: the channel runs with it and the key check tests it
        (`key_checks.channel_token`), so this rung agrees and names the
        source, never the value. Without that file it is missing; a file
        that cannot be read says so."""
        root, _, paths = doctor_fleet
        text = (root / "fleet.yaml").read_text().replace(
            "handle: w_bot\n", "handle: w_bot\n        token_env: WORKER_TG_TOKEN\n")
        (root / "fleet.yaml").write_text(text)
        fleet, _md = load_fleet(root / "fleet.yaml")
        home = self._home(tmp_path, monkeypatch)
        (home / ".env").write_text("export GITHUB_PAT=ghp_xxxxxxxxxxxxxxxxxxxx\n")
        monkeypatch.delenv("WORKER_TG_TOKEN", raising=False)
        channel = home / ".claude" / "channels" / "telegram-w_bot"

        row = self._run(fleet, paths)
        assert (row.status, row.detail) == (
            "fail", "1 missing: WORKER_TG_TOKEN (telegram/worker) (for worker)")

        channel.mkdir(parents=True)
        (channel / ".env").write_bytes(b"\xff\xfe not text")  # it cannot be read as text
        row = self._run(fleet, paths)
        assert (row.status, row.detail) == (
            "fail", "1 missing: WORKER_TG_TOKEN (telegram/worker, its channel's .env cannot be read) "
                    "(for worker)")

        (channel / ".env").write_text("TELEGRAM_BOT_TOKEN=8888888:AAAAAAAAAAAAAAAAAAAA\n")
        row = self._run(fleet, paths)
        assert (row.status, row.detail) == (
            "pass", "2 contracted vars present for 1 bot(s); 1 token(s) read from the channel's "
                    "own .env: WORKER_TG_TOKEN (for worker)")
        assert "8888888" not in row.detail and "AAAA" not in row.detail

    def test_levels_that_cannot_be_read_warn_and_never_read_as_missing(self, doctor_fleet,
                                                                       monkeypatch):
        from claudlobby.env_tiers import ResolverUnavailable

        _, fleet, paths = doctor_fleet

        def unavailable(*args, **kwargs):
            raise ResolverUnavailable("env-tiers.sh exited 1")

        monkeypatch.setattr("claudlobby.env_tiers.resolve", unavailable)
        row = self._run(fleet, paths)
        assert row.status == "warn"
        assert row.detail == ("the .env levels cannot be read, so no key was read: "
                              "env-tiers.sh exited 1")


class TestCheckEnvModes:
    """Each `.env` the fleet's bots read as they start is for its owner only.
    The real resolver, `env-tiers.sh`, names the host, root and fleet levels;
    HOME is a fixture's, so the host level is never the developer's own."""

    @staticmethod
    def _env(path: Path, mode: int) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        path.chmod(mode)
        return path

    @staticmethod
    def _run(fleet, paths):
        report = DoctorReport()
        doctor_module.check_env_modes(fleet, paths, report)
        (row,) = report.checks
        return row

    @pytest.fixture
    def levels(self, doctor_fleet, tmp_path, monkeypatch):
        """The fleet in a folder of its own, and the `.env` path of each level."""
        root, fleet, _ = doctor_fleet
        home = TestCheckEnvVars._home(tmp_path, monkeypatch)
        paths = Paths(root=root, fleet_dir=root / "local" / "test-fleet", package=source_package())
        files = [home / ".env", root / ".env", paths.fleet_dir / ".env",
                 paths.bot_runtime("worker") / ".env"]
        return fleet, paths, files

    @pytest.mark.parametrize("level,mode", [(0, 0o644), (1, 0o640), (2, 0o604), (3, 0o660)],
                             ids=["host", "root", "fleet", "bot"])
    def test_a_file_that_group_or_others_can_use_is_named(self, levels, level, mode):
        fleet, paths, files = levels
        for file in files:
            self._env(file, 0o600)
        files[level].chmod(mode)
        row = self._run(fleet, paths)
        assert (row.status, row.detail) == (
            "warn", f"1 of 4 .env file(s) not for the owner only: {files[level]} "
                    f"(mode {mode:04o}); run `chmod 600` on each")

    def test_files_for_their_owner_only_pass(self, levels):
        fleet, paths, files = levels
        row = self._run(fleet, paths)
        assert (row.status, row.detail) == ("pass", "no .env file to check")
        self._env(files[1], 0o600)
        self._env(files[2], 0o400)
        row = self._run(fleet, paths)
        assert (row.status, row.detail) == ("pass", "2 .env file(s), each for its owner only")

    def test_a_folder_called_env_is_not_a_file_a_start_reads(self, levels):
        fleet, paths, files = levels
        for file in files[:3]:
            self._env(file, 0o600)
        files[3].mkdir(parents=True)  # a Python environment, say
        files[3].chmod(0o755)
        row = self._run(fleet, paths)
        assert (row.status, row.detail) == ("pass", "3 .env file(s), each for its owner only")

    @pytest.mark.skipif(os.geteuid() == 0, reason="root searches a directory without its search bit")
    def test_a_file_that_cannot_be_looked_at_is_said(self, levels):
        fleet, paths, files = levels
        self._env(files[3], 0o600)
        files[3].parent.chmod(0)
        try:
            row = self._run(fleet, paths)
        finally:
            files[3].parent.chmod(0o700)
        assert (row.status, row.detail) == (
            "warn", f"1 .env file(s) could not be checked: {files[3]} (Permission denied)")

    def test_levels_that_cannot_be_read_warn_and_check_nothing(self, levels, monkeypatch):
        from claudlobby.env_tiers import ResolverUnavailable

        fleet, paths, _ = levels

        def unavailable(*args, **kwargs):
            raise ResolverUnavailable("env-tiers.sh exited 1")

        monkeypatch.setattr("claudlobby.env_tiers.read_tiers", unavailable)
        row = self._run(fleet, paths)
        assert (row.status, row.detail) == (
            "warn", "the .env levels cannot be read, so no file mode was checked: "
                    "env-tiers.sh exited 1")


class TestCheckJq:
    """The hooks need jq 1.6 or newer, so an older one on the PATH that a bot's start builds is named."""

    @staticmethod
    def _rows(tmp_path, monkeypatch, *, says: str | None, callers: str | None = None):
        """The check's rows with `says`, a stand-in jq's answer, on the bots' PATH, and `callers` first
        on the caller's."""
        for name, answer in (("bots-bin", says), ("callers-bin", callers)):
            (tmp_path / name).mkdir()
            if answer is not None:
                (tmp_path / name / "jq").write_text(f"#!/bin/sh\necho '{answer}'\n")
                (tmp_path / name / "jq").chmod(0o755)
        bots = tmp_path / "bots-bin"
        monkeypatch.setattr("claudlobby.composer._scheduler_tool_path", lambda paths=None: str(bots))
        monkeypatch.setenv("PATH", f"{tmp_path / 'callers-bin'}{os.pathsep}{bots}")
        report = DoctorReport()
        doctor_module.check_jq(None, report)
        return [(row.name, row.status, row.detail) for row in report.checks], bots / "jq"

    @pytest.mark.parametrize("says,version", [("jq-1.5", "1.5"), ("jq-1.5-1-a5b5cbe", "1.5")])
    def test_an_older_jq_is_named(self, tmp_path, monkeypatch, says, version):
        rows, jq = self._rows(tmp_path, monkeypatch, says=says)
        assert rows == [("jq", "warn", f"jq {version} at {jq}: the hooks need jq 1.6 or newer")]

    @pytest.mark.parametrize("says,version", [("jq-1.6", "1.6"), ("jq-1.7.1-apple", "1.7"),
                                              ("jq-1.10", "1.10")])
    def test_a_new_enough_jq_passes(self, tmp_path, monkeypatch, says, version):
        rows, jq = self._rows(tmp_path, monkeypatch, says=says)
        assert rows == [("jq", "pass", f"jq {version} at {jq}")]

    def test_a_version_it_cannot_read_is_said(self, tmp_path, monkeypatch):
        rows, jq = self._rows(tmp_path, monkeypatch, says="not a version")
        assert rows == [("jq", "warn", f"the version of {jq} could not be read; "
                                       "the hooks need jq 1.6 or newer")]

    def test_a_newer_jq_on_the_callers_path_hides_none_of_the_bots(self, tmp_path, monkeypatch):
        rows, jq = self._rows(tmp_path, monkeypatch, says="jq-1.5", callers="jq-1.7.1")
        assert rows == [("jq", "warn", f"jq 1.5 at {jq}: the hooks need jq 1.6 or newer")]

    def test_no_jq_on_the_bots_path_adds_no_line(self, tmp_path, monkeypatch):
        rows, _ = self._rows(tmp_path, monkeypatch, says=None, callers="jq-1.7.1")
        assert rows == []

    def test_the_whole_run_has_the_line(self, doctor_fleet, tmp_path, monkeypatch):
        _, fleet, paths = doctor_fleet
        TestCheckEnvVars._home(tmp_path, monkeypatch)
        monkeypatch.delenv("FLEET_NAME", raising=False)
        TestCheckClaudron._stub_cli(tmp_path, monkeypatch, body="#!/bin/sh\nexit 0\n")
        jq = tmp_path / "bin" / "jq"
        jq.write_text("#!/bin/sh\necho jq-1.5\n")
        jq.chmod(0o755)
        monkeypatch.setattr("claudlobby.composer._scheduler_tool_path",
                            lambda paths=None: f"{tmp_path / 'bin'}{os.pathsep}/usr/bin{os.pathsep}/bin")
        report = run_doctor(fleet, paths)
        assert ("jq", "warn") in [(row.name, row.status) for row in report.checks]


class TestCheckMcpConfigs:
    def test_pass_when_fragments_exist(self, doctor_fleet):
        _, fleet, paths = doctor_fleet
        report = DoctorReport()
        check_mcp_configs(fleet, paths, report)
        assert report.checks[0].status == "pass"

    def test_fail_when_fragment_missing(self, doctor_fleet):
        root, fleet, paths = doctor_fleet
        empty_base = root.parent / "package" / "library"
        empty_base.mkdir(parents=True)
        paths = replace(paths, package=replace(source_package(), library=empty_base))
        (root / "library" / "mcp" / "github.json").unlink()
        report = DoctorReport()
        check_mcp_configs(fleet, paths, report)
        assert report.checks[0].status == "fail"
        assert "github" in report.checks[0].detail


class TestCheckServices:
    @pytest.mark.parametrize("platform_name", ["Linux", "Darwin"])
    @pytest.mark.parametrize("enrolled,live,expected", [(True, True, "pass"), (True, False, "fail"), (False, True, "warn")])
    def test_service_enrollment_and_live_session(self, doctor_fleet, monkeypatch, platform_name, enrolled, live, expected):
        from claudlobby.standalone.supervision_inventory import Adapter
        from claudlobby.standalone.supervisor_systemd import Systemd
        from claudlobby.standalone.supervisor_launchd import Launchd

        root, fleet, paths = doctor_fleet
        name = f"{fleet.service_prefix}.worker"
        monkeypatch.delenv("FLEET_NAME", raising=False)
        monkeypatch.setenv("HOME", str(root))
        monkeypatch.setattr("platform.system", lambda: platform_name)
        monkeypatch.setattr("claudlobby.standalone.supervisor.select", Systemd if platform_name == "Linux" else Launchd)
        if platform_name == "Darwin" and enrolled:
            folder = root / "Library/LaunchAgents"
            folder.mkdir(parents=True)
            (folder / f"{name}.plist").touch()

        def run(argv, *, timeout, **kwargs):
            assert 0 < timeout <= 5
            if argv[0] == "tmux":
                return subprocess.CompletedProcess(argv, int(not live))
            assert platform_name == "Linux" and argv == ["systemctl", "--user", "is-enabled", name]
            return subprocess.CompletedProcess(argv, int(not enrolled))

        monkeypatch.setattr(Adapter, "_run", staticmethod(run))
        monkeypatch.setattr(subprocess, "run", run)
        report = DoctorReport()
        check_services(fleet, paths, report)
        assert report.checks[0].status == expected
        if expected != "pass":
            assert "worker" in report.checks[0].detail

    def test_warn_when_not_enrolled(self, doctor_fleet, monkeypatch):
        _, fleet, paths = doctor_fleet
        # CLI context (no FLEET_NAME): the resolver returns "" and the check
        # reconstructs service_name — no misconfig finding, just the enrollment warn.
        monkeypatch.delenv("FLEET_NAME", raising=False)
        report = DoctorReport()
        check_services(fleet, paths, report)
        # In test env, no systemd/launchd enrollment expected
        assert report.checks[0].status == "warn"
        assert "not enrolled" in report.checks[0].detail

    def test_tmux_check_uses_ssot_socket_from_bot_conf(self, doctor_fleet, monkeypatch):
        """The tmux check must use the socket resolved from the bot's bot.conf
        (SSOT), not one reconstructed from service_prefix.bot_id."""
        _, fleet, paths = doctor_fleet
        # bot.conf whose TMUX_SOCKET differs from the service_prefix.bot_id default.
        bot_dir = paths.bot_runtime("worker")
        bot_dir.mkdir(parents=True, exist_ok=True)
        (bot_dir / "bot.conf").write_text(
            "BOT_NAME=worker\nBOT_SERVICE=com.test.worker\nTMUX_SOCKET=custom.sock.worker\n"
        )

        calls: list[list[str]] = []

        def fake_run(cmd, *a, **k):
            calls.append(cmd)

            class _R:
                returncode = 1
                stdout = ""
                stderr = ""

            return _R()

        monkeypatch.setattr("claudlobby.doctor.subprocess.run", fake_run)
        check_services(fleet, paths, DoctorReport())

        tmux_calls = [c for c in calls if c[:2] == ["tmux", "-L"]]
        assert tmux_calls, "expected a 'tmux -L … has-session' call"
        assert tmux_calls[0][2] == "custom.sock.worker"

    def test_surfaces_misconfigured_bot_when_fleet_name_set(
        self, doctor_fleet, monkeypatch
    ):
        """In a fleet context (FLEET_NAME set) the SSOT resolver fail-fasts on a
        bot with no resolvable socket; check_services must catch that, keep
        sweeping, and SURFACE it as a finding rather than silently reconstructing
        (so doctor doesn't report a misconfigured bot as healthy)."""
        _, fleet, paths = doctor_fleet  # worker has no bot.conf → resolver raises
        monkeypatch.setenv("FLEET_NAME", "test-fleet")
        report = DoctorReport()
        check_services(fleet, paths, report)  # must not raise
        socket_findings = [c for c in report.checks if c.name == "bot-sockets"]
        assert socket_findings, (
            "expected a bot-sockets finding for the misconfigured bot"
        )
        assert socket_findings[0].status == "fail"
        assert "worker" in socket_findings[0].detail


class TestFormatReport:
    def test_format_shows_pass_fail_counts(self):
        report = DoctorReport()
        report.add("env-vars", "pass", "all good")
        report.add("services", "fail", "3 down")
        output = format_report(report)
        assert "[PASS] env-vars" in output
        assert "[FAIL] services" in output
        assert "1 passed" in output
        assert "1 failures" in output


class TestRunDoctor:
    def test_returns_report_with_all_checks(self, doctor_fleet, tmp_path, monkeypatch):
        from claudlobby import credentials

        _, fleet, paths = doctor_fleet
        TestCheckEnvVars._home(tmp_path, monkeypatch)
        monkeypatch.setenv("GITHUB_PAT", "ghp_test123")
        monkeypatch.delenv("FLEET_NAME", raising=False)
        reads = []
        real = credentials.declared_and_resolved
        monkeypatch.setattr(credentials, "declared_and_resolved",
                            lambda *a, **k: reads.append(a) or real(*a, **k))
        report = run_doctor(fleet, paths)
        # env-vars and credentials share one read of the declarations and levels.
        assert len(reads) == 1
        check_names = [c.name for c in report.checks]
        assert "fleet-yaml" in check_names
        assert "env-vars" in check_names
        assert "env-modes" in check_names
        assert "mcp-configs" in check_names
        assert "services" in check_names
        assert "credentials" in check_names


class TestCheckClaudron:
    """The claudron door check `claudron_compat`'s docstring has promised since
    it was written (boundary phase L1)."""

    @staticmethod
    def _vault(tmp_path: Path, *, git: bool = False, hooks_log: str = "") -> Path:
        vault = tmp_path / "vault"
        (vault / "_shared").mkdir(parents=True, exist_ok=True)
        if hooks_log:
            (vault / ".claudron").mkdir(exist_ok=True)
            (vault / ".claudron" / "hooks.log").write_text(hooks_log)
        if git:
            subprocess.run(["git", "init", "-q", str(vault)], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(vault),
                    "commit",
                    "-q",
                    "--allow-empty",
                    "-m",
                    "seed",
                    "--no-gpg-sign",
                ],
                check=True,
                env={
                    **os.environ,
                    "GIT_AUTHOR_NAME": "t",
                    "GIT_AUTHOR_EMAIL": "t@e",
                    "GIT_COMMITTER_NAME": "t",
                    "GIT_COMMITTER_EMAIL": "t@e",
                },
            )
        return vault

    @staticmethod
    def _wire(root: Path, vault: Path) -> "FleetConfig":
        raw = (root / "fleet.yaml").read_text()
        text = raw.replace(
            "      expertise: [eng]",
            f"      expertise: [eng]\n      claudron_vault_path: {vault}",
        )
        assert text != raw, "fleet.yaml fixture shape changed — wiring no-oped"
        (root / "fleet.yaml").write_text(text)
        fleet, _md = load_fleet(root / "fleet.yaml")
        return fleet

    @staticmethod
    def _stub_cli(tmp_path: Path, monkeypatch, *, body: str) -> None:
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        stub = bindir / "claudron"
        stub.write_text(body)
        stub.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

    def test_silent_for_a_fleet_with_no_vault_wired_bot(self, doctor_fleet):
        _, fleet, paths = doctor_fleet
        report = DoctorReport()
        check_claudron(fleet, paths, report)
        assert report.checks == []

    def test_cli_absent_warns_and_names_the_door(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        root, _fleet, paths = doctor_fleet
        fleet = self._wire(root, self._vault(tmp_path))
        empty = tmp_path / "empty-bin"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        report = DoctorReport()
        check_claudron(fleet, paths, report)
        cli = [c for c in report.checks if c.name == "claudron-cli"][0]
        assert cli.status == "warn"
        assert "INTEGRATION.md" in cli.detail

    def test_floor_rows_render_parked_never_unmet(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        root, _fleet, paths = doctor_fleet
        fleet = self._wire(root, self._vault(tmp_path))
        # A stub CLI that answers the capability probe and every `--help`.
        self._stub_cli(
            tmp_path,
            monkeypatch,
            body=(
                "#!/bin/sh\n"
                'if [ "$1" = "status" ]; then\n'
                '  echo \'{"ok":true,"command":"status","data":'
                '{"engine_version":"0.3.0","root":"/v","total_docs":7},"warnings":[],"errors":[]}\'\n'
                "fi\n"
                "exit 0\n"
            ),
        )
        report = DoctorReport()
        check_claudron(fleet, paths, report)

        floor = [c for c in report.checks if c.name.startswith("claudron-floor:")]
        assert len(floor) == len(COMPAT_FLOOR)

        parked = [c for c in floor if "parked" in c.detail]
        assert parked, [c.detail for c in floor]
        for check in parked:
            assert "decision C" in check.detail
            assert "unmet" not in check.detail
            assert check.status == "pass"
        # No row for a deliberately-unshipped surface may read "unmet".
        for check in floor:
            if "unmet" in check.detail:
                assert "parked" not in check.detail

        engine = [c for c in report.checks if c.name == "claudron-engine"][0]
        assert engine.status == "pass"
        assert "engine 0.3.0" in engine.detail

    def test_probe_reports_exit_3_as_no_vault(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        root, _fleet, paths = doctor_fleet
        fleet = self._wire(root, self._vault(tmp_path))
        self._stub_cli(
            tmp_path,
            monkeypatch,
            body='#!/bin/sh\n[ "$1" = "status" ] && exit 3\nexit 0\n',
        )
        report = DoctorReport()
        check_claudron(fleet, paths, report)
        engine = [c for c in report.checks if c.name == "claudron-engine"][0]
        assert engine.status == "warn"
        assert "no vault resolved" in engine.detail

    def test_loop_evidence_surfaces_recent_hook_degradation(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        root, _fleet, paths = doctor_fleet
        stamp = datetime.now().isoformat(timespec="seconds")
        vault = self._vault(
            tmp_path,
            git=True,
            hooks_log=f"{stamp} [session-end] sync --push degraded: offline\n",
        )
        fleet = self._wire(root, vault)
        self._stub_cli(tmp_path, monkeypatch, body="#!/bin/sh\nexit 0\n")
        report = DoctorReport()
        check_claudron(fleet, paths, report)
        loop = [c for c in report.checks if c.name == "claudron-loop"]
        assert len(loop) == 1
        assert loop[0].status == "warn"
        assert "sync --push degraded" in loop[0].detail
        assert "last commit" in loop[0].detail

    def test_loop_evidence_passes_on_a_quiet_healthy_vault(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        root, _fleet, paths = doctor_fleet
        fleet = self._wire(root, self._vault(tmp_path, git=True))
        self._stub_cli(tmp_path, monkeypatch, body="#!/bin/sh\nexit 0\n")
        report = DoctorReport()
        check_claudron(fleet, paths, report)
        loop = [c for c in report.checks if c.name == "claudron-loop"][0]
        assert loop.status == "pass"
        assert "no hook degradation logged" in loop.detail
        assert "no upstream — pushes are not configured" in loop.detail

    @pytest.mark.parametrize("commands, place, said, then", [
        ("git checkout -q --detach", ".", "HEAD is detached", " switch BRANCH`"),
        ("! git rebase -q --exec false --root", ".", "a rebase is part-way", " status`"),
        ("git commit -q --allow-empty -m next; echo a > note; git add note; git commit -q -m a; "
         "git checkout -q -b side HEAD~1; echo b > note; git add note; git commit -q -m b; ! git rebase -q --apply -",
         ".", "a rebase is part-way", " status`"),
        ("! git rebase -q --exec false --root", "_shared", "a rebase is part-way", " status`"),
        ("git worktree add -q -b side '../linked vault'; cd '../linked vault'; ! git rebase -q --exec false --root",
         "../linked vault", "a rebase is part-way", " status`"),
    ], ids=["detached-head", "stopped-rebase", "apply-backend", "vault-in-a-subfolder", "linked-worktree"])
    def test_loop_evidence_names_what_took_the_vault_off_its_branch(
        self, doctor_fleet, tmp_path, monkeypatch, commands, place, said, then
    ):
        """Each fails the count of unpushed commits, and a push that is configured is no remedy for any. The line first
        says how to keep the commits, since `switch` and an abort can leave them on no branch."""
        root, _fleet, paths = doctor_fleet
        repo = self._vault(tmp_path, git=True)
        subprocess.run(["bash", "-ec", "git config user.name t; git config user.email t@e; "
                        f"git config commit.gpgsign false; {commands}"], cwd=repo, capture_output=True, check=True)
        vault = (repo / place).resolve()
        fleet = self._wire(root, vault)
        self._stub_cli(tmp_path, monkeypatch, body="#!/bin/sh\nexit 0\n")
        report = DoctorReport()
        check_claudron(fleet, paths, report)
        loop = [c for c in report.checks if c.name == "claudron-loop"][0]
        assert loop.status == "warn"
        assert said in loop.detail and "pushes are not configured" not in loop.detail
        keep = re.search("`([^`]* branch NAME)`", loop.detail)[1]
        assert loop.detail.index(keep) < loop.detail.index(then)
        subprocess.run([*shlex.split(keep)[:-1], "kept"], check=True)
        head, kept = (subprocess.run(["git", "-C", str(vault), "rev-parse", name], capture_output=True, text=True,
                                     check=True).stdout for name in ("HEAD", "kept"))
        assert kept == head

    @staticmethod
    def _sync_record(vault: Path, *, state="ok", tried=None, worked=None, drop=(), **odd) -> None:
        """`.claudron/sync.json` as Claudron's `_journal_write` leaves it, the times given as ages."""
        def at(age):
            return (datetime.now(timezone.utc) - age).isoformat()

        record = {"last_attempt_at": at(tried), "last_state": state}
        if worked is not None:
            record["last_ok_at"] = at(worked)
        record = {name: value for name, value in {**record, **odd}.items() if name not in drop}
        (vault / ".claudron").mkdir(exist_ok=True)
        (vault / ".claudron" / "sync.json").write_text(json.dumps(record, indent=2) + "\n")

    def _tracking(self, place: Path) -> Path:
        """A vault whose branch has an upstream, with nothing left to push: only the record can make its line warn."""
        vault = self._vault(place, git=True)
        subprocess.run(["bash", "-ec", "git branch up; git branch -q --set-upstream-to=up"], cwd=vault, check=True)
        return vault

    def _loop(self, doctor_fleet, tmp_path, monkeypatch, vault: Path):
        """The vault's line, from a run that starts no sync itself."""
        root, _fleet, paths = doctor_fleet
        calls = tmp_path / "calls"
        self._stub_cli(tmp_path, monkeypatch, body=f'#!/bin/sh\necho "$1" >> {shlex.quote(str(calls))}\nexit 0\n')
        report = DoctorReport()
        check_claudron(self._wire(root, vault), paths, report)
        assert "status" in calls.read_text().split() and "sync" not in calls.read_text().split()
        assert not report.has_failures
        return [c for c in report.checks if c.name == "claudron-loop"][0]

    TRIED, WORKED = timedelta(hours=2, minutes=5, seconds=10), timedelta(days=3, hours=4, seconds=10)

    @pytest.mark.parametrize("worked, then", [
        (WORKED, "the last recorded as ok was 3d4h ago"), (None, "and none is recorded as ok")], ids=["once-ok", "never-ok"])
    def test_loop_evidence_says_first_that_the_last_sync_reported_a_problem(
        self, doctor_fleet, tmp_path, monkeypatch, worked, then
    ):
        vault = self._tracking(tmp_path / "my notes")
        self._sync_record(vault, state="refused", tried=self.TRIED, worked=worked)
        loop = self._loop(doctor_fleet, tmp_path, monkeypatch, vault)
        assert loop.status == "warn"
        assert loop.detail.startswith(
            f"{vault}: the last try to sync the notes reported a problem 2h05m ago, {then} — `")
        command, rest = loop.detail.split("`")[1:3]
        assert shlex.split(command) == ["claudron", "sync", "--vault", str(vault)]
        assert rest.startswith(" tries again, which commits and pushes, and names what is still wrong; last commit ")
        assert "; in sync with upstream; " in rest

    def test_loop_evidence_without_an_upstream_gives_the_last_try_as_a_fact(self, doctor_fleet, tmp_path, monkeypatch):
        """Each sync reports a problem there, and notes kept on one computer are no fault: no warning, no command."""
        vault = self._vault(tmp_path, git=True)
        self._sync_record(vault, state="refused", tried=self.TRIED)
        loop = self._loop(doctor_fleet, tmp_path, monkeypatch, vault)
        assert loop.status == "pass"
        assert loop.detail.startswith(f"{vault}: the last try to sync the notes reported a problem 2h05m ago, "
                                      "and none is recorded as ok; last commit ")
        assert "; no upstream — pushes are not configured; " in loop.detail and "claudron sync" not in loop.detail

    def test_loop_evidence_off_the_branch_names_the_way_back_and_no_sync(self, doctor_fleet, tmp_path, monkeypatch):
        vault = self._vault(tmp_path, git=True)
        subprocess.run(["git", "-C", str(vault), "checkout", "-q", "--detach"], check=True)
        self._sync_record(vault, state="refused", tried=self.TRIED, worked=self.WORKED)
        loop = self._loop(doctor_fleet, tmp_path, monkeypatch, vault)
        assert loop.status == "warn"
        assert "the last recorded as ok was 3d4h ago; last commit " in loop.detail
        assert "HEAD is detached" in loop.detail and "claudron sync" not in loop.detail

    def test_loop_evidence_gives_the_age_of_a_sync_recorded_as_ok(self, doctor_fleet, tmp_path, monkeypatch):
        """However old it is: an old one can mean that nobody wrote."""
        vault = self._tracking(tmp_path)
        self._sync_record(vault, tried=self.WORKED, worked=self.WORKED)
        loop = self._loop(doctor_fleet, tmp_path, monkeypatch, vault)
        assert loop.status == "pass"
        assert loop.detail.startswith(f"{vault}: the last sync was recorded as ok 3d4h ago; last commit ")

    def test_loop_evidence_without_a_record_of_a_sync_says_so(self, doctor_fleet, tmp_path, monkeypatch):
        vault = self._tracking(tmp_path)
        loop = self._loop(doctor_fleet, tmp_path, monkeypatch, vault)
        assert loop.status == "pass"
        assert loop.detail.startswith(f"{vault}: no sync is on record here; last commit ")

    @pytest.mark.parametrize("odd", [
        {"drop": ("last_state",)}, {"drop": ("last_attempt_at",)}, {"last_state": "later"}, {"last_state": None},
        {"last_attempt_at": "yesterday"}, {"last_attempt_at": 12}, {"last_attempt_at": "2026-01-02T03:04:05"},
        {"last_ok_at": "yesterday"}, {"last_ok_at": None}, "", "[]", "[" * 9999, b"\xff",
    ], ids=["no-state", "no-time", "other-state", "null-state", "time-is-a-word", "time-is-a-number", "time-without-a-zone",
            "ok-time-is-a-word", "ok-time-is-null", "empty", "a-list", "too-deep", "not-text"])
    def test_loop_evidence_says_that_it_cannot_read_an_odd_record(self, doctor_fleet, tmp_path, monkeypatch, odd):
        vault = self._tracking(tmp_path)
        if isinstance(odd, dict):
            self._sync_record(vault, **{"state": "refused", "tried": self.TRIED, **odd})
        else:
            (vault / ".claudron").mkdir()
            (vault / ".claudron" / "sync.json").write_bytes(odd if isinstance(odd, bytes) else odd.encode())
        loop = self._loop(doctor_fleet, tmp_path, monkeypatch, vault)
        assert loop.status == "pass"
        assert loop.detail.startswith(f"{vault}: the record of the last sync cannot be read; last commit ")

    @pytest.mark.parametrize("put", [os.mkdir, os.mkfifo, lambda note: note.symlink_to(os.devnull)],
                             ids=["a-folder", "a-pipe", "a-link-to-a-device"])
    def test_loop_evidence_reads_the_record_only_where_it_is_a_plain_file(self, doctor_fleet, tmp_path, monkeypatch, put):
        vault = self._tracking(tmp_path)
        (vault / ".claudron").mkdir()
        note = vault / ".claudron" / "sync.json"
        put(note)
        real = Path.open

        def watched(path, *args, **kwargs):
            assert path != note, "the record was opened"
            return real(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", watched)  # `read_text` and `read_bytes` go through it
        loop = self._loop(doctor_fleet, tmp_path, monkeypatch, vault)
        assert loop.status == "pass"
        assert loop.detail.startswith(f"{vault}: the record of the last sync cannot be read; last commit ")

    #: The `git` part of `claudron doctor --json` for a vault with three changes, and for one left on a side branch.
    WAITING = {"state": "dirty", "branch": "main", "default_branch": "main", "uncommitted": 3,
               "uncommitted_oldest_age_s": 2 * 86400 + 3 * 3600}
    ASIDE = {**WAITING, "state": "side-branch", "branch": "side", "default_branch": "trunk"}

    def _told(self, doctor_fleet, tmp_path, monkeypatch, vault: Path, git):
        """The vault's line when the engine answers `git` about its repository."""
        root, _fleet, paths = doctor_fleet
        self._stub_cli(tmp_path, monkeypatch, body="#!/bin/sh\nexit 0\n")
        report = DoctorReport()
        check_claudron(self._wire(root, vault), paths, report,
                       migration_reader=lambda _vault: VaultMigrationState("ok", (), 3, 3, "", git=git))
        assert not report.has_failures
        return [c for c in report.checks if c.name == "claudron-loop"][0]

    def _aside(self, place: Path, then: str = "") -> Path:
        """A vault on the branch `side`, whose remote's own branch is `trunk`."""
        vault = self._vault(place, git=True)
        subprocess.run(["bash", "-ec", "git branch -m trunk; git init -q --bare ../notes.git; "
                        "git remote add origin ../notes.git; git push -qu origin trunk; git switch -qc side; " + then],
                       cwd=vault, check=True)
        return vault

    @pytest.mark.parametrize("count, said", [
        (3, "3 changes are in no commit, the oldest file is dated 2d3h ago"),
        (1, "1 change is in no commit, the file is dated 2d3h ago")], ids=["three", "one"])
    @pytest.mark.parametrize("state, does", [
        ("dirty", "commits what it may, pushes, and names what a person commits with git"),
        ("stale-lock", "commits what it may, pushes, and names what a person commits with git"),
        ("merge", "names what is in the way")], ids=["ready", "old-lock", "in-a-merge"])
    def test_loop_evidence_says_that_changes_wait(self, doctor_fleet, tmp_path, monkeypatch, count, said, state, does):
        vault = self._tracking(tmp_path / "my notes")
        self._sync_record(vault, tried=self.WORKED, worked=self.WORKED)
        loop = self._told(doctor_fleet, tmp_path, monkeypatch, vault,
                          {**self.WAITING, "uncommitted": count, "state": state})
        assert loop.status == "warn"
        assert loop.detail.startswith(f"{vault}: the last sync was recorded as ok 3d4h ago; {said} — `")
        command, rest = loop.detail.split("`")[1:3]
        assert shlex.split(command) == ["claudron", "sync", "--vault", str(vault)]
        assert rest.startswith(f" {does}; last commit ")

    def test_loop_evidence_names_the_command_once_after_a_problem(self, doctor_fleet, tmp_path, monkeypatch):
        vault = self._tracking(tmp_path)
        self._sync_record(vault, state="refused", tried=self.TRIED, worked=self.WORKED)
        loop = self._told(doctor_fleet, tmp_path, monkeypatch, vault, self.WAITING)
        assert loop.status == "warn" and loop.detail.count("claudron sync") == 1
        assert ("and names what is still wrong; 3 changes are in no commit, the oldest file is dated 2d3h ago; last commit "
                in loop.detail)

    def test_loop_evidence_leaves_a_day_to_whoever_is_writing(self, doctor_fleet, tmp_path, monkeypatch):
        vault = self._tracking(tmp_path)
        now, soon = (self._told(doctor_fleet, tmp_path, monkeypatch, vault, {**self.WAITING, "uncommitted_oldest_age_s": age})
                     for age in (86400, 86399))
        assert now.status == "warn" and "the oldest file is dated 1d0h ago" in now.detail
        assert soon.status == "pass" and "in no commit" not in soon.detail

    def test_loop_evidence_gives_the_number_alone_where_no_age_is_known(self, doctor_fleet, tmp_path, monkeypatch):
        vault = self._tracking(tmp_path)
        loop = self._told(doctor_fleet, tmp_path, monkeypatch, vault, {**self.WAITING, "uncommitted_oldest_age_s": None})
        assert loop.status == "pass"
        assert "; 3 changes are in no commit; last commit " in loop.detail and "claudron sync" not in loop.detail

    @pytest.mark.parametrize("name, values", [
        ("uncommitted", (0, None, "3", True, 2.5, [3])), ("uncommitted_oldest_age_s", ("old", True, 2.5, [9])),
        ("state", (None, 5))])
    def test_loop_evidence_stays_as_it_is_for_an_answer_it_does_not_know(
        self, doctor_fleet, tmp_path, monkeypatch, name, values
    ):
        vault = self._tracking(tmp_path)
        without = {key: value for key, value in self.WAITING.items() if key != name}
        as_before = self._told(doctor_fleet, tmp_path, monkeypatch, vault, None)
        assert as_before.status == "pass"
        for git in ({}, without, *({**without, name: value} for value in values)):
            assert self._told(doctor_fleet, tmp_path, monkeypatch, vault, git) == as_before

    @pytest.mark.parametrize("then", ["", "git checkout -q --detach"], ids=["no-upstream", "detached"])
    def test_loop_evidence_says_nothing_of_changes_without_an_upstream(self, doctor_fleet, tmp_path, monkeypatch, then):
        vault = self._vault(tmp_path, git=True)
        subprocess.run(["bash", "-ec", then], cwd=vault, check=True)
        assert (self._told(doctor_fleet, tmp_path, monkeypatch, vault, self.WAITING)
                == self._told(doctor_fleet, tmp_path, monkeypatch, vault, None))

    @pytest.mark.parametrize("then", ["", "git branch -qD trunk", "git push -qu origin side"],
                             ids=["as-left", "trunk-only-on-the-remote", "with-its-own-upstream"])
    def test_loop_evidence_names_the_way_back_from_a_side_branch(self, doctor_fleet, tmp_path, monkeypatch, then):
        vault = self._aside(tmp_path / "my notes", then)
        self._sync_record(vault, state="refused", tried=self.TRIED, worked=self.WORKED)
        loop = self._told(doctor_fleet, tmp_path, monkeypatch, vault, self.ASIDE)
        assert loop.status == "warn"
        assert ("the last recorded as ok was 3d4h ago; the vault is on branch `side`, not on `trunk`, so `claudron sync` "
                "refuses — a person goes back with `") in loop.detail
        assert ("`, unless a changed file is in the way (what was committed on `side` stays there); last commit "
                in loop.detail)
        assert "in no commit" not in loop.detail and "pushes are not configured" not in loop.detail
        back = loop.detail.split("goes back with `")[1].split("`")[0]
        subprocess.run(shlex.split(back), check=True, capture_output=True)
        assert subprocess.run(["git", "-C", str(vault), "branch", "--show-current"], capture_output=True, text=True,
                              check=True).stdout == "trunk\n"

    @pytest.mark.parametrize("home, said", [
        (None, "the vault is on branch `side`, and which one it syncs on is not known, so `claudron sync` refuses"),
        ("main", "the vault is on branch `side`, not on `main`, so `claudron sync` refuses")], ids=["not-known", "not-there"])
    def test_loop_evidence_names_no_way_back_that_fails(self, doctor_fleet, tmp_path, monkeypatch, home, said):
        vault = self._aside(tmp_path)
        loop = self._told(doctor_fleet, tmp_path, monkeypatch, vault, {**self.ASIDE, "default_branch": home})
        assert loop.status == "warn" and f"; {said}; last commit " in loop.detail

    def test_loop_evidence_says_nothing_of_a_side_branch_it_cannot_tell(self, doctor_fleet, tmp_path, monkeypatch):
        """Notes kept on one computer have no remote, and Git's own settings can name another branch there."""
        vault = self._aside(tmp_path)
        without = {key: value for key, value in self.ASIDE.items() if key != "default_branch"}
        as_before = self._told(doctor_fleet, tmp_path, monkeypatch, vault, None)
        for git in (without, {**without, "default_branch": 5}, {**self.ASIDE, "branch": None},
                    {**self.ASIDE, "state": ["side-branch"]}):
            assert self._told(doctor_fleet, tmp_path, monkeypatch, vault, git) == as_before
        subprocess.run(["git", "-C", str(vault), "remote", "remove", "origin"], check=True)
        assert self._told(doctor_fleet, tmp_path, monkeypatch, vault, self.ASIDE) == as_before
        assert as_before.status == "pass" and "; no upstream — pushes are not configured; " in as_before.detail

    def test_loop_evidence_warns_when_the_vault_is_absent(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        root, _fleet, paths = doctor_fleet
        fleet = self._wire(root, tmp_path / "nowhere")
        self._stub_cli(tmp_path, monkeypatch, body="#!/bin/sh\nexit 0\n")
        report = DoctorReport()
        check_claudron(fleet, paths, report)
        loop = [c for c in report.checks if c.name == "claudron-loop"][0]
        assert loop.status == "warn"
        assert "not present on this host" in loop.detail


#: `claudron doctor --json` answers, shaped from live captures of claudron 0.5.3
#: on scratch vaults (2026-09-29): D001 is one finding per pending migration,
#: and `data.pending` carries each one's id, version and title; D008 is ONE
#: finding whose message lists the files; an unreadable identity file reads
#: `vault_format: 0` with nothing pending.
def _finding(code: str, severity: str, path: str, message: str) -> dict:
    return {
        "code": code,
        "severity": severity,
        "path": path,
        "field": None,
        "line": None,
        "message": message,
    }


def _doctor_envelope(
    *, vault_format: int = 2, engine_format: int = 2, pending=(), errors=(), warnings=()
) -> dict:
    return {
        "ok": not errors,
        "command": "doctor",
        "data": {
            "engine_format": engine_format,
            "fixable": [p["id"] for p in pending],
            "fixed": False,
            "git": {"state": "clean"},
            "index": {},
            "pending": list(pending),
            "schema": {"errors": 0, "warnings": 0},
            "vault_format": vault_format,
        },
        "warnings": list(warnings),
        "errors": list(errors),
    }


PENDING = [
    {
        "id": "m001",
        "version": 1,
        "title": "create the .claudron-vault identity file (#183)",
    },
    {
        "id": "m002",
        "version": 2,
        "title": "add the F9 .gitignore rules: runtime, telemetry, *.bak (#182)",
    },
]
D001 = [
    _finding(
        "D001",
        "error",
        ".",
        "migration m001 pending (format 1): create the .claudron-vault identity file (#183)"
        " — run: claudron doctor --fix",
    ),
    _finding(
        "D001",
        "error",
        ".",
        "migration m002 pending (format 2): add the F9 .gitignore rules: runtime, telemetry,"
        " *.bak (#182) — run: claudron doctor --fix",
    ),
]
D008 = _finding(
    "D008",
    "warning",
    ".",
    "2 tracked file(s) match the ignore rules, so they keep being committed: a/data/.idle,"
    " notes.bak — a human decides: `git rm --cached <path>` stops tracking without deleting"
    " the file",
)
D007_UNREADABLE = _finding(
    "D007",
    "error",
    ".claudron-vault",
    ".claudron-vault is present but unreadable (want YAML with an integer `claudron:`)"
    " — fix it by hand; doctor never guesses",
)
D004 = _finding(
    "D004", "warning", ".", "git health: dirty (see: claudron sync --check)"
)


class TestClaudronDoctorRung:
    """Claudron #190 part C: `claudlobby doctor` asks `claudron doctor` about
    each wired vault on this host and surfaces what only a human should act on:
    pending migrations (D001), the identity file (D007), and tracked files the
    ignore rules match (D008). It never passes `--fix`."""

    @staticmethod
    def _engine(
        tmp_path: Path,
        monkeypatch,
        *,
        caps=("navigation", "doctor"),
        version="0.5.3",
        envelope=None,
        rc=0,
        hang=0,
    ) -> Path:
        """A stub `claudron`: `status` answers the capability probe, `doctor`
        prints *envelope* and exits *rc* (or hangs *hang* seconds), and every
        call's arguments land in the returned log."""
        log = tmp_path / "claudron-argv.log"
        answer = tmp_path / "doctor-answer.json"
        answer.write_text(
            envelope
            if isinstance(envelope, str)
            else json.dumps(envelope or _doctor_envelope())
        )
        status = {
            "ok": True,
            "command": "status",
            "data": {"engine_version": version, "root": "/v", "total_docs": 7},
            "warnings": [],
            "errors": [],
        }
        if caps is not None:
            status["data"]["capabilities"] = list(caps)
        status_answer = tmp_path / "status-answer.json"
        status_answer.write_text(json.dumps(status))
        doctor_leg = f"exec sleep {hang}" if hang else f'cat "{answer}"; exit {rc}'
        TestCheckClaudron._stub_cli(
            tmp_path,
            monkeypatch,
            body=(
                "#!/bin/sh\n"
                f'echo "$*" >> "{log}"\n'
                'case "$1" in\n'
                f'  status) cat "{status_answer}"; exit 0 ;;\n'
                f"  doctor) {doctor_leg} ;;\n"
                "esac\n"
                "exit 0\n"
            ),
        )
        return log

    def _diagnose(
        self, doctor_fleet, tmp_path: Path, monkeypatch, *, vault=None, **engine
    ):
        root, _fleet, paths = doctor_fleet
        vault = vault or TestCheckClaudron._vault(tmp_path)
        fleet = TestCheckClaudron._wire(root, vault)
        log = self._engine(tmp_path, monkeypatch, **engine)
        report = DoctorReport()
        check_claudron(fleet, paths, report)
        rows = {
            c.name: c for c in report.checks if c.name.startswith("claudron-doctor")
        }
        calls = log.read_text().splitlines() if log.exists() else []
        return vault, rows, [c for c in calls if c.startswith("doctor")], calls

    def test_pending_migrations_are_named_with_the_command_a_human_runs(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        vault, rows, _, _ = self._diagnose(
            doctor_fleet,
            tmp_path,
            monkeypatch,
            envelope=_doctor_envelope(vault_format=0, pending=PENDING, errors=D001),
            rc=1,
        )
        row = rows["claudron-doctor"]
        assert row.status == "warn"
        assert "2 migration(s) pending" in row.detail
        assert "m001 (create the .claudron-vault identity file (#183))" in row.detail
        assert "m002 (" in row.detail
        assert f"claudron doctor --vault {vault} --fix" in row.detail
        assert "claudlobby never runs it" in row.detail

    def test_d008_quotes_the_engines_list_of_files(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        _, rows, _, _ = self._diagnose(
            doctor_fleet,
            tmp_path,
            monkeypatch,
            envelope=_doctor_envelope(warnings=[D008]),
        )
        row = rows["claudron-doctor: D008"]
        assert row.status == "warn"
        assert "a/data/.idle, notes.bak" in row.detail
        assert "git rm --cached" in row.detail
        assert rows["claudron-doctor"].status == "pass"

    def test_an_unreadable_identity_file_is_not_read_as_current(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        # The engine reports format 0 with nothing pending: "nothing pending"
        # alone must not read as a current vault.
        _, rows, _, _ = self._diagnose(
            doctor_fleet,
            tmp_path,
            monkeypatch,
            envelope=_doctor_envelope(
                vault_format=0, errors=[D007_UNREADABLE], warnings=[D004]
            ),
            rc=1,
        )
        identity = rows["claudron-doctor: D007"]
        assert identity.status == "warn"
        assert "present but unreadable" in identity.detail
        assert rows["claudron-doctor"].status == "warn"
        assert "vault format 0, engine format 2" in rows["claudron-doctor"].detail

    def test_a_current_vault_passes_and_counts_what_it_does_not_surface(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        _, rows, _, _ = self._diagnose(
            doctor_fleet,
            tmp_path,
            monkeypatch,
            envelope=_doctor_envelope(warnings=[D004]),
        )
        row = rows["claudron-doctor"]
        assert row.status == "pass"
        assert "vault format 2, engine format 2" in row.detail
        assert "1 other finding(s) (D004)" in row.detail
        assert set(rows) == {"claudron-doctor"}

    def test_run_doctor_shares_its_probe_with_fleet_validation(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        root, _, paths = doctor_fleet
        vault = TestCheckClaudron._vault(tmp_path)
        fleet = TestCheckClaudron._wire(root, vault)
        log = self._engine(tmp_path, monkeypatch, envelope=_doctor_envelope(
            vault_format=2, engine_format=3, pending=PENDING, errors=D001), rc=1)
        report = run_doctor(fleet, paths, delivery=False)
        calls = log.read_text().splitlines()
        assert len([c for c in calls if c.startswith("status ")]) == 1
        assert len([c for c in calls if c.startswith("doctor ")]) == 1
        fleet_row = next(c for c in report.checks if c.name == "fleet-yaml")
        assert "claudron-migration" in fleet_row.detail
        assert any(c.name == "claudron-doctor" and "m001" in c.detail for c in report.checks)

    def test_fix_is_never_passed(self, doctor_fleet, tmp_path, monkeypatch):
        vault, _, doctor_calls, calls = self._diagnose(
            doctor_fleet,
            tmp_path,
            monkeypatch,
            envelope=_doctor_envelope(vault_format=0, pending=PENDING, errors=D001),
            rc=1,
        )
        assert doctor_calls == [f"doctor --json --vault {vault}"]
        assert not [c for c in calls if "--fix" in c]

    def test_an_engine_that_does_not_declare_doctor_is_not_asked(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        # A high version string opens nothing: the declared capability is the gate.
        _, rows, doctor_calls, _ = self._diagnose(
            doctor_fleet, tmp_path, monkeypatch, caps=("navigation",), version="9.9.9"
        )
        assert rows["claudron-doctor"].status == "warn"
        assert (
            "does not declare the `doctor` capability" in rows["claudron-doctor"].detail
        )
        assert doctor_calls == []

    def test_the_capability_not_the_version_opens_the_door(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        _, rows, doctor_calls, _ = self._diagnose(
            doctor_fleet, tmp_path, monkeypatch, caps=("doctor",), version="0.0.0-dev"
        )
        assert len(doctor_calls) == 1
        assert rows["claudron-doctor"].status == "pass"

    def test_a_doctor_that_does_not_answer_in_time_is_unknown_never_pass(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(doctor_module, "CLAUDRON_DOCTOR_TIMEOUT_S", 0.5)
        _, rows, _, _ = self._diagnose(doctor_fleet, tmp_path, monkeypatch, hang=5)
        row = rows["claudron-doctor"]
        assert row.status == "warn"
        assert "did not answer within 0.5s" in row.detail
        assert "unknown" in row.detail and "#201" in row.detail

    def test_no_vault_there_is_a_warn(self, doctor_fleet, tmp_path, monkeypatch):
        _, rows, _, _ = self._diagnose(
            doctor_fleet, tmp_path, monkeypatch, envelope="", rc=3
        )
        assert rows["claudron-doctor"].status == "warn"
        assert "found no vault" in rows["claudron-doctor"].detail

    def test_an_answer_without_the_envelope_is_a_warn(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        _, rows, _, _ = self._diagnose(
            doctor_fleet, tmp_path, monkeypatch, envelope="not json", rc=0
        )
        assert rows["claudron-doctor"].status == "warn"
        assert "without its envelope" in rows["claudron-doctor"].detail

    def test_a_vault_not_on_this_host_is_left_to_the_loop_row(
        self, doctor_fleet, tmp_path, monkeypatch
    ):
        _, rows, doctor_calls, _ = self._diagnose(
            doctor_fleet, tmp_path, monkeypatch, vault=tmp_path / "nowhere"
        )
        assert rows == {}
        assert doctor_calls == []


class TestCheckWorkstreamResidual:
    """#1635: a registry file with rows the plane does not hold — the "two
    stores, one reader" state the F18 closure existed to end."""

    @staticmethod
    def _fleet_and_paths(tmp_path: Path):
        from tests.plane_fixtures import F, _paths, plane_root

        root = plane_root(tmp_path)
        paths = _paths(root)
        fleet, _md = load_fleet(root / "local" / F / "fleet.yaml")
        return root, fleet, paths

    def test_silent_when_no_residual_file_exists(self, tmp_path):
        from claudlobby.doctor import check_workstream_residual

        _root, fleet, paths = self._fleet_and_paths(tmp_path)
        report = DoctorReport()
        check_workstream_residual(fleet, paths, report)
        assert report.checks == []

    def test_fails_while_the_plane_lacks_rows_the_file_has(self, tmp_path):
        from tests.plane_fixtures import F
        from claudlobby.doctor import check_workstream_residual
        from claudlobby.plane.emit_api import emit_batch

        root, fleet, paths = self._fleet_and_paths(tmp_path)
        # anchor real identity for the fleet -- plane_workstreams refuses a
        # fleet the plane holds no bot of, same as any other plane door
        initialize_plane(root)
        emit_batch(
            root,
            [
                {
                    "event_type": "system",
                    "emitter": "test-setup",
                    "fleet": F,
                    "occurred_at": "2026-09-01T00:00:00Z",
                    "payload": {
                        "event": "heartbeat",
                        "subject_kind": "actor",
                        "subject": f"bot:{F}/w1",
                        "data": {},
                    },
                }
            ],
        )
        paths.fleet_state.mkdir(parents=True, exist_ok=True)
        (paths.fleet_state / "workstreams.json").write_text(
            json.dumps(
                {
                    "updated": "2026-09-01T00:00:00Z",
                    "workstreams": {
                        "ws-one": {"id": "ws-one"},
                        "ws-two": {"id": "ws-two"},
                    },
                }
            )
        )

        report = DoctorReport()
        check_workstream_residual(fleet, paths, report)
        check = [c for c in report.checks if c.name == "workstream registry"][0]
        assert check.status == "fail"
        assert "2 row(s)" in check.detail
        assert "ws-one" in check.detail and "ws-two" in check.detail
        assert "migration workstreams" in check.detail

    def test_passes_once_every_row_is_on_the_plane(self, tmp_path):
        from tests.plane_fixtures import F
        from claudlobby.doctor import check_workstream_residual
        from claudlobby.plane.emit_api import emit_batch

        root, fleet, paths = self._fleet_and_paths(tmp_path)
        initialize_plane(root)
        emit_batch(
            root,
            [
                {
                    "event_type": "workstream",
                    "emitter": "test-setup",
                    "fleet": F,
                    "occurred_at": "2026-08-01T00:00:00Z",
                    "payload": {
                        "workstream_id": "ws-one",
                        "title": "t",
                        "opened_by": f"bot:{F}/w1",
                    },
                }
            ],
        )
        paths.fleet_state.mkdir(parents=True, exist_ok=True)
        (paths.fleet_state / "workstreams.json").write_text(
            json.dumps(
                {
                    "updated": "2026-08-01T00:00:00Z",
                    "workstreams": {"ws-one": {"id": "ws-one"}},
                }
            )
        )

        report = DoctorReport()
        check_workstream_residual(fleet, paths, report)
        check = [c for c in report.checks if c.name == "workstream registry"][0]
        assert check.status == "pass"
        assert "1 row(s)" in check.detail

    def test_unreachable_plane_warns_rather_than_asserting_a_residual(self, tmp_path):
        """No plane db at all: cannot tell a residual from an imported row —
        WARN, never FAIL (that would assert a defect this rung cannot see)
        and never silent (that would be the same collapse one layer over)."""
        from claudlobby.doctor import check_workstream_residual

        _root, fleet, paths = self._fleet_and_paths(tmp_path)
        paths.fleet_state.mkdir(parents=True, exist_ok=True)
        (paths.fleet_state / "workstreams.json").write_text(
            json.dumps(
                {
                    "updated": "2026-08-01T00:00:00Z",
                    "workstreams": {"ws-one": {"id": "ws-one"}},
                }
            )
        )

        report = DoctorReport()
        check_workstream_residual(fleet, paths, report)
        check = [c for c in report.checks if c.name == "workstream registry"][0]
        assert check.status == "warn"
        assert "cannot tell a residual from an imported row" in check.detail

    def test_unreadable_residual_file_warns_not_silent(self, tmp_path):
        """UNLIKE absent, an unreadable file is not nothing to diagnose --
        collapsing the two would be the unreachable-vs-empty confusion
        source_state.py exists to prevent, one layer over."""
        from claudlobby.doctor import check_workstream_residual

        _root, fleet, paths = self._fleet_and_paths(tmp_path)
        paths.fleet_state.mkdir(parents=True, exist_ok=True)
        resid = paths.fleet_state / "workstreams.json"
        resid.write_text("{}")
        resid.chmod(0o000)
        try:
            report = DoctorReport()
            check_workstream_residual(fleet, paths, report)
        finally:
            resid.chmod(0o644)
        check = [c for c in report.checks if c.name == "workstream registry"][0]
        assert check.status == "warn"
        assert "could not be opened" in check.detail


class TestDoctorTimerScriptParity:
    """`claudlobby host doctor` mirrors `generate` for the L1 deny-by-default timer
    rule: a fleet job whose ``script`` is a foreign absolute fails the rollout
    `generate` (compose_fleet_timers), so doctor's fleet-yaml check must fail too.
    validate reads the jobs off ``fleet.defaults``, so every surface that runs it —
    doctor included — catches the denial without any per-call-site threading."""

    def _fleet(self, doctor_fleet, monkeypatch):
        _, fleet, paths = doctor_fleet
        monkeypatch.setenv("GITHUB_PAT", "ghp_test123")
        monkeypatch.delenv("FLEET_NAME", raising=False)
        return fleet, paths

    def test_doctor_fails_on_foreign_absolute_timer_script(
        self, doctor_fleet, monkeypatch
    ):
        fleet, paths = self._fleet(doctor_fleet, monkeypatch)
        fleet.defaults["jobs"] = {
            "rogue": {"script": "/opt/rogue/job.sh", "schedule": "daily"}
        }
        report = run_doctor(fleet, paths)
        fleet_yaml = next(c for c in report.checks if c.name == "fleet-yaml")
        assert fleet_yaml.status == "fail"

    def test_doctor_passes_on_anchored_timer_script(self, doctor_fleet, monkeypatch):
        fleet, paths = self._fleet(doctor_fleet, monkeypatch)
        fleet.defaults["jobs"] = {
            "vitals": {"script": "$CLAUDLOBBY_ROOT/lib/x.sh", "schedule": "daily"}
        }
        report = run_doctor(fleet, paths)
        fleet_yaml = next(c for c in report.checks if c.name == "fleet-yaml")
        assert fleet_yaml.status != "fail"


class TestTheCredentialsRungReadsTheKeyCheck:
    """#3400 part 2c: `host doctor` shows what the key check recorded, and
    contacts no provider unless `--live` asks. With `--live` it names the
    addresses first and tests only what the fleet's bots declare (#1377).

    The provider is a local fake (`tests/fixtures/fake_provider.py`); the
    record is a real Plane written by the job's own door,
    `key_problems.report`.
    """

    T0 = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
    #: Nothing to plan from: the rung reads only what each case names.
    NOTHING = doctor_module._Declared({})

    @staticmethod
    def _run_answers():
        """One run's answers: a key two bots share that is refused, one that
        works, and one with no check written for it."""
        from claudlobby.key_checks import KeyResult

        dead = ("LINEAR_API_KEY", "linear", "fleet", "rejected",
                "HTTP 401: the provider refused the key", None, True, None)
        return (KeyResult("worker", *dead), KeyResult("writer", *dead),
                KeyResult("manager", "RAILWAY_TOKEN", "railway", "bot", "works", "HTTP 200"),
                KeyResult("manager", "SHOP_ID", "shopify", "fleet", "unknown",
                          "Not checked: no check is written for this key", None, False))

    @staticmethod
    def _no_network(monkeypatch):
        """Fail the test on any outbound connection or key check run."""
        import socket

        def boom(*args, **kwargs):
            raise AssertionError(f"host doctor contacted something: {args[1:]!r}")

        monkeypatch.setattr(socket.socket, "connect", boom)
        monkeypatch.setattr(socket, "create_connection", boom)
        monkeypatch.setattr("claudlobby.key_checks.FleetPlan.run", boom)

    def _record(self, root, *results, at=None):
        """One run of the hourly job's record and messages, carriers recorded."""
        from types import SimpleNamespace

        from claudlobby import key_problems
        from claudlobby.key_checks import FleetCheck

        bots = {name: None for name in ("manager", "worker", "writer")}
        context = SimpleNamespace(fleet=SimpleNamespace(name="f", manager="manager", bots=bots),
                                  paths=SimpleNamespace(root=root, package=None))
        return key_problems.report(context, FleetCheck(tuple(results), None, len(results), 0.1),
                                   now=at or self.T0, notify=lambda *a: "recorded",
                                   deliver=lambda *a: "recorded")

    @staticmethod
    def _plan(monkeypatch, *pairs):
        """The key check's plan asks for exactly these (bot, key) pairs."""
        from types import SimpleNamespace

        monkeypatch.setattr("claudlobby.key_checks.plan_fleet",
                            lambda paths, fleet, **kw: SimpleNamespace(pairs=set(pairs)))

    @staticmethod
    def _rung(fleet, paths, **kwargs):
        from claudlobby.doctor import check_credentials

        report = DoctorReport()
        check_credentials(fleet, paths, report, **kwargs)
        (row,) = report.checks
        assert row.name == "credentials"
        return row

    def test_without_live_it_shows_the_jobs_record_and_contacts_no_provider(
            self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        from tests.plane_fixtures import plane_root

        root = plane_root(tmp_path, initialize=True)
        self._record(root, *self._run_answers())
        job = self._record(root, *self._run_answers(), at=self.T0.replace(minute=45))
        self._no_network(monkeypatch)
        # The plan, which sends nothing, asks no more than the record answers.
        self._plan(monkeypatch, ("worker", "LINEAR_API_KEY"), ("writer", "LINEAR_API_KEY"),
                   ("manager", "RAILWAY_TOKEN"), ("manager", "SHOP_ID"))

        row = self._rung(SimpleNamespace(name="f"), SimpleNamespace(root=root), declared=self.NOTHING)

        # The job's own grouping of the same answers decides the rung.
        (failing,) = [g for g in job.groups if g.state == "failing"]
        assert failing.affected == ("worker", "writer")
        assert row.status == "fail"
        assert row.detail.startswith("recorded 2026-12-01 09:45 UTC (")
        assert row.detail.endswith(
            " ago): 1 failing: LINEAR_API_KEY (fleet): rejected, HTTP 401: the provider refused the key "
            "[worker, writer]; 1 work, 1 without a check")

    def test_a_record_of_working_keys_passes(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        from tests.plane_fixtures import plane_root

        root = plane_root(tmp_path, initialize=True)
        self._record(root, self._run_answers()[2])
        self._no_network(monkeypatch)
        self._plan(monkeypatch, ("manager", "RAILWAY_TOKEN"))
        row = self._rung(SimpleNamespace(name="f"), SimpleNamespace(root=root), declared=self.NOTHING)
        assert row.status == "pass"
        assert row.detail.endswith(" ago): 1 work, 0 without a check")

    def test_a_declared_key_the_record_does_not_answer_warns_and_names_it(self, tmp_path,
                                                                          monkeypatch):
        """A bot or key added since the run, or the hourly job off: the record
        cannot vouch for what it never asked, however recent it is."""
        from types import SimpleNamespace

        from claudlobby.key_checks import ALERT_CHAT
        from tests.plane_fixtures import plane_root

        root = plane_root(tmp_path, initialize=True)
        self._record(root, self._run_answers()[2])
        self._no_network(monkeypatch)
        self._plan(monkeypatch, ("manager", "RAILWAY_TOKEN"), ("worker", "NEW_KEY"),
                   ("writer", "NEW_KEY"), ("manager", ALERT_CHAT))
        row = self._rung(SimpleNamespace(name="f"), SimpleNamespace(root=root), declared=self.NOTHING)
        assert row.status == "warn"
        assert row.detail.endswith(
            " ago): 1 work, 0 without a check; 2 not in this record: NEW_KEY (for worker, "
            "writer), The fleet's Telegram alert chat (for manager); `claudlobby --fleet f host doctor "
            "--live` checks now, `host credentials check` checks and records")

    def test_a_failing_record_that_misses_a_key_still_fails(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        from tests.plane_fixtures import plane_root

        root = plane_root(tmp_path, initialize=True)
        self._record(root, *self._run_answers()[:2])
        self._no_network(monkeypatch)
        self._plan(monkeypatch, ("worker", "LINEAR_API_KEY"), ("writer", "LINEAR_API_KEY"),
                   ("worker", "NEW_KEY"))
        row = self._rung(SimpleNamespace(name="f"), SimpleNamespace(root=root), declared=self.NOTHING)
        assert row.status == "fail"
        assert "; 1 not in this record: NEW_KEY (for worker); " in row.detail

    def test_a_record_whose_coverage_cannot_be_told_warns(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        from tests.plane_fixtures import plane_root

        def broken(paths, fleet, **kw):
            raise RuntimeError("the table cannot be read")

        root = plane_root(tmp_path, initialize=True)
        self._record(root, self._run_answers()[2])
        self._no_network(monkeypatch)
        monkeypatch.setattr("claudlobby.key_checks.plan_fleet", broken)
        row = self._rung(SimpleNamespace(name="f"), SimpleNamespace(root=root), declared=self.NOTHING)
        assert row.status == "warn"
        assert (" ago): 1 work, 0 without a check; whether it covers the fleet's current keys cannot be "
                "told: the key check could not be planned (RuntimeError); ") in row.detail

    def test_no_record_yet_warns_and_says_what_records_one(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        from tests.plane_fixtures import plane_root

        self._no_network(monkeypatch)
        monkeypatch.setattr("claudlobby.key_checks.plan_fleet", lambda paths, fleet, **kw: SimpleNamespace(
            pairs={("manager", "GITHUB_PAT")}, answers_nothing=False))
        row = self._rung(SimpleNamespace(name="f"),
                         SimpleNamespace(root=plane_root(tmp_path, initialize=True)), declared=self.NOTHING)
        assert (row.status, row.detail) == (
            "warn", "no key answer is recorded for this fleet: the hourly creds-check job records one; "
                    "`claudlobby --fleet f host doctor --live` checks now")

    def test_an_unreadable_record_warns_and_names_the_live_check(self, doctor_fleet, tmp_path, monkeypatch):
        """The fleet needs GITHUB_PAT and nothing has checked it: a warning,
        never a guess, and still no provider contacted."""
        _, fleet, paths = doctor_fleet
        TestCheckEnvVars._home(tmp_path, monkeypatch)
        self._no_network(monkeypatch)
        row = self._rung(fleet, paths)
        assert row.status == "warn"
        assert row.detail.startswith("the key check's record cannot be read (")
        assert row.detail.endswith("`claudlobby --fleet test-fleet host doctor --live` checks now")

    def test_a_fleet_with_no_key_to_check_passes_without_a_readable_record(self, monkeypatch):
        from types import SimpleNamespace

        from claudlobby.key_problems import RecordUnusable

        def unreadable(root, fleet):
            raise RecordUnusable("the Plane cannot be opened")

        monkeypatch.setattr("claudlobby.key_problems.last_run", unreadable)
        monkeypatch.setattr("claudlobby.key_checks.plan_fleet",
                            lambda paths, fleet, **kw: SimpleNamespace(answers_nothing=True))
        self._no_network(monkeypatch)
        row = self._rung(SimpleNamespace(name="solo"), SimpleNamespace(root=Path("/nonexistent")),
                         declared=self.NOTHING)
        assert (row.status, row.detail) == (
            "pass", "no bot of this fleet needs a key the key check answers, "
                    "and the fleet names no alert chat")

    def test_live_names_the_addresses_first_and_tests_only_declared_keys(
            self, fake, tmp_path, monkeypatch):
        import io
        import sys
        from functools import partial
        from types import SimpleNamespace

        from claudlobby import key_checks
        from claudlobby.config import FleetConfig
        from tests.fixtures.fake_provider import Estate, decl, endpoints, table

        estate = Estate(fake, tmp_path, monkeypatch)
        fake.on("GET", "/example/projects/12", status=401)
        fake.on("POST", "/railway/graphql", body={"data": {"me": {"email": "x"}}})
        estate.add("manager", decl("TOKEN", "integration/example"),
                   decl("PROJECT", "integration/example", secret=False),
                   levels={"TOKEN": ("tok-123456", "fleet"), "PROJECT": ("12", "fleet")})
        estate.add("worker", decl("RAILWAY_TOKEN", "integration/railway"),
                   levels={"RAILWAY_TOKEN": ("tok-abcdef", "bot")})
        # A key in the operator's shell that no bot declares is never sent.
        monkeypatch.setenv("LINEAR_API_KEY", "lin_api_xxxxxxxxxxxxxxxx")
        monkeypatch.setattr("claudlobby.env_tiers.resolve", estate.resolve)
        monkeypatch.setattr("claudlobby.key_checks.plan_fleet", partial(
            key_checks.plan_fleet, endpoints=endpoints(fake), table=table(fake), gh=None))

        seen_at: list[int] = []

        class Stderr(io.StringIO):
            """Notes how many requests the fake had seen at each write."""

            def write(self, text):
                seen_at.append(len(fake.seen))
                return super().write(text)

        stderr = Stderr()
        monkeypatch.setattr(sys, "stderr", stderr)
        fleet = FleetConfig(name="f", manager="manager", service_prefix="t", bots=estate.bots)
        paths = SimpleNamespace(root=tmp_path / "root")
        row = self._rung(fleet, paths, live=True)

        host = fake.base.removeprefix("http://")
        assert stderr.getvalue() == (f"host doctor --live: testing the keys fleet f declares; "
                                     f"contacting {host}\n")
        assert set(seen_at) == {0}
        assert fake.count(r"/linear/.*") == 0
        assert fake.count(r"/example/projects/12") == 1 and fake.count(r"/railway/graphql") == 1
        assert row.status == "fail"
        assert row.detail.startswith(f"checked now, 2 request(s) to {host} in ")
        assert ", not recorded: 1 failing: TOKEN (fleet): rejected" in row.detail
        assert row.detail.endswith(" [manager]; 1 work, 0 without a check")
        # Nothing was recorded: doctor is not the recording door.
        assert not paths.root.exists()

    def test_live_with_no_key_to_check_contacts_nothing(self, monkeypatch, capsys):
        from types import SimpleNamespace

        from claudlobby.key_checks import FleetCheck

        planned = SimpleNamespace(hosts=(), run=lambda: FleetCheck((), None, 0, 0.0))
        monkeypatch.setattr("claudlobby.key_checks.plan_fleet", lambda paths, fleet, **kw: planned)
        row = self._rung(SimpleNamespace(name="solo"), SimpleNamespace(root=Path("/nonexistent")),
                         live=True, declared=self.NOTHING)
        assert capsys.readouterr().err == ("host doctor --live: testing the keys fleet solo declares; "
                                           "no key has a check to run, so no provider is contacted\n")
        assert row.status == "pass"
        assert row.detail.startswith("checked now, 0 request(s) to no provider in 0.0 s")

    def test_live_with_unreadable_declarations_warns_before_contacting_anything(
            self, monkeypatch, capsys):
        from types import SimpleNamespace

        from claudlobby.credentials import DeclarationsUnreadable

        def unreadable(fleet, paths, **kw):
            raise DeclarationsUnreadable("worker", ValueError("bad fragment"))

        monkeypatch.setattr("claudlobby.credentials.declared_and_resolved", unreadable)
        self._no_network(monkeypatch)
        row = self._rung(SimpleNamespace(name="f"), SimpleNamespace(root=Path("/nonexistent")),
                         live=True)
        assert capsys.readouterr().err == ""
        assert row.status == "warn"
        assert row.detail == ("the credentials bot worker declares cannot be read: bad fragment, "
                              "so no key was read")


class TestGoalBindingCheck:
    """Claudfather/Claudlobby#1634 — the goal-binding finding gets its own
    named rung rather than being one of `fleet-yaml`'s `N warning(s)`. A count
    is not something an operator can act on, and each of these findings stops
    the check-in beat from producing work."""

    def _paths(self, fleet_dir: Path) -> Paths:
        return Paths(root=fleet_dir, fleet_dir=fleet_dir, package=source_package())

    def _scope(self, fleet_dir: Path, org: str, repos: list[str]) -> None:
        import re as _re

        text = (fleet_dir / "fleet.yaml").read_text()
        m = _re.search(r"^(\s+)lead:\n(\s+)expertise:.*\n", text, _re.M)
        inner = m.group(2)
        block = f"{inner}scope:\n{inner}  org: {org}\n{inner}  repos: [{', '.join(repos)}]\n"
        (fleet_dir / "fleet.yaml").write_text(text[: m.end()] + block + text[m.end():])

    def test_no_projects_at_all_warns_on_its_own_line(self, fleet_dir):
        from claudlobby.doctor import check_goal_binding

        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        report = DoctorReport()
        check_goal_binding(fleet, self._paths(fleet_dir), report)
        assert [c for c in report.checks if c.name == "goal-binding"]
        check = report.checks[0]
        assert check.status == "warn"
        assert "check-in-equipped" in check.detail or "no projects" in check.detail

    def test_derived_projects_pass_and_the_line_says_derived(self, fleet_dir):
        from claudlobby.doctor import check_goal_binding

        self._scope(fleet_dir, "acme", ["storefront"])
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        report = DoctorReport()
        check_goal_binding(fleet, self._paths(fleet_dir), report)
        check = report.checks[0]
        assert check.name == "goal-binding"
        assert check.status == "pass", check.detail
        assert "derived from scope.repos" in check.detail
        assert "1 project" in check.detail

    def test_folder_projects_pass_and_the_line_says_mounts_project(self, fleet_dir):
        from claudlobby.doctor import check_goal_binding

        folder = fleet_dir.parent / "claudfather-projects" / "first-team"
        folder.mkdir(parents=True)
        import yaml

        doc = yaml.safe_load((fleet_dir / "fleet.yaml").read_text())
        doc["fleet"]["bots"]["lead"]["mounts"] = {"project": str(folder)}
        (fleet_dir / "fleet.yaml").write_text(yaml.safe_dump(doc))
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        report = DoctorReport()
        check_goal_binding(fleet, self._paths(fleet_dir), report)
        check = report.checks[0]
        assert check.status == "pass", check.detail
        assert "1 project(s) (derived from mounts.project)" in check.detail

    def test_declared_projects_pass_and_the_line_says_projects_yaml(self, fleet_dir):
        from claudlobby.doctor import check_goal_binding

        (fleet_dir / "projects.yaml").write_text(
            "projects:\n  shop:\n    title: Shop\n    repos: [acme/storefront]\n"
        )
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        report = DoctorReport()
        check_goal_binding(fleet, self._paths(fleet_dir), report)
        check = report.checks[0]
        assert check.status == "pass", check.detail
        assert "projects.yaml" in check.detail
        assert "derived" not in check.detail

    def test_run_doctor_includes_the_rung(self, fleet_dir, monkeypatch):
        monkeypatch.setenv("TELEGRAM_TOKEN_LEAD", "123:abc")
        monkeypatch.setenv("TELEGRAM_TOKEN_WORKER1", "456:def")
        fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
        report = run_doctor(fleet, self._paths(fleet_dir))
        names = [c.name for c in report.checks]
        assert "goal-binding" in names, names
# --- shared doctor-fleet scaffolding (#1680) ---------------------------------
# Module-level functions rather than methods reached by instantiating a sibling
# test class: three classes below share this scaffold, and cross-class
# instantiation makes a signature change reach them through call sites nobody
# greps for. `tests/conftest.py` already houses exactly this pattern as plain
# functions.

_BRIEFING_SLOT = (
    "      briefing:\n"
    "        slots:\n"
    '          morning: "*-*-* 08:30:00"\n'
)

#: Drops the leaf-manager role's default `checkin` protocol, which is what
#: decides WHICH no-projects warning an operator sees.
_NO_CHECKIN = "  system_defaults:\n    protocols: false\n"


def _fleet_yaml(*, leaf_manager: bool = True, armed: bool = False, equipped: bool = True) -> str:
    """A fleet manifest varying only the three facts #1680's rungs read.

    Written at zero indent: these strings are assembled by concatenation and
    a dedent-relative literal makes every slot depend on the literal's own
    leading whitespace.
    """
    briefing = _BRIEFING_SLOT if armed else ""
    if not leaf_manager:
        return (
            "fleet:\n"
            "  manager: worker\n"
            "  name: solo-fleet\n"
            "  service_prefix: com.solo\n"
            "  bots:\n"
            "    worker:\n"
            "      expertise: [software-engineering]\n" + briefing
        )
    return (
        "fleet:\n"
        "  manager: lead\n"
        "  name: mgr-fleet\n"
        "  service_prefix: com.mgr\n"
        + ("" if equipped else _NO_CHECKIN)
        + "  teams:\n"
        "    eng:\n"
        "      manager: lead\n"
        "      workers: [worker]\n"
        "  bots:\n"
        "    lead:\n"
        "      expertise: [orchestration]\n"
        "      manages: [worker]\n"
        + briefing
        + "    worker:\n"
        "      expertise: [software-engineering]\n"
    )


def _doctor_root(tmp_path: Path, fleet_yaml: str) -> Path:
    """A throwaway fleet root complete enough for the WHOLE `run_doctor`.

    Wires the repo's real `claudlobby/_runtime_scripts/` rather than stubbing the resolver: task-recheck
    ships opt-out (on by default), so a resolver-unavailable fallback reads it
    as ARMED and every disarmed scenario in this file silently collapses to
    PASS. The `.env` then disarms it so "no door armed" is reachable at all.
    """
    from tests.conftest import write_default_stubs

    root = tmp_path / "r"
    for kind in (
        "expertise",
        "mcp",
        "integrations",
        "guardrails",
        "protocols",
        "skills",
        "resources",
        "lessons",
    ):
        (root / "library" / kind).mkdir(parents=True, exist_ok=True)
    (root / "templates").mkdir(exist_ok=True)
    (root / "runtime" / "bots").mkdir(parents=True, exist_ok=True)
    # Wire whatever is MISSING rather than keying on the directory's existence
    # (origin/main's fix for the same #1588 class, adopted here). `root`
    # now ships a real `mcp-package-grammar.py`, so `claudlobby/_runtime_scripts/` EXISTS without being
    # wired, and an existence check skips the wiring silently: the switch
    # resolver then cannot read its doors, `task-recheck` falls back to ARMED
    # regardless of `.env`, and `_validate_ignition`'s early return makes every
    # scenario below pass vacuously.
    #
    # Per-entry links, never a whole-dir symlink: fixtures delete files under
    # `claudlobby/_runtime_scripts/`, and through a directory symlink those unlinks reach the repo's
    # own copies.
    lib = root / "lib"
    lib.mkdir(exist_ok=True)
    for real in (REPO / "claudlobby/_runtime_scripts").iterdir():
        link = lib / real.name
        if not link.exists():
            link.symlink_to(real)
    # Repairing is not the same as having repaired: assert the wiring is LIVE
    # (#1689). Testing for the FILE the resolver needs tests the proposition;
    # testing that a directory exists is the proxy that failed (#1588).
    assert (lib / "env-tiers.sh").is_file(), (
        f"{lib} exists but does not carry the real claudlobby/_runtime_scripts/ — the switch resolver "
        f"cannot run, so TASK_RECHECK_ENABLED=0 never lands and task-recheck "
        f"reads ARMED. Every disarmed case here would measure the wrong state."
    )
    (root / "library" / "expertise" / "orchestration.md").write_text("# Mgr\n")
    (root / "library" / "expertise" / "software-engineering.md").write_text("# Eng\n")
    fleet_ops = root / "library" / "skills" / "fleet-ops"
    fleet_ops.mkdir()
    (fleet_ops / "SKILL.md").write_bytes(
        (REPO / "library" / "skills" / "fleet-ops" / "SKILL.md").read_bytes()
    )
    write_default_stubs(root / "library")
    (root / "templates" / "claude.md.j2").write_text("# {{ bot.name }}\n")
    (root / "fleet.yaml").write_text(dedent(fleet_yaml))
    (root / ".env").write_text("TASK_RECHECK_ENABLED=0\n")
    (root / ".env").chmod(0o600)  # as the product writes it
    return root


def _declare_projects(root: Path) -> None:
    (root / "projects.yaml").write_text(
        "projects:\n  shop:\n    title: Shop\n    repos: [acme/storefront]\n"
    )


def _pin_plugin_manifest(tmp_path: Path, monkeypatch, fleet) -> None:
    """Make `Path.home()` a FIXTURE fact rather than a HOST fact.

    `run_doctor`'s first rung runs the whole validator, whose plugins check
    resolves `Path.home() / ".claude" / "plugins" / "installed_plugins.json"`
    — so on a box that has never installed a plugin, `fleet-yaml` warns about
    the developer's own machine. `fleet-yaml` aggregates every `validate()`
    warning into one rung (it names their categories, not which finding is a
    host fact), so that host fact reads as a real finding and lands in the
    allowlist test below as a phantom. Green here, red on a fresh box or a
    runner — which is the whole failure this file's tripwire exists to catch,
    turned on the tripwire itself.

    Mirrors `tests/test_validator.py::_fake_installed`, the convention this
    repo already has for exactly this boundary. The installed set is DERIVED
    from what the fleet actually requires rather than hardcoded, so a change
    to the default plugin set cannot silently reopen this.
    """
    import json

    fake_home = tmp_path / "fakehome"
    plugins_dir = fake_home / ".claude" / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    (plugins_dir / "installed_plugins.json").write_text(
        json.dumps(
            {"plugins": {name: [{"scope": "user"}] for name in fleet.plugins.required}}
        )
    )
    monkeypatch.setenv("HOME", str(fake_home))


def _doctor_rungs(tmp_path, monkeypatch, fleet_yaml: str, *, projects: bool = False):
    """Run the WHOLE `run_doctor` and return its checks keyed by rung name."""
    root = _doctor_root(tmp_path, fleet_yaml)
    if projects:
        _declare_projects(root)
    monkeypatch.delenv("FLEET_NAME", raising=False)
    fleet, _md = load_fleet(root / "fleet.yaml")
    _pin_plugin_manifest(tmp_path, monkeypatch, fleet)
    # This scaffold authors a minimal library and explicitly wires native
    # peers. Select those assets so unrelated packaged MCP defaults cannot
    # turn a work-dispatch warning test into a host npx-cache probe.
    package = replace(source_package(), library=root / "library", native=root / "lib")
    report = run_doctor(fleet, Paths(root=root, fleet_dir=root, package=package))
    return {c.name: c for c in report.checks}


class TestCheckIgnition:
    """#1633: does anything give an idle bot on this fleet a turn?

    Uses a real env-tiers resolver (the repo's own claudlobby/_runtime_scripts/, symlinked — the
    test_switches.py pattern) rather than stubbing it: task-recheck ships
    opt-out (on by default), so a resolver-unavailable fallback would read it
    as armed regardless of the scenario under test and every case here would
    silently collapse to PASS.
    """

    _FLEET_NO_DOOR = """\
        fleet:
          manager: mgr
          name: ign-fleet
          service_prefix: com.ign
          bots:
            mgr:
              expertise: [orchestration]
              manages: [worker]
            worker:
              expertise: [software-engineering]
    """

    _FLEET_BRIEFING_ARMED = """\
        fleet:
          manager: mgr
          name: ign-fleet
          service_prefix: com.ign
          bots:
            mgr:
              expertise: [orchestration]
              manages: [worker]
              briefing:
                slots:
                  morning: "*-*-* 08:30:00"
            worker:
              expertise: [software-engineering]
    """

    def _check(self, tmp_path, fleet_yaml: str):
        root = _doctor_root(tmp_path, fleet_yaml)
        fleet, _md = load_fleet(root / "fleet.yaml")
        package = replace(source_package(), library=root / "library", native=root / "lib")
        paths = Paths(root=root, fleet_dir=root, package=package)
        report = DoctorReport()
        check_ignition(fleet, paths, report)
        assert len(report.checks) == 1
        return report.checks[0]

    def test_ignition_warns_when_a_leaf_manager_fleet_has_no_armed_door(self, tmp_path):
        check = self._check(tmp_path, self._FLEET_NO_DOOR)
        assert check.name == "ignition"
        assert check.status == "warn"
        assert "0/" in check.detail
        assert "briefing.slots" in check.detail

    def test_ignition_passes_and_names_the_armed_door_when_briefing_slots_exist(
        self, tmp_path
    ):
        check = self._check(tmp_path, self._FLEET_BRIEFING_ARMED)
        assert check.status == "pass"
        assert "briefing.slots" in check.detail

    def test_ignition_rung_states_it_reads_declared_not_enrolled_state(self, tmp_path):
        check = self._check(tmp_path, self._FLEET_NO_DOOR)
        assert "declared" in check.detail.lower()
        assert "839" in check.detail or "1040" in check.detail



class TestRungAgreementOnASingletonFleet:
    """#1680: `goal-binding` and `ignition` are two halves of one question —
    will this fleet ever do any work? — and they were built in parallel
    without seeing each other. On a fleet with no leaf manager they printed a
    WARN and a PASS about it: the ignition rung gated on
    `fleet.leaf_manager_bots()` and the goal-binding rung did not.

    Everything here runs the WHOLE `run_doctor`, never the two checks in
    isolation. The divergence survived review precisely because each function
    was internally consistent — what has to be pinned is the report an
    operator actually reads, so that a rung added later lands inside the
    test's field of view rather than beside it.
    """

    def test_both_rungs_pass_and_give_the_same_not_applicable_reason(
        self, tmp_path, monkeypatch
    ):
        by_name = _doctor_rungs(tmp_path, monkeypatch, _fleet_yaml(leaf_manager=False))
        # Fail closed: a renamed or dropped rung must break this test rather
        # than make it vacuously true.
        assert {"goal-binding", "ignition"} <= set(by_name), sorted(by_name)
        for name in ("goal-binding", "ignition"):
            assert by_name[name].status == "pass", by_name[name].detail
            assert "no leaf manager" in by_name[name].detail, by_name[name].detail

    def test_no_new_rung_warns_about_work_this_fleet_cannot_dispatch(
        self, tmp_path, monkeypatch
    ):
        """The tripwire the acceptance criterion asks for.

        A singleton manager has no workers, so no rung may report a
        *work-dispatch* gap on it as a finding. `services` and `credentials`
        are the legitimate warnings on this fixture — bots exist and are not
        enrolled, and no key check has recorded an answer for the worker's
        Telegram token on this throwaway root (#3400): both true and
        unrelated. Any OTHER rung warning here is either
        the #1680 divergence rebuilt or a deliberate new finding; both need a
        human to look, which is what an allowlist that must be edited buys.
        """
        by_name = _doctor_rungs(tmp_path, monkeypatch, _fleet_yaml(leaf_manager=False))
        warned = {n for n, c in by_name.items() if c.status in ("warn", "fail")}
        assert warned <= {"services", "credentials"}, {n: by_name[n].detail for n in warned}

    def test_a_singleton_fleet_with_projects_still_reports_them(
        self, tmp_path, monkeypatch
    ):
        """The gate replaces the no-projects WARN only. A singleton fleet
        that HAS declared projects keeps its informative PASS — the gate is
        an applicability test, not a mute button."""
        by_name = _doctor_rungs(
            tmp_path, monkeypatch, _fleet_yaml(leaf_manager=False), projects=True
        )
        goal = by_name["goal-binding"]
        assert goal.status == "pass", goal.detail
        assert "1 project(s)" in goal.detail


class TestCoRequisiteCrossReference:
    """#1680 finding 2: on a fleet with a leaf manager, no projects and no
    armed door, BOTH rungs fire and they are not redundant — one says there
    is nothing to dispatch AT, the other that there is nothing to dispatch
    WITH. Arming a door on a fleet with no project registry still cannot
    dispatch, and declaring projects with no door armed still never fires.

    Two warnings is therefore the correct output; what was missing is that
    neither said so. A first-timer who fixes one still sees the other and may
    reasonably conclude their first fix did not work — and the cheapest wrong
    response to that is to undo it.
    """

    # --- both conditions hold: each names the other -------------------------

    def test_both_warn_and_each_names_the_other_as_a_co_requisite(
        self, tmp_path, monkeypatch
    ):
        by_name = _doctor_rungs(tmp_path, monkeypatch, _fleet_yaml())
        goal, ign = by_name["goal-binding"], by_name["ignition"]
        assert goal.status == "warn", goal.detail
        assert ign.status == "warn", ign.detail
        assert "ignition warning beside this one" in goal.detail, goal.detail
        assert "goal-binding warning beside this one" in ign.detail, ign.detail
        assert "co-requisite, not a duplicate" in goal.detail
        assert "co-requisite, not a duplicate" in ign.detail

    def test_the_cross_reference_reaches_the_un_equipped_manager_wording_too(
        self, tmp_path, monkeypatch
    ):
        """Two different warnings carry the no-projects finding — the
        validator's check-in-equipped one (which doctor renders verbatim) and
        doctor's own plain `no projects` line, reached when the leaf manager
        is NOT check-in-equipped. Both need the clause, or which wording an
        operator happens to land on decides whether they are told."""
        by_name = _doctor_rungs(tmp_path, monkeypatch, _fleet_yaml(equipped=False))
        goal = by_name["goal-binding"]
        assert goal.status == "warn", goal.detail
        assert "no projects: neither a projects.yaml" in goal.detail, goal.detail
        assert "check-in-equipped" not in goal.detail, (
            "precondition: this fleet must reach doctor's OWN no-projects "
            "line, or the test measures the validator's wording twice"
        )
        assert "ignition warning beside this one" in goal.detail, goal.detail

    # --- only one condition holds: no clause --------------------------------

    def test_no_clause_on_goal_binding_when_a_door_is_armed(
        self, tmp_path, monkeypatch
    ):
        by_name = _doctor_rungs(tmp_path, monkeypatch, _fleet_yaml(armed=True))
        goal, ign = by_name["goal-binding"], by_name["ignition"]
        assert ign.status == "pass", ign.detail
        assert goal.status == "warn", goal.detail
        assert "ignition warning beside this one" not in goal.detail, goal.detail

    def test_no_clause_on_doctor_s_own_no_projects_line_when_a_door_is_armed(
        self, tmp_path, monkeypatch
    ):
        """The sibling of the test above, on the OTHER goal-binding wording.
        Without it, making doctor's own clause unconditional is a mutation the
        suite does not catch: the equipped fixture never reaches that line, so
        every negative was being measured on the validator's text."""
        by_name = _doctor_rungs(
            tmp_path, monkeypatch, _fleet_yaml(armed=True, equipped=False)
        )
        goal, ign = by_name["goal-binding"], by_name["ignition"]
        assert ign.status == "pass", ign.detail
        assert goal.status == "warn", goal.detail
        assert "no projects: neither a projects.yaml" in goal.detail, goal.detail
        assert "ignition warning beside this one" not in goal.detail, goal.detail

    def test_no_clause_on_ignition_when_projects_are_declared(
        self, tmp_path, monkeypatch
    ):
        by_name = _doctor_rungs(
            tmp_path, monkeypatch, _fleet_yaml(), projects=True
        )
        goal, ign = by_name["goal-binding"], by_name["ignition"]
        assert goal.status == "pass", goal.detail
        assert ign.status == "warn", ign.detail
        assert "goal-binding warning beside this one" not in ign.detail, ign.detail

    def test_the_ignition_clause_does_not_swallow_the_arm_line(
        self, tmp_path, monkeypatch
    ):
        """The clause is inserted BEFORE `Cheapest to arm:`, not appended
        after it — a sentence trailing a copy-pasteable config line is the one
        place it gets read as part of the line. `ignition_warning_tail` owns
        that order for both surfaces."""
        detail = _doctor_rungs(tmp_path, monkeypatch, _fleet_yaml())["ignition"].detail
        assert detail.index("co-requisite") < detail.index("Cheapest to arm:")
        assert detail.rstrip().endswith("claudlobby config apply"), detail


class TestIgnitionGapIsTheRungsOwnPredicate:
    """`ignition_gap` is what the goal-binding warnings ask before claiming
    the ignition warning is also speaking. A clause asserting that when it is
    not speaking is worse than no clause, so the predicate and the rung are
    pinned equal across the shapes that separate them — otherwise the two
    drift and the first sign is an operator chasing a warning that is not
    there."""

    @pytest.mark.parametrize(
        "armed,leaf_manager",
        [(False, True), (True, True), (False, False), (True, False)],
    )
    def test_the_predicate_agrees_with_the_rung(
        self, tmp_path, monkeypatch, armed, leaf_manager
    ):
        from claudlobby.ignition import ignition_gap

        root = _doctor_root(tmp_path, _fleet_yaml(leaf_manager=leaf_manager, armed=armed))
        monkeypatch.delenv("FLEET_NAME", raising=False)
        fleet, _md = load_fleet(root / "fleet.yaml")
        package = replace(source_package(), library=root / "library", native=root / "lib")
        paths = Paths(root=root, fleet_dir=root, package=package)
        report = DoctorReport()
        check_ignition(fleet, paths, report)
        rung_warns = report.checks[0].status == "warn"
        assert rung_warns is (not armed and leaf_manager), report.checks[0].detail
        assert ignition_gap(fleet, paths) is rung_warns, report.checks[0].detail


class TestTheFixtureRefusesDeadWiring:
    """#1689 positive control: the live-wiring assertion in `_doctor_root`
    must actually FIRE. An assertion nobody has watched fail is not a check —
    it is a comment that raises.

    Reproduces the #1588 mechanism verbatim: a `claudlobby/_runtime_scripts/` that exists as a plain
    DIRECTORY satisfies the `if not ... .exists()` guard, so the symlink is
    skipped, the switch resolver cannot run, task-recheck falls back to ARMED,
    and the disarmed scenarios in this file silently measure the opposite of
    what they intend.

    Why this class earns its place rather than being a comment: MEASURED on a
    deliberately degraded arm, 6 of the 13 cases in this file stay silent
    while 7 fail. A reading pass over the same call paths predicted the
    opposite split and named the wrong tests, so the suite cannot be trusted
    to distinguish "works" from "never ran" by inspection — which is exactly
    why the fixture refuses rather than the reader classifying.

    No shortcut for WHICH tests stay silent has survived: neither assertion
    shape (a presence assertion,
    `test_a_singleton_fleet_with_projects_still_reports_them`, is silent)
    nor asserts-why-not-what. The only property that held is the near-tautology
    that a test is silent exactly when its expected outcome is identical under
    both wiring states. Hence a structural refusal, which needs no
    classification to be correct. See Claudfather/Claudlobby#1689.
    """

    def test_a_pre_created_lib_directory_is_REPAIRED_not_skipped(self, tmp_path):
        """The #1588 arming, verbatim: something creates `claudlobby/_runtime_scripts/` first. The old
        guard skipped the wiring and the suite went quiet; the helper now wires
        whatever is missing, per entry, and the resolver is live afterwards."""
        (tmp_path / "r" / "lib").mkdir(parents=True)
        root = _doctor_root(tmp_path, _fleet_yaml())
        assert (root / "lib" / "env-tiers.sh").is_file()

    def test_the_assertion_FIRES_when_repair_is_impossible(self, tmp_path):
        """An assertion nobody has watched fail is not a check, it is a comment
        that raises. `env-tiers.sh` pre-created as a DIRECTORY cannot be
        repaired by a per-entry symlink — `link.exists()` is true, so nothing
        is wired — and `.is_file()` is the predicate that still catches it."""
        (tmp_path / "r" / "lib" / "env-tiers.sh").mkdir(parents=True)
        with pytest.raises(AssertionError, match="does not carry the real claudlobby/_runtime_scripts/"):
            _doctor_root(tmp_path, _fleet_yaml())

    def test_a_clean_build_is_wired_so_the_controls_are_not_vacuous(
        self, tmp_path
    ):
        root = _doctor_root(tmp_path, _fleet_yaml())
        assert (root / "lib" / "env-tiers.sh").is_file()


class TestTheDeliveryCoverageLine:
    """#1745 review: the budget became WHOLE-RUN, which means it can stop
    part-way through a repo — a state a per-repo clock could not reach. So the
    rung now states coverage as three counts rather than leaving it to be
    inferred, because "nothing undelivered" over two of four repos is a
    different claim from the same words over all four.

    These pin the AGGREGATION. `check_repo`'s own three states are pinned in
    tests/test_delivery_check.py; what is asserted here is that the summary
    reports them rather than averaging them away.
    """

    @staticmethod
    def _scoped(fleet, repos):
        from claudlobby.config import ScopeConfig
        for bot in fleet.bots.values():
            bot.scope = ScopeConfig(org="acme", repos=list(repos))
            return
        raise AssertionError("fixture has no bots")

    def _run(self, doctor_fleet, monkeypatch, outcomes):
        """`outcomes` maps repo -> DeliveryFindings the stubbed per-repo check
        returns, so the aggregation is tested without any network."""
        from claudlobby import delivery, doctor as doc
        _, fleet, paths = doctor_fleet
        self._scoped(fleet, outcomes.keys())
        monkeypatch.setattr(delivery, "check_repo",
                            lambda repo, checkout, **kw: outcomes[repo])
        report = DoctorReport()
        doc.check_delivery(fleet, paths, report)
        return [c for c in report.checks if c.name == "delivery"][0]

    def test_all_reached_says_so(self, doctor_fleet, monkeypatch):
        from claudlobby.delivery import DeliveryFindings
        c = self._run(doctor_fleet, monkeypatch,
                      {"acme/a": DeliveryFindings(), "acme/b": DeliveryFindings()})
        assert "2/2 repo(s) fully checked" in c.detail, c.detail
        assert "NOT REACHED" not in c.detail, c.detail

    def test_a_repo_the_run_never_reached_is_NAMED_not_averaged_away(
            self, doctor_fleet, monkeypatch):
        from claudlobby.delivery import DeliveryFindings
        c = self._run(doctor_fleet, monkeypatch, {
            "acme/a": DeliveryFindings(),
            "acme/b": DeliveryFindings(checked=False),
        })
        assert "1/2 repo(s) fully checked" in c.detail, c.detail
        assert "1 NOT REACHED" in c.detail, (
            "a repo the run budget never reached vanished from the summary — a "
            f"reader would take this for full coverage: {c.detail}")
        # INVERTED (review). This previously asserted `pass`, with the reasoning
        # "no findings is still a pass; the bound is what changed" -- which made
        # this test CERTIFY the defect: a green suite specifically confirming
        # that a repo the run never examined may be reported healthy. Deleting it
        # would have left the behaviour untested; the assertion had to flip.
        assert c.status == "warn", (
            "a repo the run never reached was reported as a PASS — a health "
            f"check that did not look has produced no answer, not a clean one: {c}")
        assert "not fully checked" in c.detail, c.detail

    def test_a_PARTIALLY_checked_repo_is_named_too(self, doctor_fleet, monkeypatch):
        """The state per-repo budgeting could not produce: stopped half-way
        through repo N rather than cleanly between repos."""
        from claudlobby.delivery import DeliveryFindings
        half = DeliveryFindings()
        half.unchecked.append("feat/never-got-to-it")
        c = self._run(doctor_fleet, monkeypatch,
                      {"acme/a": DeliveryFindings(), "acme/b": half})
        assert "1/2 repo(s) fully checked" in c.detail, c.detail
        assert "1 partially" in c.detail, c.detail

    def test_a_PARTIALLY_checked_repo_is_NOT_a_pass_either(
            self, doctor_fleet, monkeypatch):
        """The sibling state the first fix missed (review). `checked` covered the
        repo the run never REACHED; a repo reached, started and cut off part-way
        has `checked=True`, empty finding lists and a list of branches nobody
        looked at -- and rendered clean. One hole closed, its twin opened in the
        same edit."""
        from claudlobby.delivery import DeliveryFindings
        half = DeliveryFindings()
        half.unchecked.append("feat/never-got-to-it")
        assert not half.clean, (
            "a repo with branches it never examined reported CLEAN — the "
            "invariant has to hold in the type, not only in the renderer")
        c = self._run(doctor_fleet, monkeypatch,
                      {"acme/a": DeliveryFindings(), "acme/b": half})
        assert c.status == "warn", (
            f"a partially checked run was reported as a PASS: {c}")

    def test_a_real_run_names_both_checks_it_could_not_make(self, doctor_fleet, monkeypatch):
        """#4144: the real per-repo check under the real aggregation, with only
        the outside command stubbed: no checkout, and no answer from GitHub."""
        from claudlobby import delivery, doctor as doc
        _, fleet, paths = doctor_fleet
        self._scoped(fleet, ["acme/a"])
        monkeypatch.setattr(delivery, "_sh", lambda *a, **kw: (1, ""))
        report = DoctorReport()
        doc.check_delivery(fleet, paths, report)
        c = report.checks[0]
        assert c.status == "warn" and "0/1 repo(s) fully checked, 1 partially" in c.detail, c
        assert "NOT REACHED" not in c.detail
        assert "open PRs could not be listed" in c.detail and "no local checkout" in c.detail

    def test_the_rung_ACTUALLY_CONSULTS_clean(self, doctor_fleet, monkeypatch):
        """The POSITIVE half of a pair, and it is only half -- stated plainly
        because the first version of this docstring overclaimed.

        An invariant nothing reads is decoration (review), so the wiring has to
        be shown. But this test alone cannot show it: neutralising `clean` to
        True yields `pass`, and so does a rung that never consults `clean` at
        all. Both produce the same answer, so it discriminates nothing on its
        own -- verified by mutation, not assumed.

        What establishes the wiring is the PAIR: `clean` False must warn (the
        two tests above) and `clean` True must pass (this one). Either alone is
        satisfiable by a rung that ignores the property."""
        from claudlobby import delivery as D
        from claudlobby.delivery import DeliveryFindings
        half = DeliveryFindings()
        half.unchecked.append("feat/never-got-to-it")
        monkeypatch.setattr(type(half), "clean", property(lambda self: True))
        c = self._run(doctor_fleet, monkeypatch, {"acme/b": half})
        assert c.status == "pass", (
            "neutralising `clean` did not change the rung's answer, so the rung "
            f"is not reading it and the stated invariant is decoration: {c}")

    def test_coverage_leads_the_bounds_so_a_short_run_is_visible_first(
            self, doctor_fleet, monkeypatch):
        from claudlobby.delivery import DeliveryFindings
        c = self._run(doctor_fleet, monkeypatch,
                      {"acme/a": DeliveryFindings(checked=False)})
        bounds = c.detail.split("bounds: ", 1)[1]
        assert bounds.startswith("0/1 repo(s) fully checked"), (
            "coverage must come before the per-repo detail — it is the part a "
            f"reader must not scroll past: {bounds}")
