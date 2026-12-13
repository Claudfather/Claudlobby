"""Local tag-change control. Only synthetic file remotes, no fleet activation."""

import hashlib
import json
import os
from pathlib import Path
import shlex
import sys
import time
import shutil
import subprocess
from types import SimpleNamespace
import pytest
from claudlobby import host_update_operations as updates
from tests.conftest import _write_exec
from tests.fixtures import current_runtime as runtime_fixture
from tests.fixtures.current_runtime import current_runtime, tmp_path  # noqa: F401
from tests.test_source_currency import _repo, _git, _clean_env


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", repo, *args], text=True, env=_clean_env()
    ).strip()


def advance(repo, marker):
    (repo / "f.txt").write_text(marker)
    _git(repo, "commit", "-qam", marker)
    _git(repo, "tag", "-f", "v1.2.0")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def installed_reader(monkeypatch):
    """Add the decision reader to the minimal managed checkout before Git commits it."""
    original = runtime_fixture._source_installation

    def source(path):
        install = original(path)
        package = Path(__file__).resolve().parents[1] / "claudlobby"
        for module in (
            "git_update",
            "publication_review",
            "sibling_review",
            "stdio_json",
            "supervision_inventory",
        ):
            shutil.copy2(package / (module + ".py"), install.source / "claudlobby")
        return install

    monkeypatch.setattr(runtime_fixture, "_source_installation", source)


@pytest.fixture
def checkout(current_runtime, tmp_path, monkeypatch):  # noqa: F811
    root, install, _, host = current_runtime
    monkeypatch.setenv("PLANE_EMIT_DISABLED", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "control-config"))
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    remote = _repo(tmp_path, "upstream")
    _git(remote, "config", "maintenance.auto", "false")
    target = tmp_path / "dependent"
    _git(tmp_path, "clone", "-q", str(remote), str(target))
    _git(target, "config", "maintenance.auto", "false")
    initial = git(target, "rev-parse", "HEAD")
    url = "https://example.invalid/fixtures/secondary.git"
    _git(target, "remote", "set-url", "origin", url)
    _git(
        tmp_path,
        "config",
        "--file",
        str(tmp_path / "control-config"),
        "url." + remote.as_uri() + ".insteadOf",
        url,
    )
    # Bootstrap fetches an explicit URL. It does not add an origin.
    assert git(install.source, "remote") == ""
    interpreter = Path(sys.executable).resolve()
    receipt = dict(
        schema=1,
        purpose="installation-preparation-only",
        installation=str(install.directory),
        data_root=str(root),
        remote="https://example.invalid/fixtures/primary.git",
        ref="refs/heads/main",
        interpreter=str(interpreter),
        interpreter_sha256=hashlib.sha256(interpreter.read_bytes()).hexdigest(),
        revision=host.snapshot["revision"],
        lock_sha256=hashlib.sha256(
            (install.source / "requirements-runtime.lock").read_bytes()
        ).hexdigest(),
        environment_owned=True,
        complete=True,
    )
    (install.directory / "preparation.json").write_text(json.dumps(receipt))
    metadata = tmp_path / "packages" / "example-1.0.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Name: example\nVersion: 1.0\n")
    (metadata / "direct_url.json").write_text(
        json.dumps({"url": target.as_uri(), "dir_info": {"editable": True}})
    )
    monkeypatch.setenv("PYTHONPATH", str(metadata.parent))
    approved = advance(remote, "candidate")
    proposal = root / "state/canary-promotion"
    proposal.mkdir(mode=0o700)
    decision = proposal / "siblings.json"

    def approve(commit, before=initial):
        body = dict(
            purpose="approve-sibling-update-v1",
            source_revision=host.snapshot["revision"],
            config_fingerprint=host.snapshot["fingerprint"],
            canary_inputs_sha256="a" * 64,
            canary_evidence_sha256="b" * 64,
            repositories=[
                dict(
                    path=str(target),
                    before=before,
                    target=commit,
                    ref="v1.2.0",
                    tree=git(remote, "rev-parse", commit + "^{tree}"),
                )
            ],
        )
        decision.write_text(json.dumps(body))
        decision.chmod(0o600)

    approve(approved)
    return SimpleNamespace(
        root=root,
        preparation=install.directory / "preparation.json",
        remote=remote,
        target=target,
        initial=initial,
        approved=approved,
        approve=approve,
        decision=decision,
    )


