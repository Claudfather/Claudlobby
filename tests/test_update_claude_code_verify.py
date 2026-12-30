"""update-claude-code.sh — success is the staged binary RUNNING, not npm's exit.

The defect these pin: npm exited 0 while omitting the platform-native optional
dependency, leaving a stub that prints an error and exits 1. The updater read
its own could-not-measure sentinel as a version, logged the run as a successful
update, and raised nothing — while every bot that started afterwards failed to
launch. The success predicate is now "the binary the fleet launches RAN and
printed a parseable version", and a binary that cannot run is loud at BOTH ends
of a run.

THE POSITIVE CONTROL COMES FIRST. `broken_stub()` builds the real failure's
shape, taken from a live capture (a reload job that ran the stub on the affected host):
exit 1, a multi-line error, no version on any line. It is installed by an npm
stub that exits 0, so npm's status says "fine" and only the verification can
notice. A test that only proved the guard passes a healthy binary would pass
the defect too. The capture does not record which stream the stub writes to,
so both are pinned.

Hermetic by construction, because this module FIRES the alert path:
  - a CONSTRUCTED env, never an os.environ copy — a bot session carries the
    real Telegram chat id and token, and an alert fired from inside one would
    post to the real group;
  - tg-post stubbed beside private native helpers (`_signal_root`, shared with
    test_maintenance_jobs; the alert path resolves its own native sibling),
    recording what would have been sent;
  - npm and sudo stubbed in $HOME/.local/bin, which the script PREPENDS to
    PATH, and the PATH it inherits holds NO real `sudo` or `npm` at all
    (`_path_without`), so a regression in that prepend fails closed (command
    not found) instead of reaching a real, passwordless `sudo npm install -g`
    on whatever host runs the suite; the fleet PATH is pinned at an empty dir,
    so a regression in CLAUDE_BIN resolution finds no binary either;
  - the plane is the throwaway root's own private daemon, read back
    through read_fleet_events.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.conftest import (
    _write_exec,
    constructed_env,
    read_fleet_events,
)
from tests.test_maintenance_jobs import _captured, _native_fixture, _signal_root
from tests.test_plane_events_door import _serving

# The live capture's text, verbatim: the package's generic message, no host
# identifiers in it.
_BROKEN_MESSAGE = """\
Error: claude native binary not installed.

Either postinstall did not run (--ignore-scripts, some pnpm configs)
or the platform-native optional dependency was not downloaded
(--omit=optional).

Run the postinstall manually (adjust path for local vs global install):
  node node_modules/@anthropic-ai/claude-code/install.cjs

