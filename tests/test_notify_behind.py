"""Behavioral tests for claudlobby/_runtime_scripts/notify-behind.sh (the F5 notify-only
source-currency nudge) and the lib-common fleet-signal primitives it rides on.

The real script runs against a throwaway CLAUDLOBBY_ROOT that doubles as the
git checkout under inspection (mirroring the production shared install), with
tg-post.sh stubbed to capture Telegram delivery. Assertions cover the Phase 2
contract: the right behind-count is reported, delivery uses the FLEET NOTICE
framing (not FLEET ALERT), and the working tree is NEVER pulled.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from claudlobby.plane.ids import ensure_host_uid
from claudlobby.plane.owner_access import OwnerAccess, PrincipalRef
from tests.conftest import TG_STUB, _scrubbed_env, _write_exec, constructed_env, read_fleet_events
from tests.fixtures.current_runtime import current_runtime  # noqa: F401
from tests.test_git_update import OTHER_SOURCES, OWN_SOURCES
from tests.test_maintenance_jobs import _native_fixture
from tests.test_plane_events_door import _serving

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "claudlobby", "_runtime_scripts", "notify-behind.sh")
LIB_COMMON = os.path.join(REPO_ROOT, "claudlobby", "_runtime_scripts", "lib-common.sh")
TG_POST = os.path.join(REPO_ROOT, "claudlobby", "_runtime_scripts", "tg-post.sh")

# Identity/signing pinned per-invocation so tests never depend on host git config.
GIT = [
    "git",
    "-c",
    "user.email=test@example.com",
    "-c",
    "user.name=test",
    "-c",
    "commit.gpgsign=false",
    # Git 2.47 and later end a commit by detaching `git maintenance run --auto`, which still
    # holds .git/objects/maintenance.lock after the commit returns. That races the test here
    # that deletes origin (#2717).
    "-c",
    "maintenance.auto=false",
]

CURL_STUB = (
    "#!/bin/bash\n"
    'echo "curl $*" >> "$CURL_CAPTURE"\n'
    'printf \'{"ok":true,"result":{"message_id":7}}\\n\'\n'
)


def _git(cwd, *args):
    return subprocess.run(GIT + list(args), cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def _commit(repo, name):
    with open(os.path.join(repo, name), "w") as f:
        f.write(name + "\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", name)


# On a Git-runtime host the composed CLI is the installation's stable launcher,
# INSTALL/bin/claudlobby, a script with no interpreter beside it (#2886). This
# stand-in answers the one read notify-behind makes with what Harness.answer
# wrote, in the envelope the real read prints (TestTheGitRuntimeRead runs the
# real one), and records each call.
CLI_STUB = (
    "#!/bin/bash\n"
    'here="${0%/*}/.."\n'
    'printf "%s\\n" "$*" >> "$here/calls"\n'
    'cat "$here/answer.err" >&2 2>/dev/null\n'
    'cat "$here/answer.json" 2>/dev/null\n'
    'exit "$(cat "$here/answer.rc" 2>/dev/null || echo 0)"\n'
)

# What the real read answers when the committed configuration cannot be
# verified, its envelope's error (claudlobby/commands/releases.py).
CONFLICT = {"code": "conflict", "hint": None, "retryable": False,
            "message": "committed Git configuration drift is unavailable"}


# A stand-in for timeout(1) (#2907). lib-common's with_timeout resolves `timeout` from PATH when it
# is sourced, so a directory holding this first on PATH is what the script runs its reads under. It
# records the bound it was asked for (TIMEOUT_ASKED), answers the revision read as timeout(1) does
# once its bound has passed (exit 124) without waiting for it, and runs every other command as asked.
TIMEOUT_STAND_IN = (
    "#!/bin/bash\n"
    "bound=$1; shift\n"
    'printf "%s %s\\n" "$bound" "$*" >> "$TIMEOUT_ASKED"\n'
    'case "$*" in *" --json config diff") exit 124 ;; esac\n'
    'exec "$@"\n'
)


def _envelope(*, revision=None, error=None):
    """The one-line JSON envelope `claudlobby --json config diff` prints."""
    data = {"bot": None, "changes": [], "fleet": None, "mode": "current"}
    if revision is not None:
        data.update(source_revision=revision, config_fingerprint="f" * 64)
    return json.dumps({"command": "config.diff", "data": {} if error else data,
                       "error": error, "ok": error is None, "release_id": None,
                       "request_id": None, "schema_version": 1},
                      sort_keys=True, separators=(",", ":"))


class Harness:
    """origin repo + a clone acting as CLAUDLOBBY_ROOT (like the shared install).

    ``behind`` commits land in origin after the clone, so the root is exactly
    that many commits behind origin/main, and so is the revision the host runs:
    the commit the root was cloned at, as the stand-in CLI reports it (``runs``
    reports another, as an update does). A bot.conf declaring the Telegram
    chat id (and a sourced-shape literal-$HOME state dir) is planted at
    ``bots_at`` (relative to root) and tg-post.sh is stubbed to capture what
    would have been sent.
    """

    def __init__(self, tmp_path, behind=0, bots_at="runtime/bots",
                 tag_at_seed=None, tag_after=None, *, scratch_plane_env):
        self.scratch_plane_env = scratch_plane_env
        # The installation's launcher, with nothing beside it (#2886).
        self.installation = tmp_path / "installation"
        (self.installation / "bin").mkdir(parents=True)
        self.cli = str(self.installation / "bin" / "claudlobby")
        _write_exec(self.cli, CLI_STUB)
        self.origin = str(tmp_path / "origin")
        self.root = str(tmp_path / "root")
        self.capture = str(tmp_path / "tg-capture")

        os.makedirs(self.origin)
        _git(self.origin, "init", "-b", "main")
        _commit(self.origin, "seed")
        # A tag at seed is inherited by the clone, so it sits at the root's
        # HEAD: the release-gap shape (on the newest release, main has moved).
        if tag_at_seed:
            _git(self.origin, "tag", tag_at_seed)
        subprocess.run(
            GIT + ["clone", self.origin, self.root], check=True, capture_output=True
        )
        self.runs(self.head())
        for i in range(behind):
            _commit(self.origin, f"ahead-{i}")
        # A tag landing AFTER the clone is one the root is behind: the
        # behind-a-cut-release shape. notify-behind fetches --tags to see it.
        if tag_after:
            _git(self.origin, "tag", tag_after)

        self.native = _native_fixture(tmp_path, "notify-behind.sh")
        bot_dir = os.path.join(self.root, bots_at, "tbot")
        os.makedirs(bot_dir, exist_ok=True)
        with open(os.path.join(bot_dir, "bot.conf"), "w") as f:
            f.write('export TELEGRAM_GROUP_CHAT_ID="-100123"\n')
            f.write(
                'export TELEGRAM_STATE_DIR="$HOME/.claude/channels/telegram-tbot"\n'
            )

    def env(self, *, socket=None):
        # a host job: no fleet, so its receipts land on the plane under _host
        return _scrubbed_env(TG_CAPTURE=self.capture, CLAUDLOBBY_CLI=self.cli,
                            **self.scratch_plane_env(self.root, socket=socket, initialize=True))

    def run(self, *, serve=False):
        if serve:
            with _serving(self.root, self.scratch_plane_env) as socket:
                return self._run(socket=socket)
        return self._run()

    def _run(self, *, socket=None):
        return subprocess.run(
            ["bash", str(self.native / "notify-behind.sh")],
            env=self.env(socket=socket), capture_output=True, text=True
        )

    def head(self):
        out = subprocess.run(
            GIT + ["rev-parse", "HEAD"],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )
        return out.stdout.strip()

    def runs(self, revision):
        """The host runs REVISION, as its Git runtime reports it."""
        self.answer(_envelope(revision=revision))

    def answer(self, stdout, rc=0, stderr=""):
        """What the stand-in CLI prints and exits with."""
        (self.installation / "answer.json").write_text(stdout + "\n" if stdout else "")
        (self.installation / "answer.err").write_text(stderr)
        (self.installation / "answer.rc").write_text(f"{rc}\n")

    def calls(self):
        p = self.installation / "calls"
        return p.read_text().splitlines() if p.exists() else []

    def origin_rev(self, ref="HEAD"):
        return _git(self.origin, "rev-parse", ref)

    def captured(self):
        if not os.path.exists(self.capture):
            return []
        with open(self.capture) as f:
            return [line.strip() for line in f if line.strip()]

    def messages(self):
        return [line.split("|", 2)[2] for line in self.captured()]

    def log(self):
        p = os.path.join(self.root, "state", "notify-behind.log")
        return open(p).read() if os.path.exists(p) else ""

    def events(self):
        return read_fleet_events(self.root)


def test_harness_commits_start_no_git_maintenance(tmp_path, monkeypatch):
    """A detached `git maintenance` would race the test that deletes origin (#2717)."""
    trace = tmp_path / "trace2.jsonl"
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _commit(repo, "seed")
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    assert [event for event in events if event.get("event") == "start" and "commit" in event["argv"]], \
        "the trace must see the commit, or its silence below proves nothing"
    maintenance = [event["argv"] for event in events if "maintenance" in event.get("argv", [])]
    assert not maintenance, maintenance


class TestNotifyBehind:
    def test_behind_nudges_with_count_and_notice_framing(self, tmp_path, *, scratch_plane_env):
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env)
        r = h.run()
        assert r.returncode == 0, r.stderr
        lines = h.captured()
        assert len(lines) == 1
        chat_id, state_dir, msg = lines[0].split("|", 2)
        assert chat_id == "-100123"
        # The bot.conf state dir is sourced-shape ($HOME literal); the signal
        # path must hand tg-post an expanded, usable path.
        assert state_dir == os.environ["HOME"] + "/.claude/channels/telegram-tbot"
        # A nudge, not an incident: FLEET NOTICE framing, never FLEET ALERT.
        assert "FLEET NOTICE [source_behind]:" in msg
        assert "FLEET ALERT" not in msg
        assert "2 commit" in msg
        assert "host update apply" in msg and "git -C " not in msg

    def test_never_pulls(self, tmp_path, *, scratch_plane_env):
        # The core F5=c contract: notify-only. HEAD must be untouched and the
        # origin's new work must NOT appear in the tree after a run.
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env)
        before = h.head()
        r = h.run()
        assert r.returncode == 0, r.stderr
        assert h.head() == before
        assert not os.path.exists(os.path.join(h.root, "ahead-0"))

    def test_in_sync_is_silent(self, tmp_path, *, scratch_plane_env):
        h = Harness(tmp_path, behind=0, scratch_plane_env=scratch_plane_env)
        r = h.run(serve=True)
        assert r.returncode == 0, r.stderr
        assert h.captured() == []
        assert "source_behind" not in h.events()

    def test_behind_writes_notice_event(self, tmp_path, *, scratch_plane_env):
        h = Harness(tmp_path, behind=1, scratch_plane_env=scratch_plane_env)
        r = h.run(serve=True)
        assert r.returncode == 0, r.stderr
        events = h.events()
        assert '"type":"source_behind"' in events
        assert '"source":"notice"' in events
        # a host job's receipt is anchored on the HOST (the retired file said
        # "fleet"): never misattributed to a bot
        assert '"bot":"host"' in events

    def test_fetch_failure_is_quiet_but_evidenced(self, tmp_path, *, scratch_plane_env):
        # Offline host: no nudge, no alert spam, exit 0 — but a durable
        # script_error breadcrumb lands in state/events for later diagnosis.
        h = Harness(tmp_path, behind=1, scratch_plane_env=scratch_plane_env)
        shutil.rmtree(h.origin)
        r = h.run(serve=True)
        assert r.returncode == 0, r.stderr
        assert h.captured() == []
        assert '"type":"script_error"' in h.events()
        assert "source_behind" not in h.events()

    def test_non_git_root_skips(self, tmp_path):
        root = tmp_path / "plain"
        (root / "lib").mkdir(parents=True)
        r = subprocess.run(
            ["bash", SCRIPT],
            env=_scrubbed_env(CLAUDLOBBY_ROOT=str(root)),
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr

    def test_multifleet_fallback_delivers(self, tmp_path, *, scratch_plane_env):
        # Host jobs run fleet-less: resolve_bots_dir "" points at root-mode
        # runtime/bots, which is EMPTY on a multi-fleet host. The nudge must
        # fall back to scanning local/*/runtime/bots or it is dead on exactly
        # the hosts the tier targets.
        h = Harness(tmp_path, behind=3, bots_at="local/eng/runtime/bots", scratch_plane_env=scratch_plane_env)
        os.makedirs(os.path.join(h.root, "runtime", "bots"), exist_ok=True)
        r = h.run()
        assert r.returncode == 0, r.stderr
        lines = h.captured()
        assert len(lines) == 1
        assert "3 commit" in lines[0]


class TestASiblingCheckout:
    """#2907: a sibling framework checkout runs from its own checkout, so its
    source_behind notice names the pull that moves it, `git -C <repo> pull
    --ff-only`. The data root's notice names the update of what runs instead (#2886,
    TestCountsFromTheRunningRevision). The sibling here is a second checkout of the
    same org that Python lists as an editable install: the org match, the
    top-level resolution and the notice are the real code."""

    def _sibling(self, h, tmp_path, *, behind):
        """A checkout in `tmp_path` that is installed as editable, in the organization of the root."""
        forge = "https://github.com/testorg"
        # The org is read from each checkout's raw origin URL (repo_remote_org), so both
        # remotes carry a forge-shaped URL and insteadOf keeps the fetch local.
        _git(h.root, "config", "remote.origin.url", f"{forge}/claudlobby.git")
        _git(h.root, "config", f"url.{h.origin}.insteadOf", f"{forge}/claudlobby.git")
        origin = tmp_path / "sibling-origin"
        origin.mkdir()
        _git(origin, "init", "-b", "main")
        _commit(origin, "seed")
        sibling = tmp_path / "sibling"
        subprocess.run(GIT + ["clone", str(origin), str(sibling)], check=True, capture_output=True)
        _git(sibling, "config", "remote.origin.url", f"{forge}/sibling.git")
        _git(sibling, "config", f"url.{origin}.insteadOf", f"{forge}/sibling.git")
        for i in range(behind):
            _commit(origin, f"sibling-ahead-{i}")
        # Installed into the root's own Python, the first one that the script asks.
        python = os.path.join(h.root, ".venv", "bin", "python")
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", os.path.join(h.root, ".venv")], check=True)
        packages = subprocess.check_output(
            [python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True).strip()
        dist = Path(packages) / "sibling-0.0.0.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: sibling\nVersion: 0.0.0\n")
        (dist / "direct_url.json").write_text(
            json.dumps({"url": f"file://{sibling}", "dir_info": {"editable": True}}))
        # The script's own search, before `_ONLY_INSIDE` drops what lies outside the test's folder:
        # a sibling that it does not name would make both tests below say nothing.
        listed = subprocess.run(
            ["bash", "-c", f'. "{h.native}/lib-common.sh" && _every_editable_project_locations'],
            env=constructed_env(CLAUDLOBBY_ROOT=h.root), check=True, capture_output=True, text=True)
        assert str(sibling) in listed.stdout.splitlines(), listed.stdout + listed.stderr
        return sibling

    def test_a_stale_sibling_is_told_to_pull_itself(self, tmp_path, *, scratch_plane_env):
        h = Harness(tmp_path, behind=0, scratch_plane_env=scratch_plane_env)
        sibling = self._sibling(h, tmp_path, behind=2)
        r = h.run()
        assert r.returncode == 0, r.stderr
        (msg,) = h.messages()  # the root is in sync, so the one notice is the sibling's
        assert "FLEET NOTICE [source_behind]:" in msg and "sibling on " in msg, msg
        assert (f"is 2 commit(s) behind origin/main — apply with: git -C {os.path.realpath(sibling)} "
                "pull --ff-only") in msg, msg

    def test_a_checkout_outside_the_tests_folder_is_never_looked_at(
            self, tmp_path, tmp_path_factory, *, scratch_plane_env):
        """The guard on these tests themselves (`_ONLY_INSIDE`): the script would fetch in a real Claudlobby checkout
        and send a notice about it, as it did on GitHub's Macs (#3831)."""
        h = Harness(tmp_path, behind=0, scratch_plane_env=scratch_plane_env)
        outside = self._sibling(h, tmp_path_factory.mktemp("outside"), behind=2)
        before = _git(outside, "rev-parse", "origin/main")
        r = h.run()
        assert r.returncode == 0, r.stderr
        assert h.messages() == [] and "[sibling]" not in h.log(), h.log()
        assert _git(outside, "rev-parse", "origin/main") == before, "it was fetched"
        assert not os.path.exists(os.path.join(outside, ".git", "FETCH_HEAD"))


class TestTgPostStateDirResolution:
    """tg-post.sh must not go mute when the per-bot channel dir was never
    provisioned with an .env — it falls back to the default channel token."""

    def _env(self, tmp_path, state_dir_value):
        home = tmp_path / "home"
        default_chan = home / ".claude" / "channels" / "telegram"
        default_chan.mkdir(parents=True)
        (default_chan / ".env").write_text("TELEGRAM_BOT_TOKEN=default-token\n")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _write_exec(str(bin_dir / "curl"), CURL_STUB)
        return _scrubbed_env(
            HOME=str(home),
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            TMPDIR=str(tmp_path),
            CURL_CAPTURE=str(tmp_path / "curl-capture"),
            TELEGRAM_GROUP_CHAT_ID="-100123",
            TELEGRAM_STATE_DIR=state_dir_value.replace("{home}", str(home)),
        )

    def _run(self, env):
        return subprocess.run(
            ["bash", TG_POST, "hello"], env=env, capture_output=True, text=True
        )

    def test_provisioned_dir_is_used(self, tmp_path):
        env = self._env(tmp_path, "{home}/.claude/channels/telegram-mybot")
        chan = tmp_path / "home" / ".claude" / "channels" / "telegram-mybot"
        chan.mkdir(parents=True)
        (chan / ".env").write_text("TELEGRAM_BOT_TOKEN=bot-token\n")
        r = self._run(env)
        assert r.returncode == 0, r.stderr
        assert "hello" in (tmp_path / "curl-capture").read_text()
        assert "falling back" not in r.stderr

    def test_unprovisioned_dir_falls_back_to_default_channel(self, tmp_path):
        env = self._env(tmp_path, "{home}/.claude/channels/telegram-ghost")
        r = self._run(env)
        assert r.returncode == 0, r.stderr
        assert "hello" in (tmp_path / "curl-capture").read_text()
        # Identity switches are observable, not silent.
        assert "falling back" in r.stderr

    def test_no_token_anywhere_still_fails(self, tmp_path):
        env = self._env(tmp_path, "{home}/.claude/channels/telegram-ghost")
        os.remove(os.path.join(env["HOME"], ".claude", "channels", "telegram", ".env"))
        r = self._run(env)
        assert r.returncode == 1
        assert "no TELEGRAM_BOT_TOKEN" in r.stderr

    def test_env_token_wins_over_env_files(self, tmp_path):
        # Bot sessions carry TELEGRAM_BOT_TOKEN in the environment
        # (start-bot.sh's TELEGRAM_TOKEN_ENV_NAME indirection) — tg-post must
        # use it without needing any channel-dir .env on disk.
        env = self._env(tmp_path, "{home}/.claude/channels/telegram-ghost")
        os.remove(os.path.join(env["HOME"], ".claude", "channels", "telegram", ".env"))
        env["TELEGRAM_BOT_TOKEN"] = "env-token"
        r = self._run(env)
        assert r.returncode == 0, r.stderr
        assert "hello" in (tmp_path / "curl-capture").read_text()


class TestBotConfGetPath:
    """bot.conf is written to be sourced; raw readers get literal $HOME /
    $CLAUDLOBBY_ROOT prefixes. bot_conf_get_path expands them at the seam."""

    def _get_path(self, tmp_path, conf_value):
        bot = tmp_path / "bots" / "tbot"
        bot.mkdir(parents=True)
        (bot / "bot.conf").write_text(f'export SOME_PATH="{conf_value}"\n')
        r = subprocess.run(
            [
                "bash",
                "-c",
                f'. "{LIB_COMMON}" && bot_conf_get_path "{bot}" SOME_PATH ""',
            ],
            env=_scrubbed_env(CLAUDLOBBY_ROOT=str(tmp_path)),
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr
        return r.stdout

    def test_expands_leading_home(self, tmp_path):
        got = self._get_path(tmp_path, "$HOME/.claude/channels/telegram-x")
        assert got == os.environ["HOME"] + "/.claude/channels/telegram-x"

    def test_expands_leading_claudlobby_root(self, tmp_path):
        got = self._get_path(tmp_path, "$CLAUDLOBBY_ROOT/state/x")
        assert got == f"{tmp_path}/state/x"

    def test_plain_value_passes_through(self, tmp_path):
        assert self._get_path(tmp_path, "/abs/path") == "/abs/path"


class TestFleetSignalPrimitives:
    def _emit(self, tmp_path, fn, event_type, msg, *, scratch_plane_env):
        h = Harness(tmp_path, behind=0, scratch_plane_env=scratch_plane_env)
        bots_dir = os.path.join(h.root, "runtime", "bots")
        with _serving(h.root, scratch_plane_env) as socket:
            r = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'. "{h.native}/lib-common.sh" && {fn} "{bots_dir}" "{event_type}" "{msg}"',
                ],
                env=h.env(socket=socket),
                capture_output=True,
                text=True,
            )
        assert r.returncode == 0, r.stderr
        return h

    def test_failure_alert_framing_preserved(self, tmp_path, *, scratch_plane_env):
        # emit_failure_alert predates the notice variant; the shared body must
        # keep its wire format byte-identical for existing callers.
        h = self._emit(tmp_path, "emit_failure_alert", "boom_type", "it broke", scratch_plane_env=scratch_plane_env)
        lines = h.captured()
        assert len(lines) == 1
        assert "FLEET ALERT [boom_type]: it broke" in lines[0]
        events = h.events()
        assert '"type":"boom_type"' in events
        assert '"source":"alert"' in events

    def test_notice_framing(self, tmp_path, *, scratch_plane_env):
        h = self._emit(tmp_path, "emit_fleet_notice", "heads_up", "fyi", scratch_plane_env=scratch_plane_env)
        lines = h.captured()
        assert len(lines) == 1
        assert "FLEET NOTICE [heads_up]: fyi" in lines[0]
        assert '"source":"notice"' in h.events()