@pytest.mark.parametrize("scheduled", [False, True])
def test_reviewed_sibling_on_separate_data_root(checkout, monkeypatch, scheduled):
    c = checkout
    monkeypatch.setattr(
        updates,
        "_bind_git_job",
        lambda release, name: (None, SimpleNamespace(environment={}), None, None),
    )
    updates.run_host_update(c.root, "siblings", dry_run=True)
    assert git(c.target, "rev-parse", "HEAD") == c.initial
    assert git(c.target, "tag") == ""
    updates.run_host_update(c.root, "siblings", scheduled=scheduled)
    assert git(c.target, "rev-parse", "HEAD") == c.approved
    assert (c.target / "f.txt").read_text() == "candidate"


def test_moved_sibling_tag_holds_before_fetch_into_checkout(checkout):
    c = checkout
    moved = advance(c.remote, "replacement")
    before = git(c.target, "show-ref")
    with pytest.raises(updates.HostUpdateError):
        updates.run_host_update(c.root, "siblings")
    assert git(c.target, "rev-parse", "HEAD") == c.initial
    assert git(c.target, "show-ref") == before
    assert not (c.target / ".git/FETCH_HEAD").exists()
    c.approve(moved)
    updates.run_host_update(c.root, "siblings")
    assert git(c.target, "rev-parse", "HEAD") == moved


@pytest.mark.parametrize("reason", ["missing", "dirty", "other", "tree", "config"])
def test_sibling_cannot_move_without_exact_approval(checkout, reason):
    c = checkout
    if reason == "missing":
        c.decision.unlink()
    elif reason == "dirty":
        (c.target / "f.txt").write_text("pending")
    else:
        body = json.loads(c.decision.read_text())
        if reason == "other":
            body["repositories"][0]["path"] += "-other"
        elif reason == "tree":
            body["repositories"][0]["tree"] = "9" * 40
        else:
            body["config_fingerprint"] = "e" * 64
        c.decision.write_text(json.dumps(body))
    with pytest.raises(
        updates.HostUpdateError,
        match="config_fingerprint" if reason == "config" else None,
    ):
        updates.run_host_update(c.root, "siblings")
    assert git(c.target, "rev-parse", "HEAD") == c.initial
    if reason == "dirty":
        assert (c.target / "f.txt").read_text() == "pending"


def test_repeated_tick_then_next_release(checkout):
    c = checkout
    updates.run_host_update(c.root, "siblings")
    updates.run_host_update(c.root, "siblings")
    assert git(c.target, "rev-parse", "HEAD") == c.approved
    replacement = advance(c.remote, "replacement")
    c.approve(replacement, before=c.approved)
    updates.run_host_update(c.root, "siblings")
    assert git(c.target, "rev-parse", "HEAD") == replacement


def test_sibling_enrollment_survives_a_lost_directory(checkout):
    c = checkout
    updates.run_host_update(c.root, "siblings", dry_run=True)
    c.decision.parent.rename(c.root / "parked")
    with pytest.raises(updates.HostUpdateError):
        updates.run_host_update(c.root, "siblings")
    assert (c.root / "state/claude-review-required").exists()
    assert git(c.target, "rev-parse", "HEAD") == c.initial