Or reinstall without --ignore-scripts / --omit=optional.
"""


def broken_stub(stream: str) -> str:
    redirect = " >&2" if stream == "stderr" else ""
    return f"#!/bin/bash\ncat{redirect} <<'MSG'\n{_BROKEN_MESSAGE}MSG\nexit 1\n"


def healthy(version: str) -> str:
    return f'#!/bin/bash\necho "{version} (Claude Code)"\n'


# Records its argv, optionally takes time (the stamp test), "installs" by
# copying the staged binary over the fleet's, and exits with the chosen status.
NPM_STUB = (
    "#!/bin/bash\n"
    'echo "npm-stub called: $*" >> "$NPM_CALLS"\n'
    'if [ -n "${NPM_SLEEP:-}" ]; then sleep "$NPM_SLEEP"; fi\n'
    'if [ -n "${NPM_STAGE:-}" ]; then cp "$NPM_STAGE" "$CLAUDE_BIN"; fi\n'
    'exit "${NPM_RC:-0}"\n'
)

# Records its argv and runs it WITHOUT elevation: the `npm` it reaches is the
# stub, because the inherited PATH has no real one (`_path_without`).
SUDO_STUB = '#!/bin/bash\necho "$*" >> "$SUDO_CALLS"\nexec "$@"\n'

# The whole repair text, as the operator receives it on a non-system install.
REPAIR = (
    "to repair, re-run: npm install -g @anthropic-ai/claude-code@latest "
    "(not the package's install.cjs, which cannot restore a missing platform "
    "package), then check --version"
)


def _path_without(dest: Path, excluded=("sudo", "npm")) -> str:
    """The host PATH as one directory of links (first match wins) with no
    `sudo` and no `npm` in it. The stubs are then the only ones the script can
    reach, whatever its own PATH prepend does."""
    dest.mkdir()
    for d in os.environ["PATH"].split(os.pathsep):
        if not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            link, target = dest / name, os.path.join(d, name)
            if name in excluded or os.path.lexists(link):
                continue
            if os.path.isfile(target) and os.access(target, os.X_OK):
                link.symlink_to(target)
    for name in excluded:
        assert shutil.which(name, path=str(dest)) is None, name
    return str(dest)


class Host:
    """A throwaway host: a fleet binary, an npm that swaps it, a captured alert
    channel and the root's own plane."""

    def __init__(
        self, tmp_path, installed=None, staged=None, npm_rc=0, npm_sleep=None,
        claude_bin=None,
    *, scratch_plane_env):
        self.scratch_plane_env = scratch_plane_env
        self.tmp = tmp_path
        # A fleet-less host job resolves its alert chat id from a declaring bot;
        # this root declares a fake one and stubs the sender.
        self.root = _signal_root(tmp_path)
        self.script = _native_fixture(tmp_path, "update-claude-code.sh") / "update-claude-code.sh"
        self.home = tmp_path / "home"
        self.capture = tmp_path / "tg-capture"
        self.calls = tmp_path / "npm.calls"
        self.sudo_calls = tmp_path / "sudo.calls"
        (self.home / ".local" / "bin").mkdir(parents=True)
        _write_exec(self.home / ".local" / "bin" / "npm", NPM_STUB)
        _write_exec(self.home / ".local" / "bin" / "sudo", SUDO_STUB)
        self.path = _path_without(tmp_path / "hostbin")
        (tmp_path / "empty").mkdir()
        if claude_bin is None:
            self.bin = tmp_path / "fleetbin" / "claude"
            self.bin.parent.mkdir()
            _write_exec(self.bin, installed)
        else:
            self.bin = Path(claude_bin)  # a path the harness never writes to
        self.extra = {"NPM_RC": str(npm_rc)}
        if staged is not None:
            _write_exec(tmp_path / "staged", staged)
            self.extra["NPM_STAGE"] = tmp_path / "staged"
        if npm_sleep is not None:
            self.extra["NPM_SLEEP"] = str(npm_sleep)

    def run(self):
        env = constructed_env(
            PATH=self.path,
            SUDO_CALLS=self.sudo_calls,
            HOME=self.home,
            TG_CAPTURE=self.capture,
            NPM_CALLS=self.calls,
            CLAUDE_BIN=self.bin,
            CLAUDE_UPDATE_FLEET_PATH=self.tmp / "empty",
            **self.scratch_plane_env(self.root, initialize=True),
            **self.extra,
        )
        with _serving(self.root, self.scratch_plane_env) as sock:
            env["PLANE_SOCKET"] = str(sock)
            return subprocess.run(
                ["bash", str(self.script)], env=env, capture_output=True, text=True, timeout=300
            )

    def log(self) -> str:
        p = self.root / "state" / "claude-update.log"
        return p.read_text() if p.exists() else ""

    def sent(self) -> list[str]:
        return _captured(self.tmp).splitlines()

    def events(self) -> str:
        return read_fleet_events(self.root)

    def record(self) -> dict | None:
        return read_record(self.root)


def read_record(root: Path) -> dict | None:
    """The job's own record of its last run (#1639), or None."""
    path = root / "state" / "claude-update.json"
    return json.loads(path.read_text()) if path.exists() else None


def outcome(record: dict) -> tuple:
    return record["outcome"], record["from"], record["to"]


def _event_types(events: str) -> list[str]:
    return re.findall(r'"type":"([a-z_]+)"', events)


BINARY_SIGNALS = {"binary_update_failed", "binary_unrunnable", "binary_repaired"}


def _assert_alert_path_ran_clean(h):
    """The failure paths must not trip install_error_trap: a script_error row
    would be a second, misleading alert for a condition already raised."""
    assert "script_error" not in _event_types(h.events()), h.events()


# --- the positive control ------------------------------------------------------


