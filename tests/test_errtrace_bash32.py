"""Pin the bash 3.2 premise that makes arming errtrace safe (#844).

``install_error_trap`` sets ``set -E`` so the ERR trap is inherited by shell
functions. That is only safe because bash suppresses the ERR trap in the same
contexts it suppresses errexit — ``f || true``, ``if f; then`` — and that
suppression is inherited by callees. If it did NOT hold, arming errtrace would
emit a ``script_error`` row for every one of ``claudlobby/_runtime_scripts/``'s ~700 deliberately
guarded call sites.

That premise was measured on bash 5.2, but ``/bin/bash`` on macOS is 3.2 and is
this repo's stated shebang target, so the fleet's real exposure is on a bash
nobody here runs day to day. Docker gives a real 3.2 cheaply, so the premise is
pinned by a test rather than carried as an assumption with a date on it — the
failure mode being that someone revisits this in a year and finds only a claim.

Not in the ``tests/*.sh`` lane: those suites are contractually hermetic (no
network), and pulling an image is not.

**Deliberately NOT opt-in gated**, which is a considered divergence from
``test_freshbox_boot_harness.py`` — do not "fix" it to match. That harness gates
behind ``FRESHBOX_REALBOOT=1`` because it needs provisioned credentials CI does
not have, so it *cannot* run there. This needs only docker, which the CI runner
has, so an env gate CI never sets would turn the pin into a test that never runs
— precisely the failure mode it exists to prevent. It runs by default and costs
one small image pull.

The probe is a module-scoped fixture rather than import-time work, so it runs
only when these tests are actually selected: collection, and any ``-k`` run that
does not name them, pays nothing. Absent or unusable docker skips visibly; a
docker that runs and reports different semantics FAILS, because that is the
premise breaking rather than the tooling being missing. On GitHub a docker that is there
and can't do its part fails too, and says so: one skip more than the lane allows would
read as a new skip in the suite.
"""

import os
import shutil
import subprocess
import time

import pytest

# Docker's own bash:3.2 (3.2.57), by its digest, so that each source gives the same image: Docker
# Hub, and Amazon's public copy of Docker's official images for when the Hub does not answer.
DIGEST = "sha256:cf0cad9724a4ef6abc3a94e83bb3b7622770ed3063f4a4827339c0ab62d2b643"
IMAGES = [f"{source}@{DIGEST}" for source in ("docker.io/library/bash", "public.ecr.aws/docker/library/bash")]
WAITS = (0, 5, 15)  # seconds before each round of tries
PULL_SECONDS = 50  # for each try, which takes about four: a registry that hangs leaves time for the other

# Three sub-shells inside one container: a bare in-function failure (the trap
# MUST fire — this is what #844 fixed), then the two suppressed shapes (the trap
# must NOT fire). Each prints "T" per firing; stderr is dropped so only trap
# output is compared. Version is echoed so another image cannot silently pin 5.x.
PROBE = r"""
r() { bash -c "set -Eeuo pipefail; trap 'printf T' ERR; f() { false; }; $1; :" 2>/dev/null; }
printf 'bare=[%s] or=[%s] if=[%s] ver=[%s]' \
    "$(r 'f')" "$(r 'f || true')" "$(r 'if f; then :; fi')" \
    "$(bash --version | head -1 | sed 's/.*version \([0-9][0-9.]*\).*/\1/')"
"""


def _docker(*args, timeout):
    """What docker said, or None and why it could not be used."""
    try:
        proc = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, str(exc)[:200]
    return (proc.stdout.strip(), "") if proc.returncode == 0 else (None, proc.stderr.strip()[:200])


def _give_up(why):
    (pytest.fail if os.environ.get("GITHUB_ACTIONS") == "true" else pytest.skip)(
        f"{why}. So the tests that need bash 3.2 did not run. This is not a fault in the code")


def _image():
    """bash 3.2, as docker can run it: the one it has, or the first that a registry gives."""
    if not shutil.which("docker"):
        pytest.skip("docker not installed")
    running, why = _docker("version", "--format", "{{.Server.Version}}", timeout=30)
    if running is None:
        _give_up(f"docker is not running: {why}")
    for image in IMAGES:
        if _docker("image", "inspect", image, timeout=30)[0] is not None:
            return image
    said = {}
    for wait in WAITS:
        time.sleep(wait)
        for image in IMAGES:
            pulled, said[image] = _docker("pull", "--quiet", image, timeout=PULL_SECONDS)
            if pulled is not None:
                return image
    _give_up("The bash 3.2 image could not be downloaded: " + " | ".join(f"{image}: {why}" for image, why in said.items()))