@pytest.mark.parametrize("change", ["move-tag", "withdraw", "timeout"])
def test_after_staging_only_frozen_bytes_can_move(checkout, monkeypatch, change):
    c = checkout
    later = advance(c.remote, "later")
    _git(c.remote, "tag", "-f", "v1.2.0", c.approved)
    # Trigger at the successful end of the private clone, without a clock race.
    shim = c.target.parent / "shim"
    shim.mkdir()
    monkeypatch.setenv("TEST_GIT", shutil.which("git"))
    monkeypatch.setenv("TEST_UPSTREAM", str(c.remote))
    monkeypatch.setenv("TEST_CHANGE", change)
    monkeypatch.setenv("TEST_DECISION", str(c.decision))
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    _write_exec(
        shim / "git",
        """#!/bin/bash
set -eu
"$TEST_GIT" "$@"
if [ "$1" = clone ]; then
    if [ "$TEST_CHANGE" = move-tag ]; then
        "$TEST_GIT" -C "$TEST_UPSTREAM" tag -f v1.2.0 HEAD
    elif [ "$TEST_CHANGE" = timeout ]; then
        touch "$TEST_DECISION.staged"
        for i in {1..300}; do
            [ -e "$TEST_DECISION.resume" ] && exit 0
            sleep 0.1
        done
        exit 1
    else
        mv "$TEST_DECISION" "$TEST_DECISION.withdrawn"
    fi
fi
""",
    )
    if change == "timeout":
        # End only the top-level shell after the lock holder stages the release.
        def interrupt(command, *, env, **kwargs):
            with subprocess.Popen(
                command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            ) as proc:
                try:
                    until = time.monotonic() + 30
                    while not Path(str(c.decision) + ".staged").exists():
                        assert time.monotonic() < until and proc.poll() is None
                        time.sleep(0.05)
                    proc.kill()
                    proc.wait(timeout=10)
                finally:
                    Path(str(c.decision) + ".resume").touch()
                # The lock holder inherits our pipes. Drain through its exit.
                proc.communicate(timeout=30)
            raise subprocess.TimeoutExpired(command, 3600)

        monkeypatch.setattr(
            updates,
            "subprocess",
            SimpleNamespace(run=interrupt, SubprocessError=subprocess.SubprocessError),
        )
        with pytest.raises(updates.HostUpdateError, match="outcome is unknown"):
            updates.run_host_update(c.root, "siblings")
        assert git(c.target, "rev-parse", "HEAD") == c.initial
        assert (
            "invoking shell exited"
            in (c.root / "state/update-siblings.log").read_text()
        )
    elif change == "move-tag":
        updates.run_host_update(c.root, "siblings")
        assert git(c.remote, "rev-parse", "v1.2.0") == later
        assert git(c.target, "rev-parse", "HEAD") == c.approved
        assert (c.target / "f.txt").read_text() == "candidate"
    else:
        with pytest.raises(updates.HostUpdateError):
            updates.run_host_update(c.root, "siblings")
        assert not c.decision.exists()
        assert git(c.target, "rev-parse", "HEAD") == c.initial
        assert not (c.target / ".git/FETCH_HEAD").exists()


def test_unreviewed_second_dependency_prevents_all_publication(checkout):
    c = checkout
    other = c.target.parent / "other sibling"
    _git(c.target.parent, "clone", "-q", str(c.remote), str(other))
    _git(
        other,
        "remote",
        "set-url",
        "origin",
        "https://example.invalid/fixtures/other.git",
    )
    packages = c.target.parent / "packages"
    metadata = packages / "other-1.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: other\nVersion: 1.0\n")
    (metadata / "direct_url.json").write_text(
        json.dumps({"url": other.as_uri(), "dir_info": {"editable": True}})
    )
    before = git(c.target, "show-ref")
    with pytest.raises(updates.HostUpdateError):
        updates.run_host_update(c.root, "siblings")
    assert git(c.target, "show-ref") == before
    assert git(c.target, "rev-parse", "HEAD") == c.initial
    assert git(other, "rev-parse", "HEAD") == c.approved


