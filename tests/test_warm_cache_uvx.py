"""#1497: `host cache warm` covers uvx servers as well as npx ones.

A uvx server loses its first start deterministically on a cold cache: a cold
`uvx workspace-mcp` took 33.0s on an idle host against a 30s MCP connect budget,
a warm one 3.4s and 2.9s.

uvx has two arg shapes and neither is npx's: the bare one (`uvx <pkg> ...`), and
`uvx --from <spec> <command>`, which every shipped uvx fragment uses. In the
second the package to download and the command to run are *different tokens*.

The servers here have no copy pin (npx with no exact version, uvx with no date),
so the warm downloads them into npx's or uvx's cache. Installing the copies of
those that have one is `test_connector_launch.py`'s, and what an installer is
given, and what the cache check then says, `test_warm_only_downloads.py`'s.
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
import pytest

from claudlobby.commands.core import cmd_warm_cache
from claudlobby.__main__ import main
from claudlobby.paths import Paths
from tests.package_fixtures import source_package
from tests.conftest import (
    SubprocessRecorder,
    equip_bot_with_mcp,
    load_lib_module,
    warm_cache_args,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SHIPPED_MCP = REPO_ROOT / "library" / "mcp"

GWS = {"command": "uvx", "args": ["workspace-mcp", "--tools", "gmail", "calendar"]}
GA4 = {"command": "uvx", "args": ["--from", "google-analytics-mcp==2.8.1", "ga4-mcp-server"]}
NPXPKG = "demo-mcp@^1.2.0"
NPX = {"command": "npx", "args": ["-y", NPXPKG]}
PINNED = {"command": "npx", "args": ["-y", "demo-mcp@1.2.3"]}

#: The downloads of GWS, GA4 and NPX: none names the command its server runs.
GWS_DOWNLOAD = ["uvx", "--from", "workspace-mcp", "python", "-c", ""]
GA4_DOWNLOAD = ["uvx", "--from", "google-analytics-mcp==2.8.1", "python", "-c", ""]
NPX_DOWNLOAD = ["npx", "--yes", "--package", NPXPKG, "-c", "true"]


def test_public_host_cache_warm_dry_run_uses_package_grammar(fleet_dir, capsys, monkeypatch):
    equip_bot_with_mcp(fleet_dir, {"npxdemo": NPX, "gws": GWS})
    monkeypatch.setattr("claudlobby.context.resolve_paths",
                        lambda **_kwargs: Paths(root=fleet_dir, package=source_package()))
    assert main(["--root", str(fleet_dir), "host", "cache", "warm", "--dry-run", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["command"] == "host.cache.warm"
    assert result["data"]["dry_run"] is True
    assert result["data"]["packages"] == [
        {"package": NPXPKG, "runtime": "npx"},
        {"package": "workspace-mcp", "runtime": "uvx"},
    ]


class TestUvxFragmentsAreWarmedAtAll:
    """A gate on `command == "npx"` would never see a uvx server."""

    def test_a_bare_uvx_fragment_is_warmed(self, fleet_dir: Path, monkeypatch, caplog):
        """gws' shape: the package is the first arg, its own flags follow."""
        equip_bot_with_mcp(fleet_dir, {"gws": GWS})
        rec = SubprocessRecorder()
        monkeypatch.setattr(subprocess, "run", rec)
        with caplog.at_level(logging.INFO):
            assert cmd_warm_cache(warm_cache_args(fleet_dir)) == 0
        assert rec.calls == [GWS_DOWNLOAD]

    def test_a_uvx_package_is_never_warmed_through_npx(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        """Asking npx for a Python package downloads nothing and warms nothing."""
        equip_bot_with_mcp(fleet_dir, {"gws": GWS})
        rec = SubprocessRecorder()
        monkeypatch.setattr(subprocess, "run", rec)
        with caplog.at_level(logging.INFO):
            cmd_warm_cache(warm_cache_args(fleet_dir))
        assert rec.argv_for("npx") == [], "a uvx package was handed to npx"


    def test_the_from_shape_downloads_the_pinned_spec(self, fleet_dir: Path, monkeypatch, caplog):
        """An unpinned download would fill a cache entry the server will not
        use: the fragment pins the version it actually runs."""
        equip_bot_with_mcp(fleet_dir, {"ga": GA4})
        rec = SubprocessRecorder()
        monkeypatch.setattr(subprocess, "run", rec)
        with caplog.at_level(logging.INFO):
            assert cmd_warm_cache(warm_cache_args(fleet_dir)) == 0
        assert rec.calls == [GA4_DOWNLOAD]


class TestTheNpxPath:
    def test_an_npx_package_is_downloaded_and_not_started(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        equip_bot_with_mcp(fleet_dir, {"npxdemo": NPX})
        rec = SubprocessRecorder()
        monkeypatch.setattr(subprocess, "run", rec)
        with caplog.at_level(logging.INFO):
            assert cmd_warm_cache(warm_cache_args(fleet_dir)) == 0
        assert rec.calls == [NPX_DOWNLOAD]

    def test_a_package_two_servers_share_is_downloaded_once(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        equip_bot_with_mcp(fleet_dir, {"npxdemo": NPX, "again": {**NPX, "args": [*NPX["args"], "--x"]}})
        rec = SubprocessRecorder()
        monkeypatch.setattr(subprocess, "run", rec)
        summary = {}
        with caplog.at_level(logging.INFO):
            assert cmd_warm_cache(warm_cache_args(fleet_dir), summary=summary) == 0
        assert rec.calls == [NPX_DOWNLOAD]
        assert summary == {"packages": [{"package": NPXPKG, "runtime": "npx"}],
                           "unreadable": [], "failed": [], "dry_run": False}

    def test_a_failed_download_fails_the_warm_and_is_named(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        equip_bot_with_mcp(fleet_dir, {"npxdemo": NPX})
        monkeypatch.setattr(subprocess, "run", SubprocessRecorder(1, "npm error code E404"))
        summary = {}
        with caplog.at_level(logging.INFO):
            assert cmd_warm_cache(warm_cache_args(fleet_dir), summary=summary) == 1
        assert summary["failed"] == [NPXPKG]
        assert "E404" in caplog.text

    def test_dry_run_spawns_nothing_but_names_both_runtimes(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        equip_bot_with_mcp(fleet_dir, {"npxdemo": NPX, "gws": GWS})
        rec = SubprocessRecorder()
        monkeypatch.setattr(subprocess, "run", rec)
        with caplog.at_level(logging.INFO):
            assert cmd_warm_cache(warm_cache_args(fleet_dir, dry_run=True)) == 0
        assert rec.calls == []
        assert NPXPKG in caplog.text and "workspace-mcp" in caplog.text


class TestAMissingToolchainIsScopedToItsOwnEcosystem:
    """`return 1` on FileNotFoundError aborted the whole command, so one absent
    toolchain stopped the other ecosystem from warming at all."""

    def test_an_absent_toolchain_does_not_abort_the_other_ecosystem(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        """The missing runtime must be the one that runs FIRST, or the assertion
        cannot see the abort at all.

        Runtimes are warmed in sorted order, so with npx present and uvx missing
        the npx work is already done by the time a `return 1` would fire — the
        obvious spelling of this test passes against the very defect it names.
        Measured: that mutant survived the first version of this test, so npx is
        the one made absent here.
        """
        equip_bot_with_mcp(fleet_dir, {"npxdemo": NPX, "gws": GWS})
        rec = SubprocessRecorder(missing="npx")
        monkeypatch.setattr(subprocess, "run", rec)
        with caplog.at_level(logging.INFO):
            rc = cmd_warm_cache(warm_cache_args(fleet_dir))
        assert rec.argv_for("uvx") == [GWS_DOWNLOAD], (
            "an absent npx stopped uvx from warming"
        )
        assert rc != 0, "an unwarmed ecosystem must not read as success"

    def test_the_symmetric_case_holds_too(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        """Guard on the other direction. It cannot detect an abort (npx runs
        first and is already done), so it pins the symmetry and nothing more."""
        equip_bot_with_mcp(fleet_dir, {"npxdemo": NPX, "gws": GWS})
        rec = SubprocessRecorder(missing="uvx")
        monkeypatch.setattr(subprocess, "run", rec)
        with caplog.at_level(logging.INFO):
            rc = cmd_warm_cache(warm_cache_args(fleet_dir))
        assert rec.argv_for("npx") == [NPX_DOWNLOAD]
        assert rc != 0

    def test_missing_uvx_names_uv_not_node(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        """The npx-shaped error told an operator to install Node.js for a
        missing Python toolchain."""
        equip_bot_with_mcp(fleet_dir, {"gws": GWS})
        monkeypatch.setattr(subprocess, "run", SubprocessRecorder(missing="uvx"))
        with caplog.at_level(logging.INFO):
            cmd_warm_cache(warm_cache_args(fleet_dir))
        assert "uv" in caplog.text
        assert "Node.js" not in caplog.text

    def test_missing_npx_still_names_node(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        """Guard: the npx hint was correct and stays."""
        equip_bot_with_mcp(fleet_dir, {"npxdemo": NPX})
        monkeypatch.setattr(subprocess, "run", SubprocessRecorder(missing="npx"))
        with caplog.at_level(logging.INFO):
            assert cmd_warm_cache(warm_cache_args(fleet_dir)) != 0
        assert "Node.js" in caplog.text

    def test_a_missing_runtime_is_probed_once_not_once_per_package(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        """Retrying an absent binary per package turns one diagnostic into N."""
        equip_bot_with_mcp(fleet_dir, {"gws": GWS, "ga": GA4})
        rec = SubprocessRecorder(missing="uvx")
        monkeypatch.setattr(subprocess, "run", rec)
        with caplog.at_level(logging.INFO):
            cmd_warm_cache(warm_cache_args(fleet_dir))
        assert len(rec.argv_for("uvx")) == 1

    def test_an_absent_npm_is_said_once_for_its_copies_and_downloads(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        """npm installs the copies and npx, which comes with it, fills the
        cache: one absent toolchain, so one diagnostic, and uvx still runs."""
        other = {"command": "npx", "args": ["-y", "other-mcp@1.0.0"]}
        equip_bot_with_mcp(fleet_dir, {"pinned": PINNED, "other": other, "npxdemo": NPX, "gws": GWS})
        rec = SubprocessRecorder(missing="npm")
        monkeypatch.setattr(subprocess, "run", rec)
        summary = {}
        with caplog.at_level(logging.INFO):
            assert cmd_warm_cache(warm_cache_args(fleet_dir), summary=summary) == 1
        assert [c[0] for c in rec.calls] == ["npm", "uvx"]
        assert caplog.text.count("install Node.js first") == 1
        assert summary["failed"] == ["demo-mcp@1.2.3", NPXPKG, "other-mcp@1.0.0"]


class TestAnUnreadableShapeIsReportedNotGuessed:
    """A uvx arg vector this cannot parse must say so. Guessing produces a warm
    that succeeds against the wrong token and reports the server as covered —
    the false green #1497 is about, recreated inside its own fix."""

    def test_a_leading_flag_is_not_mistaken_for_the_package(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        """`uvx --python 3.12 foo` has no `--from`; taking args[0] or the first
        non-flag token yields `--python` or `3.12`, neither a package."""
        equip_bot_with_mcp(
            fleet_dir,
            {"odd": {"command": "uvx", "args": ["--python", "3.12", "foo-mcp"]}},
        )
        rec = SubprocessRecorder()
        monkeypatch.setattr(subprocess, "run", rec)
        with caplog.at_level(logging.INFO):
            cmd_warm_cache(warm_cache_args(fleet_dir))
        assert rec.calls == [], "an unreadable shape was warmed against a guess"
        assert "odd" in caplog.text, "an unwarmed server was dropped silently"

    def test_from_without_an_entry_point_is_not_warmed(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        """uvx has no command to run in that shape, so the server cannot start
        and the fragment is what needs fixing."""
        equip_bot_with_mcp(
            fleet_dir, {"odd": {"command": "uvx", "args": ["--from", "some-pkg==1.0"]}}
        )
        rec = SubprocessRecorder()
        monkeypatch.setattr(subprocess, "run", rec)
        with caplog.at_level(logging.INFO):
            cmd_warm_cache(warm_cache_args(fleet_dir))
        assert rec.calls == []
        assert "odd" in caplog.text


class TestTheShippedFragmentsAreAllReadable:
    """Reads the real library, not a fixture. A fixture is written by the same
    person at the same sitting and cannot surprise you about the real shape."""

    def test_every_shipped_uvx_fragment_names_a_package(self):
        package_spec = load_lib_module("mcp-package-grammar").package_spec

        seen = 0
        for frag in sorted(SHIPPED_MCP.glob("*.json")):
            for name, server in json.loads(frag.read_text()).items():
                if name.startswith("_") or not isinstance(server, dict):
                    continue
                if server.get("command") != "uvx":
                    continue
                seen += 1
                spec = package_spec("uvx", server.get("args", []))
                assert spec is not None, f"{frag.name}:{name} — unreadable arg shape"
        # A negative that asserts nothing is not evidence: if the sweep found no
        # uvx fragments, the loop above passed without testing anything.
        assert seen >= 3, f"expected at least the 3 shipped uvx fragments, found {seen}"


@pytest.fixture(autouse=True)
def _equip_grammar(fleet_dir):
    """This module drives composition/warm-cache, which load the shared
    grammar through `mcp_grammar` -- and that door REFUSES rather than
    falling back, so the real file has to be under the fixture's lib/."""
    from tests.conftest import equip_grammar

    equip_grammar(fleet_dir)