# tg-post's real rejected-send shape: HTTP 200 with {"ok":false}, which the
# script parses into exit 3 plus a diagnostic on stderr. The success stub
# (TG_STUB) cannot exercise the branch that matters here.
TG_STUB_REJECTED = (
    "#!/bin/bash\n"
    'printf "%s|%s|%s\\n" "$TELEGRAM_GROUP_CHAT_ID" "$TELEGRAM_STATE_DIR" "$1" >> "$TG_CAPTURE"\n'
    'echo "tg-post: send REJECTED — message NOT delivered'
    ' (ok=false; error: Unauthorized)" >&2\n'
    "exit 3\n"
)


class TestCurrencyOutcomeIsLogged:
    """The log must record what DELIVERY actually did, not that an attempt was
    about to be made.

    The defect these pin: notify-behind wrote "notice raised" to the log and
    only then called notify_currency, whose verdict it never read. The two
    artifacts then disagreed — the log a human audits said success while the
    journal carried ALERT-DELIVERY-FAILED — and the only artifact that would
    reveal a dead channel was the one asserting there was nothing wrong.

    Three outcomes, deliberately distinguished, because collapsing any two
    re-creates the bug: delivered, raised-but-undelivered, and suppressed by
    the debounce (which raised nothing at all).
    """

    def _reject(self, h):
        _write_exec(h.native / "tg-post.sh", TG_STUB_REJECTED)

    def test_delivered_send_is_logged_as_delivered(self, tmp_path, *, scratch_plane_env):
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env)
        r = h.run()
        assert r.returncode == 0, r.stderr
        assert len(h.captured()) == 1, "precondition: the send was attempted"
        assert "notice DELIVERED" in h.log()

    def test_rejected_send_is_not_logged_as_delivered(self, tmp_path, *, scratch_plane_env):
        # The headline defect. A dead token must never leave a log line a human
        # would audit as a correctly-escalated notice.
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env)
        self._reject(h)
        r = h.run()
        assert r.returncode == 0, r.stderr
        log = h.log()
        assert "NOT DELIVERED" in log
        assert "notice DELIVERED" not in log
        # The old text is the specific lie; it must not survive anywhere.
        assert "notice raised" not in log

    def test_rejected_send_still_reports_the_distance(self, tmp_path, *, scratch_plane_env):
        # The behind-count is factual regardless of delivery; fixing the
        # outcome clause must not cost the operator the measurement.
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env)
        self._reject(h)
        assert h.run().returncode == 0
        assert "BEHIND" in h.log() and "2" in h.log()

    def test_debounced_tick_is_not_logged_as_raised(self, tmp_path, *, scratch_plane_env):
        # Second run inside the renotify window raises nothing at all. Logging
        # it as a raised notice inflates the apparent escalation count with
        # notices that were never sent.
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env)
        assert h.run().returncode == 0
        first = h.log()
        assert h.run().returncode == 0
        second = h.log()[len(first):]
        assert len(h.captured()) == 1, "precondition: the second tick sent nothing"
        assert "SUPPRESSED" in second
        assert "DELIVERED" not in second

    def test_release_gap_site_reports_its_outcome(self, tmp_path, *, scratch_plane_env):
        # The third site (source_release_gap) carried the same defect and is
        # reached only when a tag sits at HEAD while main has moved.
        h = Harness(tmp_path, behind=2, tag_at_seed="v1.0.0", scratch_plane_env=scratch_plane_env)
        self._reject(h)
        assert h.run().returncode == 0
        log = h.log()
        assert "release-gap notice" in log
        assert "NOT DELIVERED" in log
        assert "notice raised" not in log

    def test_behind_tag_site_reports_its_outcome(self, tmp_path, *, scratch_plane_env):
        # The second site: behind a cut release.
        h = Harness(tmp_path, behind=2, tag_after="v2.0.0", scratch_plane_env=scratch_plane_env)
        self._reject(h)
        assert h.run().returncode == 0
        log = h.log()
        assert "BEHIND TAG v2.0.0" in log
        assert "NOT DELIVERED" in log
        assert "notice raised" not in log


