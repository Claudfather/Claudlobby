"""A harness instrument that cannot make its temporary directory removes nothing.

On 2026-11-21 a full disk caused mktemp to return no path. Bash's cd "" left
a rehearsal in its starting directory, so the EXIT trap deleted a checkout.
Exercise both instruments without starting a service and test the Python
owner with a recording remover for every protected target.
"""

from __future__ import annotations

import errno
import os
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from claudlobby.plane.daemon import MAX_SOCKET_PATH_BYTES, socket_path
from harness import scratch_dir as scratch
from tests.conftest import constructed_env

REPO = Path(__file__).resolve().parents[1]
PLANE = "harness/rehearse-plane-durability.sh"
AB = "harness/ab-comms-eval.sh"
ALSO_STOP = [
    (PLANE, (), "tmp."),
    (AB, ("--dry-run",), "ab-comms-eval."),
    (AB, ("--dry-run",), "ab-comms-eval-sock."),
    ("tests/test_alert_recipient.sh", (), None),
    ("tests/test_err_trap_errtrace.sh", (), None),
    ("library/skills/gitguardian/test.sh", (), None),
]


def _stub(directory: Path, name: str, body: str) -> None:
    stub = directory / name
    stub.write_text("#!/bin/bash\n" + body)
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)


# Run the real Python entry point with just the allocation fault injected.
# Redirect A/B's fixed /tmp templates into this test's private TMPDIR so
# even a successful first allocation stays disposable if the second fails.
_FAULT = """
import errno, os, runpy, sys, tempfile
from pathlib import Path

sys.argv = sys.argv[1:]
if sys.argv[1] != "make":
    Path(os.environ["UNEXPECTED"]).touch()
    sys.exit(99)
if len(sys.argv) > 2:
    sys.argv[2] = str(Path(os.environ["TMPDIR"]) / Path(sys.argv[2]).name)

def full_disk(*, prefix, dir):
    raise OSError(errno.ENOSPC, "No space left on device")

if len(sys.argv) == 2 or Path(sys.argv[2]).name.startswith(os.environ["FAIL_PREFIX"]):
    tempfile.mkdtemp = full_disk
runpy.run_path(sys.argv[0], run_name="__main__")
"""