@pytest.mark.parametrize("stream", ["stderr", "stdout"])
def test_positive_control_npm_exit_0_leaving_a_stub_fires_update_failed(
    tmp_path, stream
, *, scratch_plane_env):
    h = Host(tmp_path, installed=healthy("2.1.278"), staged=broken_stub(stream), scratch_plane_env=scratch_plane_env)
    r = h.run()

    assert h.calls.exists(), "precondition: the install ran and swapped the binary"
    assert r.returncode == 1, (r.returncode, r.stderr)
    log = h.log()
    assert "UPDATE FAILED" in log, log
    assert "npm install returned 0 but the staged binary cannot run" in log
    # The operator is told WHY, in the stub's own words.
    assert "exited 1: Error: claude native binary not installed." in log
    # ... and what to do about it, whole: the install again, never the stub's
    # own advice (install.cjs cannot restore a missing platform package).
    failed = [line for line in log.splitlines() if "UPDATE FAILED" in line]
    assert failed and failed[0].endswith(REPAIR), failed
    # Two of the alert's three channels are observable here: the plane event
    # and Telegram (no manager is declared, so there is no nudge to reach).
    assert "binary_update_failed" in _event_types(h.events())
    alert = [line for line in h.sent() if "FLEET ALERT [binary_update_failed]" in line]
    assert alert and alert[0].endswith(REPAIR), h.sent()
    # And nothing claims the update worked.
    assert "UPDATE verified" not in log
    assert "version changed" not in log
    assert "unknown" not in log
    _assert_alert_path_ran_clean(h)


# --- each half of the predicate, pinned on its own -----------------------------


def test_a_binary_that_exits_nonzero_is_not_measured_even_when_it_prints_a_version(
    tmp_path,
*, scratch_plane_env):
    # "RAN" is half the predicate. A parse-only check reads 2.1.281 here and
    # calls it a healthy upgrade.
    staged = '#!/bin/bash\necho "2.1.281 (Claude Code)"\nexit 1\n'
    h = Host(tmp_path, installed=healthy("2.1.278"), staged=staged, scratch_plane_env=scratch_plane_env)
    r = h.run()
    assert r.returncode == 1, r.stderr
    assert "exited 1" in h.log()
    assert "binary_update_failed" in _event_types(h.events())
    assert "version changed" not in h.log()


def test_a_binary_that_runs_but_prints_no_version_is_not_measured(tmp_path, *, scratch_plane_env):
    # "Parseable version" is the other half. An exit-status-only check passes
    # this binary.
    staged = '#!/bin/bash\necho "Claude Code"\nexit 0\n'
    h = Host(tmp_path, installed=healthy("2.1.278"), staged=staged, scratch_plane_env=scratch_plane_env)
    r = h.run()
    assert r.returncode == 1, r.stderr
    assert "printed no parseable version: Claude Code" in h.log()
    assert "binary_update_failed" in _event_types(h.events())


# --- the healthy paths stay quiet ----------------------------------------------


def test_a_healthy_upgrade_raises_nothing(tmp_path, *, scratch_plane_env):
    h = Host(tmp_path, installed=healthy("2.1.278"), staged=healthy("2.1.281"), scratch_plane_env=scratch_plane_env)
    r = h.run()
    assert r.returncode == 0, r.stderr
    log = h.log()
    assert "current: 2.1.278" in log
    assert "UPDATE verified: the staged binary ran and reported 2.1.281" in log
    assert "version changed: 2.1.278 → 2.1.281" in log
    assert h.sent() == []
    types = _event_types(h.events())
    assert not BINARY_SIGNALS & set(types), types
    _assert_alert_path_ran_clean(h)


def test_an_already_current_binary_is_a_no_op(tmp_path, *, scratch_plane_env):
    h = Host(tmp_path, installed=healthy("2.1.281"), scratch_plane_env=scratch_plane_env)
    r = h.run()
    assert r.returncode == 0, r.stderr
    assert "no-op: already on 2.1.281" in h.log()
    assert h.sent() == []


def test_an_npm_failure_reports_what_the_binary_measures_now(tmp_path, *, scratch_plane_env):
    # The binary is measured after a failed install, never assumed unchanged:
    # a failed install may still have replaced it.
    h = Host(tmp_path, installed=healthy("2.1.278"), npm_rc=1, scratch_plane_env=scratch_plane_env)
    r = h.run()
    assert r.returncode == 1, r.stderr
    assert "npm install returned 1 — the fleet's binary runs 2.1.278" in h.log()
    assert "binary_update_failed" in _event_types(h.events())