class TestCurrencyOutcomeDoesNotLeak:
    """_ALERT_DELIVERED is a shell global set inside _emit_fleet_signal, so it
    survives across loop iterations. notify_currency must therefore report
    per-call, never whatever the previous repo left behind — otherwise a
    suppressed notice inherits the prior repo's success and the fix reproduces
    the original lie one layer down.
    """

    def _probe(self, tmp_path, script, *, scratch_plane_env):
        h = Harness(tmp_path, behind=0, scratch_plane_env=scratch_plane_env)
        bots_dir = os.path.join(h.root, "runtime", "bots")
        state_dir = os.path.join(h.root, "state", "currency")
        os.makedirs(state_dir, exist_ok=True)
        body = (
            f'. "{h.native}/lib-common.sh"\n'
            f'BOTS_DIR="{bots_dir}"\nSTATE_DIR="{state_dir}"\n' + script
        )
        r = subprocess.run(
            ["bash", "-c", body], env=h.env(), capture_output=True, text=True
        )
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    def test_delivered_then_suppressed_reports_suppressed(self, tmp_path, *, scratch_plane_env):
        out = self._probe(
            tmp_path,
            'notify_currency repoA source_behind 1 "msg A"\n'
            'echo "first=$_CURRENCY_OUTCOME"\n'
            # Same repo+event+distinct: the debounce marker suppresses this one.
            'notify_currency repoA source_behind 1 "msg A"\n'
            'echo "second=$_CURRENCY_OUTCOME"\n',
        scratch_plane_env=scratch_plane_env)
        assert "first=delivered" in out
        assert "second=suppressed" in out

    def test_fired_flag_is_reset_per_call(self, tmp_path, *, scratch_plane_env):
        out = self._probe(
            tmp_path,
            'notify_currency repoA source_behind 1 "msg A"\n'
            'notify_currency repoA source_behind 1 "msg A"\n'
            'echo "fired=$_DEBOUNCE_FIRED"\n',
        scratch_plane_env=scratch_plane_env)
        assert "fired=0" in out