@pytest.fixture(scope="module")
def probe_output():
    """Run the probe once per module, unless docker can't."""
    image = _image()
    output, why = _docker("run", "--rm", image, "bash", "-c", PROBE, timeout=300)
    # Docker has the image and could not run it — infrastructure, not premise.
    if output is None:
        _give_up(f"docker could not run {image}: {why}")
    return output


def test_bash32_is_actually_bash_32(probe_output):
    """Guard the guard: if the image ever holds a different bash, the rest of
    this module would be pinning the premise on the wrong interpreter."""
    assert "ver=[3.2" in probe_output, f"expected bash 3.2, got: {probe_output}"


def test_errtrace_fires_inside_functions_on_bash32(probe_output):
    """The #844 fix itself: with errtrace, an in-function failure reaches the trap."""
    assert "bare=[T]" in probe_output, (
        f"ERR trap did not fire in a function: {probe_output}"
    )


def test_suppressed_contexts_stay_silent_on_bash32(probe_output):
    """The premise the blast-radius analysis rests on. If this fails, arming
    errtrace floods every guarded call site in claudlobby/_runtime_scripts/ and the fix must be revisited
    — do not relax this assertion to make it pass."""
    assert "or=[]" in probe_output, (
        f"'f || true' fired the ERR trap on 3.2: {probe_output}"
    )
    assert "if=[]" in probe_output, (
        f"'if f; then' fired the ERR trap on 3.2: {probe_output}"
    )


@pytest.fixture
def registries(tmp_path, monkeypatch):
    """A docker without the image. `answers` holds the pulls that work, by their number, and the list what was asked."""
    log, answers = tmp_path / "log", tmp_path / "answers"
    log.write_text("")
    docker = tmp_path / "bin/docker"
    docker.parent.mkdir()
    docker.write_text(f"""#!/bin/sh
[ "$1" = version ] && {{ [ ! -e '{tmp_path}/stopped' ]; exit; }}
[ "$1" = pull ] || exit 1
echo "$3" >> '{log}'
case "$3" in docker.io/*) [ ! -e '{tmp_path}/hangs' ] || exec sleep 60 ;; esac
grep -qx "$(wc -l < '{log}' | tr -d ' ')" '{answers}' && {{ echo pulled; exit 0; }}
echo "unexpected status from HEAD request" >&2
exit 1
""")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{docker.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    def ask(*working):
        answers.write_text("".join(f"{number}\n" for number in working))
        return _image(), log.read_text().split()
    return ask, log


@pytest.mark.parametrize("working", [1, 2, 3, 6])
def test_the_image_comes_from_the_first_registry_that_answers(registries, working):
    ask, _log = registries
    image, asked = ask(working)
    assert asked == (IMAGES * len(WAITS))[:working] and image == asked[-1]


@pytest.mark.parametrize("on_github,outcome", [("true", pytest.fail.Exception), ("", pytest.skip.Exception)])
def test_an_image_that_no_registry_gives_is_named_as_that(registries, monkeypatch, on_github, outcome):
    ask, log = registries
    monkeypatch.setenv("GITHUB_ACTIONS", on_github)
    with pytest.raises(outcome, match="image could not be downloaded: docker.io.*unexpected status.*public.ecr.aws.*not a fault in the code"):
        ask()
    assert log.read_text().split() == IMAGES * len(WAITS)


def test_a_registry_that_hangs_leaves_time_for_the_other(registries, tmp_path, monkeypatch):
    ask, _log = registries
    (tmp_path / "hangs").touch()
    monkeypatch.setitem(globals(), "PULL_SECONDS", 1)
    assert ask(2) == (IMAGES[1], IMAGES)


def test_a_docker_that_is_not_running_is_named_as_that(registries, tmp_path, monkeypatch):
    ask, log = registries
    (tmp_path / "stopped").touch()
    monkeypatch.setenv("GITHUB_ACTIONS", "")
    with pytest.raises(pytest.skip.Exception, match="docker is not running"):
        ask(1)
    assert log.read_text() == ""
