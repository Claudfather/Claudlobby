"""Boundary cases for the public native canary lifecycle."""
import json
import os
import secrets
import subprocess

import pytest

from claudlobby import canary
from tests.conftest import constructed_env


@pytest.mark.parametrize("action", [("up",), ("down", "a" * 20)])
def test_refuses_operator_root(test_cli, tmp_path, action):
    sentinel = tmp_path / "operator"
    sentinel.write_text("untouched")
    result = subprocess.run([test_cli, "--json", "--root", tmp_path, "canary", *action],
                            env=constructed_env(), capture_output=True, text=True)
    assert result.returncode != 0
    assert json.loads(result.stdout)["error"]["code"] == "invalid_argument"
    assert sentinel.read_text() == "untouched"


@pytest.mark.parametrize("identifier", ["", ".", "../anything", "a" * 19, "0" * 21, "X" * 20])
def test_teardown_id_is_never_a_path(identifier):
    with pytest.raises(canary.CanaryError):
        canary.down(identifier)


@pytest.fixture
def private(tmp_path, monkeypatch):
    directory = tmp_path.resolve() / "private"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(canary.Canary, "base", property(lambda self: directory))
    return canary.Canary(secrets.token_hex(10))


def test_no_marker_never_reaches_supervisor(private, monkeypatch):
    monkeypatch.setattr(canary, "Adapter", lambda *_: pytest.fail("supervisor called"))
    with pytest.raises(FileNotFoundError):
        canary.down(private.id)
    assert private.base.is_dir()


@pytest.mark.parametrize("damage", ["copied", "redirect", "public", "marker_link"])
def test_reject_unowned_fixture_before_any_effect(private, monkeypatch, damage):
    private.mark()
    other = private.base.parent / "other"
    other.mkdir()
    if damage == "copied":
        private.base.rename(other / "old")
        private.base.mkdir(mode=0o700)
        private.marker.write_bytes((other / "old/.canary").read_bytes())
    elif damage == "redirect":
        (private.base / "data").symlink_to(other)
    elif damage == "public":
        private.base.chmod(0o755)
    else:
        private.marker.rename(other / "marker")
        private.marker.symlink_to(other / "marker")
    monkeypatch.setattr(canary, "Adapter", lambda *_: pytest.fail("supervisor called"))
    with pytest.raises(canary.CanaryError):
        canary.down(private.id)
    assert other.is_dir() and private.base.is_dir()


def test_published_fixture_cannot_be_discarded_as_unprepared(private):
    private.mark()
    state = private.install.data_root / "state"
    state.mkdir(parents=True)
    config = state / "config.json"
    config.write_text("{}")
    with pytest.raises(canary.CanaryError, match="fingerprint"):
        canary.down(private.id)
    assert config.read_text() == "{}" and private.marker.exists()


def test_wrong_roster_retains_root_and_stops_nothing(private, monkeypatch):
    from claudlobby import active_config

    private.mark("b" * 64)
    state = private.install.data_root / "state"
    state.mkdir(parents=True)
    (state / "config.json").write_text("{}")
    native = canary.Native("Darwin", "gui/1", private.base, (private.base,))
    monkeypatch.setattr(canary.Native, "observe", lambda _: native)
    record = dict(fingerprint="b" * 64, supervision=native.placement(),
                  units=[dict(platform="Darwin", source="/foreign.plist", sha256="c" * 64)])
    monkeypatch.setattr(active_config, "read_current_config", lambda *a, **kw: record)
    monkeypatch.setattr(canary.Canary, "command", lambda *_: pytest.fail("stopped a foreign unit"))
    with pytest.raises(canary.CanaryError, match="roster"):
        canary._teardown(private, None)
    assert private.marker.is_file()


def test_error_before_enrollment_rolls_back_private_directory(private, monkeypatch):
    private.base.rmdir()
    def refuse(adapter):
        raise canary.CanaryError("no user manager")
    monkeypatch.setattr(canary.Native, "observe", refuse)
    before = dict(os.environ)
    with pytest.raises(canary.CanaryError, match="no user manager"):
        canary.up()
    assert not private.base.exists()
    assert dict(os.environ) == before


@pytest.mark.parametrize("collision", [False, True])
def test_publication_interruption_requires_native_absence(private, monkeypatch, collision):
    private.mark("b" * 64)
    native = canary.Native("Darwin", "gui/1", private.base, (private.base,))
    monkeypatch.setattr(canary.Native, "observe", lambda _: native)
    checked = []

    def check(*args, **kwargs):
        checked.append(kwargs["target"])
        assert kwargs["socket_path"] is not None
        if collision:
            raise canary.CanaryError("occupied")

    monkeypatch.setattr(canary, "assert_native_absent", check)
    monkeypatch.setattr(canary.Canary, "command", lambda *_: pytest.fail("unexpected stop"))
    if collision:
        with pytest.raises(canary.CanaryError, match="occupied"):
            canary._teardown(private, None)
        assert private.marker.exists()
    else:
        canary._teardown(private, None)
        assert len(checked) == 3 and not private.base.exists()


def test_initial_marker_failure_removes_only_the_new_empty_directory(private, monkeypatch):
    private.base.rmdir()

    def refuse(*args):
        raise OSError("disk full")

    monkeypatch.setattr(canary.os, "fsync", refuse)
    with pytest.raises(OSError, match="disk full"):
        canary.up()
    assert not private.base.exists()