class TestUndeliveredNoticeIsRetried:
    """#900: the debounce marker is what buys silence, so a notice the channel
    rejected must not write it. On 2026-09-11 one did: the marker landed two
    seconds before the send failed, and the next three daily runs matched it
    and sent nothing while the root sat 92 commits behind."""

    def test_rejected_notice_leaves_no_marker_and_the_next_run_sends_again(self, tmp_path, scratch_plane_env):
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env)
        tg_post = h.native / "tg-post.sh"
        marker = os.path.join(h.root, "state", "currency", "root.source_behind")
        _write_exec(tg_post, TG_STUB_REJECTED)
        assert h.run().returncode == 0
        assert not os.path.exists(marker), "a rejected send wrote the debounce marker"
        assert h.run().returncode == 0
        assert len(h.captured()) == 2, "the run after a rejected send did not retry it"
        # Once a send lands, the debounce holds again. The marker appearing
        # here is also what shows the absence above was checked at the right path.
        _write_exec(tg_post, TG_STUB)
        assert h.run().returncode == 0
        assert os.path.exists(marker), "a delivered send left no marker"
        assert h.run().returncode == 0
        assert len(h.captured()) == 3, "a delivered notice was sent again inside the window"

    def test_a_notice_with_no_telegram_target_is_raised_once(self, tmp_path, scratch_plane_env):
        # No Telegram target at all (a new install) never reaches tg-post and
        # records exit 2. No later run can deliver it, so it counts as sent;
        # otherwise every run nudges the manager again (#1825 review).
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env)
        with open(os.path.join(h.root, "runtime", "bots", "tbot", "bot.conf"), "w") as f:
            f.write('export TELEGRAM_STATE_DIR="$HOME/.claude/channels/telegram-tbot"\n')
        assert h.run(serve=True).returncode == 0
        assert '"exit":2' in h.events(), "precondition: no Telegram target resolved"
        assert h.run(serve=True).returncode == 0
        assert h.events().count('"type":"source_behind"') == 1, "a notice with no target was raised again"