@pytest.mark.parametrize("branch", ["main", "release/main"])
def test_no_tag_tracks_the_staged_default_branch(checkout, branch):
    c = checkout
    _git(c.remote, "tag", "-d", "v1.2.0")
    if branch != "main":
        _git(c.remote, "checkout", "-qb", branch)
        _git(c.remote, "branch", "-f", "main", c.initial)
    decision = json.loads(c.decision.read_bytes())
    decision["repositories"][0]["ref"] = "origin/" + branch
    c.decision.write_text(json.dumps(decision))
    updates.run_host_update(c.root, "siblings")
    assert git(c.target, "rev-parse", "HEAD") == c.approved


def test_managed_interpreter_without_editable_core(checkout, monkeypatch):
    c = checkout
    native = updates.native_environment
    interpreter = c.target.parent / "interpreter"
    _write_exec(interpreter, f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -S "$@"\n')
    monkeypatch.setattr(
        updates,
        "native_environment",
        lambda *a, **kw: dict(
            native(*a, **kw), CLAUDLOBBY_NATIVE_PYTHON=str(interpreter)
        ),
    )
    updates.run_host_update(c.root, "siblings")
    assert git(c.target, "rev-parse", "HEAD") == c.approved


def test_discover_data_venv_but_never_update_the_data_checkout(checkout, monkeypatch):
    c = checkout
    _git(c.root, "init", "-q")
    _git(c.root, "remote", "add", "origin", "https://example.invalid/fixtures/data.git")
    monkeypatch.delenv("PYTHONPATH")
    interpreter = c.root / ".venv/bin/python"
    interpreter.parent.mkdir(parents=True)
    _write_exec(
        interpreter,
        f"#!/bin/sh\necho {shlex.quote(str(c.root))}\necho {shlex.quote(str(c.target))}\n",
    )
    updates.run_host_update(c.root, "siblings")
    assert git(c.target, "rev-parse", "HEAD") == c.approved
    assert git(c.root, "branch", "--list") == ""


def test_tag_on_release_branch_can_be_retried(checkout):
    c = checkout
    _git(c.remote, "checkout", "-qb", "release")
    _git(c.remote, "branch", "-f", "main", c.initial)
    updates.run_host_update(c.root, "siblings")
    updates.run_host_update(c.root, "siblings")
    assert git(c.target, "rev-parse", "HEAD") == c.approved


def test_no_editable_siblings_has_a_reason_on_legacy_bash(checkout, monkeypatch):
    c = checkout
    monkeypatch.delenv("PYTHONPATH")
    with pytest.raises(updates.HostUpdateError):
        updates.run_host_update(c.root, "siblings")
    assert (
        "no approved editable dependencies"
        in (c.root / "state/update-siblings.log").read_text()
    )


def test_checkout_ahead_of_selected_release_stays_intact(checkout):
    c = checkout
    later = advance(c.remote, "unreleased")
    _git(c.remote, "tag", "-f", "v1.2.0", c.approved)
    _git(c.target, "fetch", str(c.remote), later)
    _git(c.target, "merge", "--ff-only", later)
    c.approve(c.approved, before=later)
    with pytest.raises(updates.HostUpdateError):
        updates.run_host_update(c.root, "siblings")
    assert git(c.target, "rev-parse", "HEAD") == later
    assert (c.target / "f.txt").read_text() == "unreleased"


@pytest.mark.parametrize(
    "field,value",
    [
        ("complete", False),
        ("remote", "/local"),
        ("remote", "git@example.invalid:other/core.git"),
    ],
)
def test_preparation_must_supply_a_matching_organization(checkout, field, value):
    c = checkout
    record = json.loads(c.preparation.read_bytes())
    record[field] = value
    c.preparation.write_text(json.dumps(record))
    with pytest.raises(updates.HostUpdateError):
        updates.run_host_update(c.root, "siblings")
    assert git(c.target, "rev-parse", "HEAD") == c.initial