# --- a run that STARTS on an unrunnable binary ---------------------------------


def test_starting_on_an_unrunnable_binary_is_the_alarm_raised_before_the_install(
    tmp_path,
*, scratch_plane_env):
    h = Host(tmp_path, installed=broken_stub("stderr"), staged=healthy("2.1.281"), scratch_plane_env=scratch_plane_env)
    r = h.run()
    assert r.returncode == 0, r.stderr
    log = h.log()
    assert "current: CANNOT RUN (" in log
    # Raised BEFORE the install, which can run for many minutes.
    assert log.index("UPDATE ALERT") < log.index("UPDATE running")
    sent = h.sent()
    assert "FLEET ALERT [binary_unrunnable]" in sent[0], sent
    # The same run repaired it, and says so rather than leaving the alert open.
    assert "UPDATE repaired" in log
    assert any("FLEET NOTICE [binary_repaired]" in line for line in sent), sent
    types = _event_types(h.events())
    assert "binary_unrunnable" in types and "binary_repaired" in types, types
    assert "binary_update_failed" not in types
    assert "unknown" not in log
    _assert_alert_path_ran_clean(h)


def test_a_reinstall_that_does_not_repair_raises_both_alerts(tmp_path, *, scratch_plane_env):
    h = Host(tmp_path, installed=broken_stub("stderr"), staged=broken_stub("stderr"), scratch_plane_env=scratch_plane_env)
    r = h.run()
    assert r.returncode == 1, r.stderr
    types = _event_types(h.events())
    assert "binary_unrunnable" in types and "binary_update_failed" in types, types
    assert "binary_repaired" not in types
    assert "UPDATE repaired" not in h.log()


# --- the record `host doctor` reads (#1639) ---------------------------------------


@pytest.mark.parametrize("installed,staged,expected", [
    (healthy("2.1.278"), healthy("2.1.281"), ("updated", "2.1.278", "2.1.281")),
    (healthy("2.1.281"), None, ("unchanged", "2.1.281", "2.1.281")),
    (broken_stub("stderr"), healthy("2.1.281"), ("updated", None, "2.1.281")),
], ids=["updated", "unchanged", "repaired"])
def test_a_run_leaves_a_record_of_how_it_ended(tmp_path, installed, staged, expected, *, scratch_plane_env):
    h = Host(tmp_path, installed=installed, staged=staged, scratch_plane_env=scratch_plane_env)
    r = h.run()
    assert r.returncode == 0, (r.stderr, h.log())
    record = h.record()
    assert outcome(record) == expected and record["why"] is None, record
    assert datetime.datetime.fromisoformat(record["at"]).tzinfo is not None, record


def test_a_failed_run_records_why_in_a_few_words(tmp_path, *, scratch_plane_env):
    h = Host(tmp_path, installed=healthy("2.1.278"), npm_rc=1, scratch_plane_env=scratch_plane_env)
    assert h.run().returncode == 1
    record = h.record()
    assert outcome(record) == ("failed", "2.1.278", None), record
    assert record["why"] == "npm install returned 1", record


# `mv` as the job finds it first on its PATH: it refuses to move the record into
# place, and moves everything else.
_MV_REFUSES_THE_RECORD = (
    "#!/bin/bash\n"
    'for arg in "$@"; do\n'
    '    case "$arg" in *claude-update.json) echo "$*" >> "$HOME/mv.refused"; exit 1 ;; esac\n'
    "done\n"
    'exec /bin/mv "$@"\n'
)


@pytest.mark.parametrize("npm_rc", [0, 1])
def test_a_record_that_cannot_be_written_changes_nothing_else(tmp_path, npm_rc, *, scratch_plane_env):
    h = Host(tmp_path, installed=healthy("2.1.278"), staged=healthy("2.1.281"), npm_rc=npm_rc, scratch_plane_env=scratch_plane_env)
    _write_exec(h.home / ".local" / "bin" / "mv", _MV_REFUSES_THE_RECORD)
    r = h.run()
    assert (h.home / "mv.refused").exists(), "precondition: the job tried to put its record in place"
    # The run ends as it would have: npm's failure still fails it, success still passes.
    assert r.returncode == npm_rc, (r.stderr, h.log())
    assert ("UPDATE verified" if npm_rc == 0 else "npm install returned 1") in h.log()
    assert list((h.root / "state").glob("claude-update.json*")) == []
    _assert_alert_path_ran_clean(h)