class TestCountsFromTheRunningRevision:
    """#2322, #2886: the data root counts from the source revision the host
    runs, never from the root checkout's HEAD. Nothing runs from that checkout
    and nothing pulls it, so its HEAD measured how old an unused checkout was:
    315 commits on one host, where the code it ran lacked 10. On a Git-runtime
    host the revision is the one its runtime reports (`config diff`'s
    data.source_revision); the sealed-release reader before it found no
    interpreter beside the installation's launcher and counted nothing."""

    def _lacks(self, h, ref):
        return int(_git(h.root, "rev-list", "--count", f"{ref}..origin/main"))

    def test_a_stale_root_with_a_current_revision_raises_no_source_behind(
            self, tmp_path, *, scratch_plane_env):
        h = Harness(tmp_path, behind=3, scratch_plane_env=scratch_plane_env)
        h.runs(h.origin_rev())
        r = h.run()
        assert r.returncode == 0, r.stderr
        assert self._lacks(h, "HEAD") == 3, "control: the root checkout is stale"
        assert h.captured() == []
        log = h.log()
        assert f"RUNNING {h.origin_rev()}" in log and "IN SYNC with origin/main" in log, log

    def test_a_revision_behind_main_counts_exactly_the_commits_it_lacks(
            self, tmp_path, *, scratch_plane_env):
        h = Harness(tmp_path, behind=5, scratch_plane_env=scratch_plane_env)
        source = h.origin_rev("HEAD~3")
        h.runs(source)
        r = h.run()
        assert r.returncode == 0, r.stderr
        assert (self._lacks(h, source), self._lacks(h, "HEAD")) == (3, 5)
        (msg,) = h.messages()
        assert "FLEET NOTICE [source_behind]:" in msg, msg
        assert "is 3 commit(s) behind origin/main" in msg, msg
        assert f"runs {source[:8]} (" in msg, msg
        assert "5 commit" not in msg, msg
        # The one read it made: the Git runtime's own, with neither a bot nor a fleet.
        assert h.calls() == [f"--root {os.path.realpath(h.root)} --json config diff"]

    @pytest.mark.parametrize("tag", [None, "v2.0.0"])
    def test_the_notice_names_the_git_update_of_the_commit_it_counted_to(
            self, tag, tmp_path, *, scratch_plane_env):
        h = Harness(tmp_path, behind=2, tag_after=tag, scratch_plane_env=scratch_plane_env)
        if tag:
            _commit(h.origin, "after-the-tag")  # main moves past the release it counts to
        r = h.run()
        assert r.returncode == 0, r.stderr
        (msg,) = h.messages()
        target = h.origin_rev(tag or "HEAD")
        assert f"behind {'release ' + tag if tag else 'origin/main'}" in msg, msg
        assert ("apply with: as the operator, claudlobby --root "
                f"{os.path.realpath(h.root)} host update apply {target}, then host update status") in msg, msg
        assert "host activate" not in msg and "seal" not in msg and "config plan" not in msg, msg

    def test_the_first_run_after_an_update_clears_the_notice(
            self, tmp_path, *, scratch_plane_env):
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env)
        marker = os.path.join(h.root, "state", "currency", "root.source_behind")
        assert h.run().returncode == 0
        assert len(h.captured()) == 1 and os.path.exists(marker), "precondition: notified"
        first = h.log()
        h.runs(h.origin_rev())  # an update to main
        r = h.run()
        assert r.returncode == 0, r.stderr
        second = h.log()[len(first):]
        assert f"RUNNING {h.origin_rev()}" in second and "IN SYNC with origin/main" in second, second
        assert not os.path.exists(marker)
        assert len(h.captured()) == 1
        # Cleared, not merely quiet: the first notice's distance is news again,
        # which a marker left from it would hold back for a week.
        _commit(h.origin, "after-update-0")
        _commit(h.origin, "after-update-1")
        assert h.run().returncode == 0
        assert len(h.captured()) == 2
        assert "is 2 commit(s) behind origin/main" in h.messages()[-1]

    @pytest.mark.parametrize("case, said", [
        ("refused", "cannot be read (claudlobby config diff refused (exit 4): conflict: "
                    "committed Git configuration drift is unavailable)"),
        ("launcher refused", "cannot be read (claudlobby config diff printed no result (exit 6): "
                             "claudlobby: maintenance is active; use host update status or recovery)"),
        ("no revision", "cannot be read (claudlobby config diff answered with no source revision)"),
        ("no CLI", "cannot be read (claudlobby config diff did not run: claudlobby: CLAUDLOBBY_CLI must "
                   "name the composed absolute executable"),
        ("revision not in history", "it runs cccccccc, a commit this checkout does not have"),
    ])
    def test_a_revision_it_cannot_read_is_said_and_nothing_is_counted(
            self, case, said, tmp_path, *, scratch_plane_env):
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env)
        if case == "refused":
            h.answer(_envelope(error=CONFLICT), rc=4)
        elif case == "launcher refused":
            h.answer("", rc=6, stderr="claudlobby: maintenance is active; use host update status or recovery\n")
        elif case == "no revision":
            h.answer(_envelope())
        elif case == "no CLI":
            h.cli = str(tmp_path / "missing" / "claudlobby")
        else:
            h.runs("c" * 40)
        serve = case == "refused"  # one case proves the type lands
        r = h.run(serve=serve)
        assert r.returncode == 0, r.stderr
        (msg,) = h.messages()
        assert "FLEET NOTICE [source_unknown]:" in msg, msg
        assert said in msg, msg
        assert f"not counted — inspect claudlobby --root {os.path.realpath(h.root)} host update status" in msg, msg
        assert "commit(s) behind" not in msg and "2 commit" not in msg, msg
        if serve:
            events = h.events()
            assert '"type":"source_unknown"' in events and "source_behind" not in events

    def test_a_revision_read_that_does_not_answer_in_time_is_said_with_its_bound(
            self, tmp_path, monkeypatch, *, scratch_plane_env):
        # #2907: the read runs under `with_timeout 120`, and the notice names that bound. Waiting
        # 120 s is not the test: TIMEOUT_STAND_IN is first on PATH, records the bound the script
        # asked for and answers the read as timeout(1) does once its bound has passed, exit 124.
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env)
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _write_exec(str(bindir / "timeout"), TIMEOUT_STAND_IN)
        asked = tmp_path / "timeout-asked"
        monkeypatch.setenv("PATH", os.pathsep.join([str(bindir), os.environ["PATH"]]))
        monkeypatch.setenv("TIMEOUT_ASKED", str(asked))
        r = h.run()
        assert r.returncode == 0, r.stderr
        lines = asked.read_text().splitlines() if asked.exists() else []
        assert [line.split(" ", 1)[0] for line in lines if line.endswith(" --json config diff")] == ["120"], lines
        (msg,) = h.messages()
        assert "FLEET NOTICE [source_unknown]:" in msg, msg
        assert "cannot be read (claudlobby config diff did not answer within 120 s)" in msg, msg
        assert f"not counted — inspect claudlobby --root {os.path.realpath(h.root)} host update status" in msg, msg
        assert "commit(s) behind" not in msg and "2 commit" not in msg, msg

    def test_a_revision_read_again_clears_source_unknown(self, tmp_path, *, scratch_plane_env):
        # #2384: the clear of source_unknown, pinned. Left in place, its marker
        # would hold back the next refusal's notice for the re-notify window.
        h = Harness(tmp_path, behind=0, scratch_plane_env=scratch_plane_env)
        marker = os.path.join(h.root, "state", "currency", "root.source_unknown")
        running = h.head()
        h.answer(_envelope(error=CONFLICT), rc=4)
        assert h.run().returncode == 0
        assert len(h.captured()) == 1 and os.path.exists(marker), "precondition: notified"
        h.runs(running)
        assert h.run().returncode == 0
        assert not os.path.exists(marker), "a revision read again left the source_unknown marker"
        assert len(h.captured()) == 1, "in sync: nothing to send"
        h.answer(_envelope(error=CONFLICT), rc=4)
        assert h.run().returncode == 0
        assert len(h.captured()) == 2, "a refusal after the clear was held back"

    @pytest.mark.parametrize("tag", [{"tag_after": "v2.0.0"}, {"tag_at_seed": "v1.0.0"}],
                             ids=["behind-a-tag", "release-gap"])
    def test_the_tag_counts_start_from_the_running_revision_too(
            self, tag, tmp_path, *, scratch_plane_env):
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env, **tag)
        h.runs(h.origin_rev())
        r = h.run()
        assert r.returncode == 0, r.stderr
        assert h.captured() == []
        assert "IN SYNC with origin/main and release v" in h.log()


