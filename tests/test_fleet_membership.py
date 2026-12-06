"""Fleet-membership gating for supervision scripts (#419, extends #418).

``parse_fleet_bots`` + ``bot_in_fleet`` (lib-common.sh) are the single shared
filter every fleet supervision sweep uses to skip stale/cross-fleet runtime-dir
residue. #418 wired ``keepalive-all`` + ``fleet-pulse``; #419 wires
``weekly-worker-restart``, ``reload-fleet``, and ``git-pull-all`` so a departed
bot's leftover runtime dir is never bounced, marked, or resurrected.

These tests pin:
- the shared predicate (declared-bot parsing + membership, incl. the empty-list →
  "declared" root-mode fallback every script relies on), and
- ``git-pull-all``'s path-derived guard end-to-end — the trickiest of the three
  because it receives an explicit projects path (from a stale per-bot cron entry)
  rather than globbing, and its log-dir ``mkdir`` is what resurrected the orphan.

CI runs pytest only, so the bash logic is exercised via subprocess — without this
wrapper it would be untested in CI. ``weekly-worker-restart`` / ``reload-fleet``
drive spin-up / tmux / claudlobby and are validated empirically (see PR); their
loop gate is the same one-line predicate proven here.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LIB_COMMON = REPO_ROOT / "claudlobby/_runtime_scripts" / "lib-common.sh"
GIT_PULL_ALL = REPO_ROOT / "claudlobby/_runtime_scripts" / "git-pull-all.sh"


def _run(snippet: str, *args: str) -> tuple[str, int]:
    """Source lib-common.sh, run a snippet with positional args $2.., return (stdout, rc)."""
    proc = subprocess.run(
        ["bash", "-c", f'. "$1"; {snippet}', "_", str(LIB_COMMON), *args],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip(), proc.returncode


def _make_fleet(
    root: Path, fleet: str, declared: list[str], present: list[str]
) -> Path:
    """Build <root>/local/<fleet>/{fleet.yaml, runtime/bots/<present>/}.

    ``declared`` lands in fleet.yaml (``bots:`` at 2-space, bot keys at 4-space,
    matching the documented schema parse_fleet_bots keys off). ``present`` are the
    runtime-dir residue dirs on disk — which may differ from declared (a departed
    bot leaves a dir behind but is dropped from fleet.yaml). Only the directory
    needs to exist: no code path here sources bot.conf (parse_fleet_bots reads
    fleet.yaml; git-pull-all's guard checks the path + fleet.yaml).
    """
    fdir = root / "local" / fleet
    bots = fdir / "runtime" / "bots"
    bots.mkdir(parents=True)
    lines = ["fleet:", f"  name: {fleet}", "  bots:"]
    for b in declared:
        lines += [f"    {b}:", "      expertise: [x]"]
    (fdir / "fleet.yaml").write_text("\n".join(lines) + "\n")
    for b in present:
        (bots / b).mkdir(parents=True)
    return fdir


class TestParseFleetBots:
    """fleet.yaml is the authoritative roster; missing file → empty (root-mode)."""

    def test_lists_declared_bots(self, tmp_path):
        fdir = _make_fleet(tmp_path, "demo", ["alex", "ari"], present=[])
        out, rc = _run('parse_fleet_bots "$2"', str(fdir / "fleet.yaml"))
        assert rc == 0
        assert out.split() == ["alex", "ari"]

    def test_missing_file_is_empty(self, tmp_path):
        out, rc = _run('parse_fleet_bots "$2"', str(tmp_path / "nope.yaml"))
        assert rc == 0
        assert out == ""

    def test_ignores_non_bot_keys(self, tmp_path):
        fdir = _make_fleet(tmp_path, "demo", ["alex"], present=[])
        out, _ = _run('parse_fleet_bots "$2"', str(fdir / "fleet.yaml"))
        names = out.split()
        assert names == ["alex"]  # not 'name', 'fleet', 'bots', or 'expertise'


class TestBotInFleet:
    """Membership predicate; empty list → declared (preserves pre-fleet.yaml behavior)."""

    def test_member(self):
        _, rc = _run('bot_in_fleet "$2" "$3"', "alex", "alex\nari")
        assert rc == 0

    def test_non_member(self):
        _, rc = _run('bot_in_fleet "$2" "$3"', "worker-2", "alex\nari")
        assert rc == 1

    def test_empty_list_is_declared(self):
        _, rc = _run('bot_in_fleet "$2" "$3"', "worker-2", "")
        assert rc == 0

    def test_exact_line_match_not_substring(self):
        # grep -qx: 'al' must not match 'alex'
        _, rc = _run('bot_in_fleet "$2" "$3"', "al", "alex\nari")
        assert rc == 1

    # A long roster (#2428). bot_in_fleet piped the roster into grep -qx, which
    # exits at its first match; the roster lines still to be written then met a
    # closed pipe, and pipefail (set by lib-common) read a declared bot as
    # undeclared (rc 141). A pipe holds 64 KiB to 256 KiB, and 100k lines of 13
    # bytes outlast it on every host. The roster is built inside bash, since
    # 1.3 MB cannot ride argv (E2BIG). $2 is the first line, $3 the last, $4
    # the bot asked about.
    _LONG_ROSTER = (
        "roster=$(awk -v first=\"$2\" -v last=\"$3\" "
        "'BEGIN { print first; for (i = 0; i < 100000; i++) printf \"filler%06d\\n\", i; print last }'); "
        'bot_in_fleet "$4" "$roster"'
    )

    def test_member_first_in_a_long_roster(self):
        _, rc = _run(self._LONG_ROSTER, "first-bot", "last-bot", "first-bot")
        assert rc == 0

    def test_member_last_in_a_long_roster(self):
        # Control: grep reads the whole roster before its match, so the pipe
        # never closes early; this passed before the fix too.
        _, rc = _run(self._LONG_ROSTER, "first-bot", "last-bot", "last-bot")
        assert rc == 0


class TestGitPullAllFleetGuard:
    """A stale per-bot cron entry for a departed bot must not resurrect its dir."""

    def _run_script(self, root: Path, projects: Path) -> subprocess.CompletedProcess:
        env = {**os.environ, "CLAUDLOBBY_ROOT": str(root)}
        return subprocess.run(
            [str(GIT_PULL_ALL), str(projects)],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_departed_bot_dir_not_resurrected(self, tmp_path):
        # fleet declares 'alex'; 'worker-2' departed (no runtime dir) but its git-pull
        # cron entry persists. The guard must exit before the log-dir mkdir.
        _make_fleet(tmp_path, "demo", declared=["alex"], present=[])
        worker_2_projects = (
            tmp_path / "local" / "demo" / "runtime" / "bots" / "worker-2" / "projects"
        )
        assert not worker_2_projects.parent.exists()
        proc = self._run_script(tmp_path, worker_2_projects)
        assert proc.returncode == 0
        assert not worker_2_projects.parent.exists(), (
            "git-pull-all resurrected a departed bot's runtime dir"
        )

    def test_declared_bot_proceeds(self, tmp_path):
        _make_fleet(tmp_path, "demo", declared=["alex"], present=["alex"])
        alex_projects = (
            tmp_path / "local" / "demo" / "runtime" / "bots" / "alex" / "projects"
        )
        alex_projects.mkdir()
        proc = self._run_script(tmp_path, alex_projects)
        assert proc.returncode == 0
        # proceeded past the guard → log dir created next to projects/
        assert (alex_projects.parent / "git-pull.log").exists()

    def test_generic_non_fleet_path_proceeds(self, tmp_path):
        # A plain repo dir (not .../runtime/bots/<bot>/projects) bypasses the guard.
        repos = tmp_path / "myrepos"
        repos.mkdir()
        proc = self._run_script(tmp_path, repos)
        assert proc.returncode == 0
        assert (tmp_path / "git-pull.log").exists()  # LOG = dirname(repos)/git-pull.log

    def test_selected_status_distinguishes_updated_unchanged_dirty_and_failed(self, tmp_path):
        _make_fleet(tmp_path, "demo", declared=["alex"], present=["alex"])
        projects = tmp_path / "local/demo/runtime/bots/alex/projects"
        for name in ("updated", "unchanged", "dirty", "failed"):
            (projects / name / ".git").mkdir(parents=True)
        outside = tmp_path / "outside"
        (outside / ".git").mkdir(parents=True)
        (projects / "redirected").symlink_to(outside, target_is_directory=True)
        bindir = tmp_path / "bin"
        bindir.mkdir()
        git = bindir / "git"
        git.write_text("""#!/bin/bash
[ "$1" = --no-optional-locks ] && shift
if [ "$1" = -C ]; then repo=$2; shift 2; else repo=$PWD; fi
name=$(basename "$repo")
case "$1" in
  rev-parse) [ -e "$repo/.pulled" ] && echo after || echo before ;;
  status) if [ "$name" = dirty ]; then echo ' M local-file'; fi ;;
  symbolic-ref) echo main ;;
  rev-list) echo 0 ;;
  pull) [ "$2" = --ff-only ] || exit 9
        [ "$name" = failed ] && exit 1
        [ "$name" = updated ] && : > "$repo/.pulled"
        echo ok ;;
  *) exit 9 ;;
esac
""")
        git.chmod(0o755)
        env = {**os.environ, "CLAUDLOBBY_ROOT": str(tmp_path),
               "PATH": f"{bindir}:{os.environ['PATH']}"}
        result = subprocess.run([str(GIT_PULL_ALL), str(projects), "--status-nul"],
                                capture_output=True, env=env, timeout=30)
        assert result.returncode == 1, result.stderr
        assert result.stdout.split(b"\0") == [
            b"git-pull-all-v1", b"dirty", b"skipped_dirty", b"failed", b"failed",
            b"redirected", b"skipped_redirected",
            b"unchanged", b"unchanged", b"updated", b"updated", b""]
        assert (projects / "updated/.pulled").exists()
        assert not (projects / "dirty/.pulled").exists()
        assert not (outside / ".pulled").exists()