@pytest.mark.parametrize(
    "script, arguments, fails_for",
    ALSO_STOP,
    ids=[
        c[0] + ("-socket" if c[2] == "ab-comms-eval-sock." else "") for c in ALSO_STOP
    ],
)
def test_a_script_that_cannot_make_its_temporary_directory_stops_there(
    script, arguments, fails_for, tmp_path
):
    stand_ins = tmp_path / "bin"
    started_in, under_test = tmp_path / "started-in", tmp_path / "checkout-under-test"
    for directory in stand_ins, started_in, under_test:
        directory.mkdir()
    (started_in / "kept.txt").write_text("kept\n")
    (stand_ins / "dirname").symlink_to(shutil.which("dirname"))
    if script == PLANE:
        _stub(stand_ins, "uname", "echo Linux\n")
    if fails_for:
        _stub(
            stand_ins,
            "python3",
            f'shift\nexec "{sys.executable}" -I -c {shlex.quote(_FAULT)} "$@"\n',
        )
        for tool in ("pkill", "tmux", "claude"):
            _stub(stand_ins, tool, ': > "$UNEXPECTED"\nexit 99\n')
    else:
        _stub(
            stand_ins, "mktemp", 'echo "mktemp: No space left on device" >&2\nexit 1\n'
        )
    # A/B sources lib-common and needs its normal tools for the private
    # _LC_TMPDIR. Its independent EXIT hook owns that one directory.
    path = f"{stand_ins}:{os.environ['PATH']}" if script == AB else stand_ins
    unexpected = tmp_path / "unexpected"
    result = subprocess.run(
        [shutil.which("bash"), str(REPO / script), *arguments],
        cwd=started_in,
        env=constructed_env(
            PATH=path,
            CLAUDLOBBY_ROOT=under_test,
            TMPDIR=tmp_path,
            UNEXPECTED=unexpected,
            FAIL_PREFIX=fails_for,
        ),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert "No space left on device" in result.stderr
    assert "Nothing was removed" in result.stderr
    assert sorted(p.name for p in started_in.iterdir()) == ["kept.txt"]
    assert not any(under_test.iterdir())
    assert not unexpected.exists()
    if fails_for == "ab-comms-eval-sock.":
        (made,) = tmp_path.glob("ab-comms-eval.*")
        assert (made / scratch.MARKER).is_file()


def test_plane_preflight_refusal_cleans_its_physical_tmpdir_after_cd(tmp_path):
    """Stop at the import check, before any daemon, sampler or process cleanup."""
    _plane_preflight(tmp_path, use_venv=True)


def test_plane_preflight_uses_path_python_if_no_checkout_venv(tmp_path):
    _plane_preflight(tmp_path, use_venv=False)


def _plane_preflight(tmp_path, *, use_venv):
    stand_ins = tmp_path / "bin"
    arm = tmp_path / "arm"
    base = tmp_path / "scratch space"
    alias = tmp_path / "alias"
    alias.symlink_to(base)
    for directory in stand_ins, arm / ".venv/bin", base:
        directory.mkdir(parents=True)
    _stub(stand_ins, "uname", "echo Linux\n")
    (stand_ins / "dirname").symlink_to(shutil.which("dirname"))
    # Only one Python is available, with a relative name before the cd.
    # Exercise both real helper calls but refuse the checkout import.
    _stub(
        arm / ".venv/bin" if use_venv else stand_ins,
        "python" if use_venv else "python3",
        f'if [ "$1" = -I ]; then exec "{sys.executable}" "$@"; fi\n'
        'echo "/wrong-checkout/claudlobby"\n',
    )
    result = subprocess.run(
        [shutil.which("bash"), str(REPO / PLANE)],
        cwd=tmp_path,
        env=constructed_env(PATH="bin", CLAUDLOBBY_ROOT=arm.name, TMPDIR=alias),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 2, result.stderr
    assert "imports claudlobby from '/wrong-checkout/claudlobby'" in result.stderr
    assert alias.is_symlink() and not list(base.iterdir())


@pytest.fixture
def recording_rm(monkeypatch):
    calls = []

    def record(path, **kwargs):
        calls.append(path)
        raise AssertionError(f"unexpected removal of {path}")

    record.avoids_symlink_attacks = True
    monkeypatch.setattr(shutil, "rmtree", record)
    monkeypatch.setattr(os, "unlink", record)
    monkeypatch.setattr(os, "rmdir", record)
    return calls


def _path(receipt: str) -> Path:
    return Path(receipt.partition(" ")[2])


class TestScratchDir:
    def test_plane_resolves_relative_tmpdir_before_leaving_the_start(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("TMPDIR", "my temp")
        base = tmp_path / "my temp"
        base.mkdir()
        receipt = scratch.make()
        assert _path(receipt).parent == base.resolve()
        monkeypatch.chdir(tmp_path.parent)
        assert scratch.remove(receipt) == 0
        assert not list(base.iterdir())

    def test_plane_scratch_keeps_the_mktemp_socket_budget(self, tmp_path, monkeypatch):
        alias = tmp_path / "alias"
        physical = tmp_path.resolve() / "physical scratch space"
        physical.mkdir()
        alias.symlink_to(physical)
        monkeypatch.setenv("TMPDIR", str(alias))
        receipt = scratch.make()
        sock = socket_path(_path(receipt) / "root")
        # Model the longest physical TMPDIR that fit with mktemp -d
        # (tmp. plus ten characters), regardless of pytest's own path.
        previous = "tmp.XXXXXXXXXX/root/state/plane/ingest.sock"
        budget = MAX_SOCKET_PATH_BYTES - len(previous) - 1
        suffix = os.fsencode(sock.relative_to(physical))
        assert budget + 1 + len(suffix) <= MAX_SOCKET_PATH_BYTES
        assert scratch.remove(receipt) == 0 and not list(physical.iterdir())

    def test_it_names_a_new_physical_directory(self, tmp_path, monkeypatch):
        link = tmp_path / "alias"
        link.symlink_to(tmp_path)
        monkeypatch.setenv("TMPDIR", str(link))
        receipt = scratch.make()
        made = _path(receipt)
        assert made.is_dir() and made == made.resolve()
        assert made.parent == tmp_path.resolve()
        assert stat.S_IMODE(made.stat().st_mode) == 0o700
        assert scratch.remove(receipt) == 0 and not made.exists()

    def test_it_passes_a_template_to_mktemp(self, tmp_path):
        base = tmp_path / "a base with spaces"
        base.mkdir()
        made = _path(scratch.make(str(base / "named.XXXXXX")))
        assert made.is_dir() and made.parent == base.resolve()
        assert made.name.startswith("named.")

    def test_a_failed_mktemp_stops_the_script(
        self, tmp_path, monkeypatch, capsys, recording_rm
    ):
        def fail(*args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setattr(scratch.tempfile, "mkdtemp", fail)
        assert scratch.main(["make"]) == 3
        out = capsys.readouterr()
        assert not out.out and not recording_rm
        assert "No space left on device" in out.err and "Nothing was removed" in out.err

    def test_a_failed_marker_stops_the_script(
        self, tmp_path, monkeypatch, capsys, recording_rm
    ):
        original = Path.open

        def full(self, *args, **kwargs):
            if self.name == scratch.MARKER:
                raise OSError(errno.ENOSPC, "No space left on device")
            return original(self, *args, **kwargs)

        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setattr(Path, "open", full)
        assert scratch.main(["make"]) == 3
        out = capsys.readouterr()
        assert not out.out and not recording_rm
        assert "No space left on device" in out.err and "Nothing was removed" in out.err

    @pytest.mark.parametrize(
        "printed",
        [
            "",
            "/nonexistent/claudlobby-scratch-dir-test",
            ".",
            "child",
            "{here}",
            "{other}",
            "{link}",
            "{file}",
            "/",
        ],
        ids=[
            "nothing",
            "a-missing-path",
            "the-current-directory",
            "relative",
            "current-absolute",
            "unrelated",
            "symlink",
            "file",
            "root",
        ],
    )
    def test_a_mktemp_that_exits_zero_without_a_new_directory_stops_the_script(
        self, tmp_path, printed, monkeypatch, capsys, recording_rm
    ):
        here, other = tmp_path / "here", tmp_path / "unrelated"
        (here / "child").mkdir(parents=True)
        other.mkdir()
        link, regular = tmp_path / "link", tmp_path / "file"
        link.symlink_to(other)
        regular.touch()
        monkeypatch.chdir(here)
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        bogus = printed.format(here=here, other=other, link=link, file=regular)
        monkeypatch.setattr(scratch.tempfile, "mkdtemp", lambda **kwargs: bogus)
        assert scratch.main(["make"]) == 3
        out = capsys.readouterr()
        assert not out.out and not recording_rm
        assert "Nothing was removed" in out.err
        assert not list(tmp_path.rglob(scratch.MARKER))


class TestScratchRemove:
    @pytest.fixture
    def places(self, tmp_path, monkeypatch):
        here, home = tmp_path / "here", tmp_path / "home"
        (here / "child").mkdir(parents=True)
        home.mkdir()
        (tmp_path / "link-to-here").symlink_to(here)
        monkeypatch.chdir(here)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        return here, home

    @pytest.mark.parametrize(
        "target, why",
        [
            ("", "the path is empty"),
            ("child", "the path is relative"),
            (".", "the path is relative"),
            ("{here}", "the current directory"),
            ("{here}/", "the current directory"),
            ("{tmp}/link-to-here", "the current directory"),
            ("{tmp}", "the current directory"),
            ("{home}", "the home directory"),
        ],
        ids=[
            "empty",
            "relative",
            "dot",
            "current",
            "current-with-a-slash",
            "link-to-current",
            "holds-current-and-home",
            "home",
        ],
    )
    def test_it_refuses(self, tmp_path, places, recording_rm, target, why, capsys):
        here, home = places
        target = target.format(here=here, home=home, tmp=tmp_path)
        assert scratch.remove(f"bogus {target}") == 1
        reason = capsys.readouterr().err
        assert "refusing to remove" in reason and why in reason
        assert not recording_rm

    def test_it_refuses_the_directory_the_script_was_started_in(
        self, places, recording_rm, monkeypatch
    ):
        here, home = places
        receipt = scratch.make()
        monkeypatch.chdir(here / "child")
        assert "the current directory" in scratch.refusal(str(here), here)
        monkeypatch.chdir(home)
        assert "was started in" in scratch.refusal(str(here), here)
        assert "was started in" in scratch.refusal(str(here), here / "child")
        # The original name now leads inside the owned tree. The cleanup
        # process must use the saved start, even with an authentic receipt.
        here.rename(here.with_name("original"))
        here.symlink_to(_path(receipt))
        assert scratch.remove(receipt) == 1
        assert not recording_rm

    def test_the_filesystem_root_is_refused(self, tmp_path):
        for raw in ("/", "//"):
            assert scratch.refusal(raw, tmp_path) == "it is the filesystem root"

    def test_it_removes_a_directory_scratch_dir_made_and_passes_over_an_absent_one(
        self, tmp_path, places
    ):
        here, home = places
        receipt = scratch.make(str(tmp_path / "made.XXXXXX"))
        made = _path(receipt)
        (made / "file").touch()
        (made / "link").symlink_to(home)
        (home / "keep").touch()
        (made / "nested").mkdir()
        (made / "nested" / scratch.MARKER).touch()
        (made / "nested" / "dangling").symlink_to(home / "absent")
        assert scratch.remove(receipt, f"unused {tmp_path}/absent") == 0
        assert not made.exists()
        assert here.is_dir() and (home / "keep").is_file()

    def test_a_refusal_does_not_keep_the_other_paths(self, places):
        here, home = places
        receipt = scratch.make()
        assert scratch.remove("", receipt) == 1
        assert not _path(receipt).exists()
        assert here.is_dir() and home.is_dir()

    def test_it_refuses_the_checkout_its_own_file_is_in(
        self, tmp_path, monkeypatch, capsys
    ):
        checkout = tmp_path / "holder" / "checkout"
        (checkout / "harness").mkdir(parents=True)
        monkeypatch.setattr(scratch, "CHECKOUT", checkout)
        for target in (checkout, tmp_path / "holder", checkout / "harness" / ".."):
            assert scratch.remove(f"bogus {target}") == 1
            assert "the checkout this helper is in" in capsys.readouterr().err
            assert checkout.is_dir()
        assert scratch.refusal(str(checkout / "harness"), tmp_path) is None
        receipt = scratch.make(str(checkout / "harness" / "mine.XXXXXX"))
        assert scratch.remove(receipt) == 0
        assert not _path(receipt).exists()

    def test_the_real_checkout_is_refused(self, tmp_path):
        for target in (REPO, REPO.parent):
            assert scratch.refusal(str(target), tmp_path).startswith("it is or holds")

    @pytest.mark.parametrize(
        "change",
        [
            "missing-marker",
            "modified-marker",
            "symlink-marker",
            "wrong-token",
            "replaced-dir",
            "symlink-dir",
            "symlink-parent",
            "file",
            "loop",
        ],
    )
    def test_a_path_is_not_proof_of_ownership(
        self, change, tmp_path, places, recording_rm
    ):
        base = tmp_path / "base"
        base.mkdir()
        receipt = scratch.make(str(base / "test.XXXXXX"))
        made = _path(receipt)
        marker = made / scratch.MARKER
        other = tmp_path / "elsewhere"
        if change == "missing-marker":
            marker.rename(other)
        elif change == "modified-marker":
            marker.write_bytes(marker.read_bytes() + b" ")
        elif change == "symlink-marker":
            marker.rename(other)
            marker.symlink_to(other)
        elif change == "wrong-token":
            receipt = f"incorrect {made}"
        elif change == "replaced-dir":
            made.rename(other)
            made.mkdir()
            shutil.copyfile(other / scratch.MARKER, marker)
        elif change == "symlink-dir":
            made.rename(other)
            made.symlink_to(other)
        elif change == "symlink-parent":
            base.rename(other)
            base.symlink_to(other)
        elif change == "file":
            made.rename(other)
            made.touch()
        elif change == "loop":
            made.rename(other)
            made.symlink_to(made)
        assert scratch.remove(receipt) == 1
        assert not recording_rm

    def test_an_owned_directory_holding_home_is_refused(
        self, places, recording_rm, monkeypatch
    ):
        receipt = scratch.make()
        child = _path(receipt) / "home"
        child.mkdir()
        monkeypatch.setenv("HOME", str(child))
        assert scratch.remove(receipt) == 1
        assert not recording_rm

    def test_replacement_after_ownership_check_is_untouched(
        self, places, tmp_path, monkeypatch
    ):
        receipt = scratch.make()
        made, original = _path(receipt), tmp_path / "original"
        refusal = scratch.refusal

        def swap_after_check(raw, started_in=None):
            reason = refusal(raw, started_in)
            if started_in is not None:
                made.rename(original)
                made.mkdir()
                (made / "keep").write_text("other owner")
            return reason

        monkeypatch.setattr(scratch, "refusal", swap_after_check)
        assert scratch.remove(receipt) == 1
        assert (made / "keep").read_text() == "other owner"
        assert (original / scratch.MARKER).is_file()

    def test_final_removal_does_not_unlink_a_new_public_name(self, places, tmp_path, monkeypatch):
        receipt = scratch.make()
        made = _path(receipt)
        rmdir = os.rmdir
        swapped = False

        def swap_at_remove(name, *, dir_fd=None):
            nonlocal swapped
            if not swapped:
                swapped = True
                if made.exists():
                    made.rename(tmp_path / "moved")
                made.mkdir()
            rmdir(name, dir_fd=dir_fd)

        monkeypatch.setattr(os, "rmdir", swap_at_remove)
        assert scratch.remove(receipt) == 0
        assert swapped and made.is_dir() and not list(made.iterdir())

    def test_replacement_during_cleanup_keeps_even_an_empty_replacement(
        self, places, tmp_path, monkeypatch
    ):
        receipt = scratch.make()
        made, original = _path(receipt), tmp_path / "original"
        (made / "payload").touch()
        unlink = os.unlink

        def swap_during_unlink(name, *, dir_fd=None):
            if name == "payload":
                made.rename(original)
                made.mkdir()
            unlink(name, dir_fd=dir_fd)

        monkeypatch.setattr(os, "unlink", swap_during_unlink)
        assert scratch.remove(receipt) == 1
        assert made.is_dir() and not list(made.iterdir())
        assert (original / scratch.MARKER).is_file()

    def test_receipt_round_trip_after_chdir(self, tmp_path, places):
        here, home = places
        cli = [sys.executable, "-I", scratch.__file__]
        env = constructed_env(TMPDIR=tmp_path)
        receipt = subprocess.check_output(
            [*cli, "make"], cwd=here, env=env, text=True
        ).rstrip("\n")
        assert _path(receipt).is_dir()
        subprocess.run([*cli, "remove", receipt], cwd=home, env=env, check=True)
        assert not _path(receipt).exists()