class TestCountsToTheNewestTestedVersion:
    """A root whose origin is Claudlobby's own repository is behind the newest version that passed every test, not
    behind main. The notice names that version in full: it can be taken whatever ref the installation is from."""

    def _host(self, tmp_path, scratch_plane_env, *, tested, behind=3, address=OWN_SOURCES[0]):
        h = Harness(tmp_path, behind=behind, scratch_plane_env=scratch_plane_env)
        self.name(h, tested)
        _git(h.root, "config", "remote.origin.url", address)
        _git(h.root, "config", f"url.{h.origin}.insteadOf", address)
        return h

    @staticmethod
    def name(h, content):
        if content is None:
            return
        _git(h.origin, "checkout", "--quiet", "--orphan", "naming")
        _git(h.origin, "rm", "-rfq", ".")
        with open(os.path.join(h.origin, "version"), "w") as f:
            f.write(content(h) if callable(content) else content)
        _git(h.origin, "add", "version")
        _git(h.origin, "commit", "-qm", "named")
        _git(h.origin, "branch", "-f", "tested")
        _git(h.origin, "checkout", "--quiet", "main")
        _git(h.origin, "branch", "-D", "naming")

    def test_it_counts_to_that_version_and_names_it_in_full(self, tmp_path, *, scratch_plane_env):
        h = self._host(tmp_path, scratch_plane_env, tested=lambda h: h.origin_rev("main~1") + "\n")
        r = h.run()
        assert r.returncode == 0, r.stderr
        (msg,) = h.messages()
        passed = h.origin_rev("main~1")
        assert f"is 2 commit(s) behind {passed[:8]}, the newest version that passed every test" in msg, msg
        assert f"claudlobby --root {os.path.realpath(h.root)} host update apply {passed}, then host update status" in msg, msg
        assert h.origin_rev("main") not in msg

    @pytest.mark.parametrize("tested", [
        None, "", lambda h: h.head(), lambda h: h.origin_rev("main")[:12], lambda h: "f" * 40,
        lambda h: f"{h.origin_rev('main')}\n{h.head()}\n", lambda h: h.origin_rev("main") + "\n\n", "x" * 500_000],
        ids=["no-branch", "empty", "the-running-one", "short", "unknown", "two", "two-line-ends", "long"])
    def test_it_is_quiet_when_nothing_newer_has_passed(self, tested, tmp_path, *, scratch_plane_env):
        h = self._host(tmp_path, scratch_plane_env, tested=tested)
        r = h.run()
        assert r.returncode == 0, r.stderr
        assert h.captured() == []
        assert "NOTHING NEWER HAS PASSED EVERY TEST — 3 commit(s) on origin/main have not" in h.log(), h.log()
        # And no script error: the daily job would log one each day. Asked of the lookup alone, under the trap that
        # the script sets, because another helper's own error is in the full run's events.
        done = subprocess.run(["bash", "-c", "set -Eeuo pipefail\ntrap 'echo ERROR >&2' ERR\n" + self._lookup() +
                               '\nown_source "$1"\nfound=$(newest_tested "$1" "$2" main)\necho "[$found]"',
                               "-", h.root, h.head()], capture_output=True, text=True)
        assert (done.returncode, done.stdout, done.stderr) == (0, "[]\n", "")

    @staticmethod
    def _lookup():
        with open(SCRIPT) as f:
            source = f.read()
        return source[source.index("own_source() {"):source.index("# update_hint <repo> <ref>")]

    def test_the_update_clears_the_notice(self, tmp_path, *, scratch_plane_env):
        h = self._host(tmp_path, scratch_plane_env, tested=lambda h: h.origin_rev("main~1") + "\n")
        marker = os.path.join(h.root, "state", "currency", "root.source_behind")
        assert h.run().returncode == 0
        assert os.path.exists(marker), "precondition: notified"
        h.runs(h.origin_rev("main~1"))
        assert h.run().returncode == 0
        assert not os.path.exists(marker) and len(h.captured()) == 1

    def test_the_script_knows_the_same_sources_as_the_updater(self, tmp_path):
        """One rule in two languages: `_OWN_SOURCE` in git_update.py and `own_source` here."""
        body = self._lookup()
        _git(tmp_path, "init", "--quiet")
        known = []
        for url in (*OWN_SOURCES, *OTHER_SOURCES):
            _git(tmp_path, "config", "remote.origin.url", url)
            done = subprocess.run(["bash", "-c", f"set -euo pipefail\n{body}\nif own_source \"$1\"; then echo own; fi",
                                   "-", str(tmp_path)], capture_output=True, text=True, check=True)
            known += [url] if done.stdout == "own\n" else []
        assert known == OWN_SOURCES