# --- stamps --------------------------------------------------------------------


def _stamp(log: str, marker: str) -> datetime.datetime:
    line = next(line for line in log.splitlines() if marker in line)
    return datetime.datetime.fromisoformat(line.split(" ", 1)[0])


def test_each_log_line_is_stamped_when_it_is_written(tmp_path, *, scratch_plane_env):
    # Stamped at write time: the install's duration shows in the log. Stamps
    # have whole-second resolution and the gap is at least the npm sleep, so
    # 1s is enough to move the seconds field.
    h = Host(
        tmp_path, installed=healthy("2.1.278"), staged=healthy("2.1.281"), npm_sleep=1
    , scratch_plane_env=scratch_plane_env)
    assert h.run().returncode == 0
    log = h.log()
    assert _stamp(log, "UPDATE install finished") > _stamp(log, "UPDATE running"), log


# --- the production form, the worst state, and what the version read ignores --


def test_a_system_install_updates_through_sudo_and_the_repair_says_so(tmp_path, *, scratch_plane_env):
    # A fleet binary under /usr is a root-owned install: the update runs through
    # sudo, and the repair must name that same command. The /usr path cannot run
    # (rc 127) and is never written; the sudo stub records its argv.
    absent = "/usr/bin/claude-absent"
    assert not os.path.lexists(absent), "precondition: the /usr path must not exist"
    h = Host(tmp_path, claude_bin=absent, scratch_plane_env=scratch_plane_env)
    r = h.run()
    assert r.returncode == 1, r.stderr
    assert h.sudo_calls.read_text().splitlines() == [
        "npm install -g @anthropic-ai/claude-code@latest"
    ]
    assert "UPDATE running: sudo npm install -g @anthropic-ai/claude-code@latest" in h.log()
    sudo_repair = REPAIR.replace("re-run: npm", "re-run: sudo npm")
    alert = [line for line in h.sent() if "FLEET ALERT [binary_update_failed]" in line]
    assert alert and alert[0].endswith(sudo_repair), h.sent()


def test_npm_failing_on_an_unrunnable_binary_raises_both_alerts_with_the_repair(tmp_path, *, scratch_plane_env):
    # The worst state: a host that cannot start a bot, and a reinstall that
    # failed. Nothing is staged, so the binary stays broken.
    h = Host(tmp_path, installed=broken_stub("stderr"), npm_rc=1, scratch_plane_env=scratch_plane_env)
    r = h.run()
    assert r.returncode == 1, r.stderr
    alert = [line for line in h.sent() if "FLEET ALERT [binary_update_failed]" in line]
    assert alert, h.sent()
    assert "npm install returned 1 and the fleet's binary cannot run (" in alert[0]
    assert alert[0].endswith(REPAIR), alert[0]
    types = _event_types(h.events())
    assert "binary_unrunnable" in types and "binary_update_failed" in types, types
    assert "binary_repaired" not in types


def test_a_version_printed_only_on_stderr_is_not_measured(tmp_path, *, scratch_plane_env):
    # Only stdout is read for the version, so a semver on stderr (where a
    # warning would be) never counts as one.
    staged = '#!/bin/bash\necho "2.1.281 (Claude Code)" >&2\nexit 0\n'
    h = Host(tmp_path, installed=healthy("2.1.278"), staged=staged, scratch_plane_env=scratch_plane_env)
    r = h.run()
    assert r.returncode == 1, r.stderr
    assert "printed no parseable version" in h.log()


def test_only_the_first_stdout_line_carries_the_version(tmp_path, *, scratch_plane_env):
    staged = '#!/bin/bash\necho "Claude Code"\necho "2.1.281"\nexit 0\n'
    h = Host(tmp_path, installed=healthy("2.1.278"), staged=staged, scratch_plane_env=scratch_plane_env)
    r = h.run()
    assert r.returncode == 1, r.stderr
    assert "printed no parseable version: Claude Code" in h.log()