class TestAPlainDataFolder:
    """#4144: a managed installation keeps its data in a plain folder. Its code is INSTALL/src, a checkout with no
    `origin`, and preparation.json names the source it came from. The job skipped such a computer every day."""

    def _host(self, tmp_path, scratch_plane_env, *, behind=2, ref="main", **record):
        h = Harness(tmp_path, behind=behind, scratch_plane_env=scratch_plane_env)
        self.code = h.installation / "src"
        self.code.mkdir()
        _git(self.code, "init", "--quiet", ".")
        _git(self.code, "fetch", "--quiet", "--no-tags", h.root, "HEAD")
        _git(self.code, "checkout", "--quiet", "--detach", "FETCH_HEAD")
        shutil.rmtree(os.path.join(h.root, ".git"))
        (h.installation / "preparation.json").write_text(json.dumps({
            "complete": True, "installation": str(h.installation), "data_root": h.root,
            "remote": h.origin, "ref": ref, **record}))
        env = h.env
        h.env = lambda **kw: {**env(**kw), "CLAUDLOBBY_INSTALLATION": str(h.installation)}
        return h

    def _files(self):
        return {str(p): p.stat().st_mtime_ns for p in self.code.rglob("*")}

    @pytest.mark.parametrize("ref", ["main", "refs/heads/main", "a-commit", "refs/tags/v1", "release/1"])
    def test_a_newer_version_is_named_and_the_installation_is_only_read(self, ref, tmp_path, *, scratch_plane_env):
        h = self._host(tmp_path, scratch_plane_env, ref="f" * 40 if ref == "a-commit" else ref)
        _git(h.origin, "checkout", "--quiet", "-b", "release/1", "main~1")
        _git(h.origin, "checkout", "--quiet", "main")
        before = self._files()
        r = h.run()
        assert r.returncode == 0, r.stderr
        count, branch = (1, ref) if ref == "release/1" else (2, "main")
        (msg,) = h.messages()
        assert "FLEET NOTICE [source_behind]:" in msg and "root on " in msg, msg
        assert f"is {count} commit(s) behind origin/{branch}" in msg, msg
        assert msg.endswith(f"claudlobby --root {os.path.realpath(h.root)} host update apply {h.origin_rev(branch)}, "
                            "then host update status"), msg
        assert self._files() == before, "the managed checkout was written to"
        assert not os.path.exists(os.path.join(h.root, ".git"))

    def test_the_newest_tested_version_counts_and_the_update_clears_it(self, tmp_path, *, scratch_plane_env):
        h = self._host(tmp_path, scratch_plane_env, behind=3, remote=OWN_SOURCES[0])
        config = tmp_path / "gitconfig"
        _git(tmp_path, "config", "--file", str(config), f"url.{h.origin}.insteadOf", OWN_SOURCES[0])
        env = h.env
        h.env = lambda **kw: {**env(**kw), "GIT_CONFIG_GLOBAL": str(config)}
        TestCountsToTheNewestTestedVersion.name(h, lambda h: h.origin_rev("main~1") + "\n")
        assert h.run().returncode == 0
        (msg,) = h.messages()
        passed = h.origin_rev("main~1")
        assert f"is 2 commit(s) behind {passed[:8]}, the newest version that passed every test" in msg, msg
        _git(self.code, "fetch", "--quiet", h.origin, passed)
        _git(self.code, "checkout", "--quiet", "--detach", passed)
        h.runs(passed)
        assert h.run().returncode == 0
        assert len(h.messages()) == 1 and "NOTHING NEWER HAS PASSED EVERY TEST" in h.log(), h.log()

    def test_a_current_version_is_quiet(self, tmp_path, *, scratch_plane_env):
        h = self._host(tmp_path, scratch_plane_env, behind=0)
        r = h.run()
        assert r.returncode == 0, r.stderr
        assert h.messages() == [] and "[root] IN SYNC with origin/main" in h.log(), h.log()
        assert "script_error" not in h.events(), h.events()

    @pytest.mark.parametrize("record", [{"complete": False}, {"data_root": "/elsewhere"}, {"remote": "--upload-pack=x"}])
    def test_a_record_it_cannot_use_is_said(self, record, tmp_path, *, scratch_plane_env):
        h = self._host(tmp_path, scratch_plane_env, **record)
        r = h.run()
        assert r.returncode == 0, r.stderr
        (msg,) = h.messages()
        assert "FLEET NOTICE [source_unknown]:" in msg and "cannot be read" in msg and "behind" not in msg, msg

    @staticmethod
    def _sibling(h, tmp_path):
        """One tool of the same organization beside it, one commit behind."""
        lib = h.native / "lib-common.sh"
        sibling_origin, sibling = tmp_path / "sibling-origin", tmp_path / "sibling"
        sibling_origin.mkdir()
        _git(sibling_origin, "init", "-b", "main")
        _commit(sibling_origin, "seed")
        subprocess.run(GIT + ["clone", str(sibling_origin), str(sibling)], check=True, capture_output=True)
        _git(sibling, "config", "remote.origin.url", "https://github.invalid/testorg/sibling.git")
        _git(sibling, "config", f"url.{sibling_origin}.insteadOf", "https://github.invalid/testorg/sibling.git")
        _commit(sibling_origin, "ahead")
        lib.write_text(lib.read_text() + f"\n_editable_project_locations() {{ printf '%s\\n' '{sibling}'; }}\n")

    @staticmethod
    def _link(h, how):
        """The website's link as core keeps it."""
        if how == "never":
            return
        ensure_host_uid(Path(h.root) / "state")
        plane = Path(h.root) / "state" / "plane"
        plane.mkdir(exist_ok=True)
        plane.chmod(0o700)
        store = OwnerAccess.initialize(Path(h.root))
        if how in ("linked", "taken-away"):
            person = PrincipalRef("test-verifier", "human-001")
            grant = store.confirm_pairing(store.begin_pairing(person).token, expected_principal=person)
            assert store.current_grant().active
            if how == "taken-away":
                store.revoke_owner(expected_revision=grant.revision)
        elif how == "unreadable":
            store.path.write_text("not a database")

    @pytest.mark.parametrize("how, quiet", [
        ("linked", True), ("unreadable", True), ("never", False), ("prepared-only", False), ("taken-away", False)])
    @pytest.mark.parametrize("record", [{}, {"complete": False}], ids=["behind", "no-record"])
    def test_a_computer_that_the_website_updates_gets_no_notice_about_claudlobby(
            self, how, quiet, record, tmp_path, *, scratch_plane_env):
        h = self._host(tmp_path, scratch_plane_env, **record)
        self._link(h, how)
        r = h.run()
        assert r.returncode == 0, r.stderr
        assert ("the website offers this computer's updates" in h.log()) is quiet, h.log()
        assert len(h.messages()) == (0 if quiet else 1), h.messages()

    def test_a_linked_computer_still_hears_of_the_tools_beside_it(self, tmp_path, *, scratch_plane_env):
        h = self._host(tmp_path, scratch_plane_env, remote="https://github.invalid/testorg/claudlobby.git")
        self._sibling(h, tmp_path)
        self._link(h, "linked")
        r = h.run()
        assert r.returncode == 0, r.stderr
        (msg,) = h.messages()
        assert "sibling on " in msg and "[root] FETCH FAILED" not in h.log(), h.log()

    def test_a_linked_computer_whose_data_folder_is_a_checkout_is_told_as_before(self, tmp_path, *, scratch_plane_env):
        h = Harness(tmp_path, behind=2, scratch_plane_env=scratch_plane_env)
        self._link(h, "linked")
        assert h.run().returncode == 0
        (msg,) = h.messages()
        assert "is 2 commit(s) behind origin/main" in msg, msg

    def test_a_source_that_does_not_answer_is_evidenced_and_the_siblings_are_still_looked_at(
            self, tmp_path, *, scratch_plane_env):
        h = self._host(tmp_path, scratch_plane_env, remote="https://github.invalid/testorg/claudlobby.git")
        self._sibling(h, tmp_path)
        r = h.run(serve=True)
        assert r.returncode == 0, r.stderr
        assert "[root] FETCH FAILED" in h.log() and '"type":"script_error"' in h.events()
        (msg,) = h.messages()
        assert "sibling on " in msg and "is 1 commit(s) behind origin/main" in msg, msg


class TestTheGitRuntimeRead:
    """The read end to end (#2886): the real CLI's `config diff` against a
    committed Git runtime (tests/fixtures/current_runtime.py), reached through
    INSTALL/bin/claudlobby with no interpreter beside it, the layout the issue
    reported. Here the launcher execs the test CLI, so the installation's
    checkout, its committed configuration and the read are production's; the
    stand-in CLI of the tests above prints the envelope this read prints.

    The data root is a checkout as well, as on a host converted from sealed
    releases: origin holds the installation's history and the commits beyond
    the revision it runs, and the root's files are left as the runtime wrote
    them."""

    def _host(self, current_runtime, test_cli, tmp_path, *, behind, plain=False):
        root, installation, _, _ = current_runtime
        revision = installation.preflight()
        branch = _git(installation.source, "symbolic-ref", "--short", "HEAD")
        origin = tmp_path / "origin"
        _git(tmp_path, "clone", "--quiet", str(installation.source), str(origin))
        for i in range(behind):
            _commit(str(origin), f"ahead-{i}")
        if plain:
            (installation.directory / "preparation.json").write_text(json.dumps({
                "complete": True, "installation": str(installation.directory), "data_root": str(root),
                "remote": str(origin), "ref": branch}))
        else:
            _git(root, "init", "--quiet")
            _git(root, "config", "maintenance.auto", "false")
            _git(root, "remote", "add", "origin", str(origin))
            _git(root, "fetch", "--quiet", "origin")
            _git(root, "update-ref", f"refs/heads/{branch}", revision)
            _git(root, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
            _git(root, "remote", "set-head", "origin", branch)
        _write_exec(installation.cli, f'#!/bin/sh\nexec "{test_cli}" "$@"\n')
        assert not os.path.exists(installation.bin / "python"), "precondition: no interpreter beside it"
        native = _native_fixture(tmp_path, "notify-behind.sh")
        bot = root / "runtime" / "bots" / "tbot"
        bot.mkdir(parents=True, exist_ok=True)
        (bot / "bot.conf").write_text('export TELEGRAM_GROUP_CHAT_ID="-100123"\n'
                                      'export TELEGRAM_STATE_DIR="$HOME/.claude/channels/telegram-tbot"\n')
        return root, installation, revision, branch, origin, native

    def _run(self, root, installation, native, tmp_path, scratch_plane_env):
        capture = tmp_path / "tg-capture"
        env = _scrubbed_env(TG_CAPTURE=str(capture), CLAUDLOBBY_CLI=str(installation.cli),
                            CLAUDLOBBY_INSTALLATION=str(installation.directory),
                            **scratch_plane_env(root))
        r = subprocess.run(["bash", str(native / "notify-behind.sh")], env=env,
                           capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, r.stderr
        sent = capture.read_text().splitlines() if capture.exists() else []
        log = (root / "state" / "notify-behind.log").read_text()
        return [line.split("|", 2)[2] for line in sent if line.strip()], log

    @pytest.mark.parametrize("plain", [False, True], ids=["converted", "plain-data-folder"])
    def test_a_git_runtime_root_counts_the_commits_its_revision_lacks(
            self, plain, current_runtime, test_cli, tmp_path, *, scratch_plane_env):
        root, installation, revision, branch, origin, native = self._host(
            current_runtime, test_cli, tmp_path, behind=3, plain=plain)
        messages, log = self._run(root, installation, native, tmp_path, scratch_plane_env)
        assert f"RUNNING {revision}" in log, log
        (msg,) = messages
        assert "FLEET NOTICE [source_behind]:" in msg, msg
        assert f"runs {revision[:8]} (" in msg and f"is 3 commit(s) behind origin/{branch}" in msg, msg
        assert f"host update apply {_git(origin, 'rev-parse', 'HEAD')}, then host update status" in msg, msg

    def test_an_installation_its_configuration_does_not_match_is_said_and_not_counted(
            self, current_runtime, test_cli, tmp_path, *, scratch_plane_env):
        root, installation, revision, branch, origin, native = self._host(
            current_runtime, test_cli, tmp_path, behind=3)
        _commit(str(installation.source), "moved-by-hand")  # HEAD is no longer what was committed
        messages, log = self._run(root, installation, native, tmp_path, scratch_plane_env)
        (msg,) = messages
        assert "FLEET NOTICE [source_unknown]:" in msg, msg
        assert ("the source revision this host runs cannot be read (claudlobby config diff refused "
                "(exit 4): conflict: committed Git configuration drift is unavailable)") in msg, msg
        assert "host update status" in msg and "commit(s) behind" not in msg, msg
        assert "RUNNING REVISION UNKNOWN" in log, log