def test_updater_precondition_accepts_only_safe_version_bounder(tmp_path):
    """Run the real precondition and version door, never an install/provider."""
    from tests.test_claude_version import LIB, _managed_shell_context, _run, _stub
    text = (LIB / "update-claude-code.sh").read_text()
    start = text.index("# --- Every verdict below")
    end = text.index("# --- Measure the fleet", start)
    gate = text[start:end]
    context = _managed_shell_context(tmp_path)
    binary = _stub(tmp_path, "fixture-provider", healthy("2.1.281"))
    prefix = (f'. "{LIB}/lib-common.sh"; _OS=Darwin; _TIMEOUT_BIN=""; '
              'BOTS_DIR=""; log() { printf "LOG:%s\\n" "$*"; }; '
              'emit_fleet_notice() { :; }; record_run() { :; }; ')
    tail = f'if measure_claude_version "{binary}"; then printf "MEASURED:%s" "$CLAUDE_VERSION"; fi'
    result = _run(tmp_path, ["bash", "-c", prefix + gate + tail], **context)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "MEASURED:2.1.281", result.stdout
    context["CLAUDLOBBY_INSTALLATION"] = tmp_path / "unadmitted"
    result = _run(tmp_path, ["bash", "-c", prefix + gate + tail], **context)
    assert result.returncode == 0, result.stderr
    assert "UPDATE skipped" in result.stdout
    assert "MEASURED" not in result.stdout


# --- a browser installation's pinned binary is website setup's to change --------------


def test_a_browser_installations_pinned_binary_is_skipped_quietly(tmp_path):
    """Website setup pins one hash-checked Claude at provider-bin/claude, and that
    account has no node or npm. `npm install -g` could not update the pin even
    with npm, and without it the in-place path fails and alerts every day. When
    the fleet launches the pin, the job says so in its log and stops: no npm,
    no sudo, no alert, rc 0. The recording plane stays off (the constructed
    env's default): the skip records nothing, and the old path's alert still
    reaches the captured Telegram stub."""
    home = tmp_path / "home"
    family = home / ".local/share/claudlobby-browser"
    root = family / "data"
    bot = root / "runtime" / "bots" / "tbot"
    bot.mkdir(parents=True)
    (bot / "bot.conf").write_text('export TELEGRAM_GROUP_CHAT_ID="-100123"\n')
    (family / "install").mkdir()
    pinned = family / "provider-bin" / "claude"
    pinned.parent.mkdir()
    _write_exec(pinned, healthy("2.1.325"))
    native = _native_fixture(tmp_path, "update-claude-code.sh")
    (home / ".local" / "bin").mkdir(parents=True)
    _write_exec(home / ".local" / "bin" / "npm", NPM_STUB)
    _write_exec(home / ".local" / "bin" / "sudo", SUDO_STUB)
    cli = tmp_path / "cli" / "claudlobby"
    cli.parent.mkdir()
    _write_exec(cli, "#!/bin/sh\nexit 99\n")
    (tmp_path / "empty").mkdir()
    calls, sudo_calls = tmp_path / "npm.calls", tmp_path / "sudo.calls"
    env = constructed_env(
        PATH=_path_without(tmp_path / "hostbin"),
        HOME=home,
        NPM_CALLS=calls,
        SUDO_CALLS=sudo_calls,
        TG_CAPTURE=tmp_path / "tg-capture",
        CLAUDLOBBY_ROOT=root,
        CLAUDLOBBY_INSTALLATION=family / "install",
        CLAUDLOBBY_CLI=cli,
        CLAUDLOBBY_NATIVE_DIR=native,
        CLAUDLOBBY_NATIVE_ADMITTED="1",
        CLAUDE_UPDATE_FLEET_PATH=tmp_path / "empty",
    )
    r = subprocess.run(
        ["bash", str(native / "update-claude-code.sh"), "--admitted-runtime"],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    log_file = root / "state" / "claude-update.log"
    log = log_file.read_text() if log_file.exists() else ""
    assert r.returncode == 0, (r.stderr, log)
    assert not calls.exists(), calls.read_text()
    assert not sudo_calls.exists(), sudo_calls.read_text()
    assert "UPDATE skipped" in log and str(pinned) in log, log
    assert "UPDATE FAILED" not in log and "ALERT" not in log, log
    assert read_record(root)["outcome"] == "skipped"
    assert _captured(tmp_path) == ""
