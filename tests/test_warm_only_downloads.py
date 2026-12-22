"""`host cache warm` against stand-in installers that run as real processes.

What each installer is given. The stand-ins are on PATH as `npm`, `npx`, `uv`
and `uvx`; each writes down its arguments and environment, and lays out what the
real one would.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

from claudlobby import mcp_packages
from claudlobby.commands.core import cmd_warm_cache
from tests.conftest import (
    equip_bot_with_mcp,
    equip_grammar,
    load_lib_module,
    warm_cache_args,
)

AS_OF = "2026-05-09"

#: One server for each way a warm can meet it, with the installers it needs.
SERVERS = {
    "copied": {"command": "npx", "args": ["-y", "copied-mcp@1.0.0"]},       # npm
    "shell": {"command": "npx", "args": ["-y", "shell-mcp@1.0.0"]},         # npm, then npx: cannot run
    "ranged": {"command": "npx", "args": ["-y", "@org/ranged-mcp@^1.0.0"]},  # npx
    "uvcopied": {"command": "uvx", "args": ["--from", "uvcopied==1.0", "uvcopied"]},  # uv
    "undated": {"command": "uvx", "args": ["Undated_Mcp"]},                  # uvx
}

STAND_IN = '''\
import json, os, re, sys
from pathlib import Path

name, args = sys.argv[1], sys.argv[2:]
base = Path(__file__).parent
(base / "seen" / f"{name}-{os.getpid()}.json").write_text(json.dumps(
    {"argv": [name, *args], "env": dict(os.environ)}))

def package(where, spec, first="#!/usr/bin/env node"):
    bare = re.sub(r"(?<!^)@.*", "", spec)
    pkg = Path(where) / "node_modules" / bare
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"name": bare, "bin": "index.js"}))
    (pkg / "index.js").write_text(first + "\\n")

if name == "npm":
    package(args[args.index("--prefix") + 1], args[-1], "#!/bin/sh" if "shell" in args[-1] else "#!/usr/bin/env node")
elif name == "npx":
    spec = args[args.index("--package") + 1]
    package(base / "_npx" / str(os.getpid()), spec)
elif name == "uvx":
    spec = args[args.index("--from") + 1]
    (Path(os.environ["UV_CACHE_DIR"]) / "wheels-v6" / "pypi" / spec.lower().replace("_", "-")).mkdir(parents=True)
elif args[0] == "venv":
    (Path(args[-1]) / "bin").mkdir(parents=True)
    (Path(args[-1]) / "pyvenv.cfg").write_text("")
    (Path(args[-1]) / "bin" / "python").symlink_to(sys.executable)
'''


class StandIns:
    def __init__(self, base: Path):
        self.base = base
        self.bin = base / "bin"
        for d in (self.bin, base / "seen", base / "_npx", base / "global"):
            d.mkdir(parents=True)
        (base / "installer.py").write_text(STAND_IN)
        for name in ("npm", "npx", "uv", "uvx"):
            script = self.bin / name
            script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{base}/installer.py" {name} "$@"\n')
            script.chmod(0o755)
        self.path = f"{self.bin}:{os.environ['PATH']}"

    def seen(self) -> list[dict]:
        return [json.loads(f.read_text()) for f in sorted((self.base / "seen").iterdir())]


@pytest.fixture
def installers(tmp_path: Path) -> StandIns:
    return StandIns(tmp_path / "installers")


@pytest.fixture
def fleet(fleet_dir: Path) -> Path:
    equip_grammar(fleet_dir)
    equip_bot_with_mcp(fleet_dir, SERVERS)
    dated = fleet_dir / "library" / "mcp" / "uvcopied.json"
    dated.write_text(json.dumps({**json.loads(dated.read_text()), "_resolve_as_of": AS_OF}))
    return fleet_dir


# --- what an installer is given ----------------------------------------------------

SHELL_KEYS = {"GITHUB_PAT": "fake-shell-github", "AWS_SECRET_ACCESS_KEY": "fake-shell-aws",
              "NPM_TOKEN": "fake-shell-npm", "UVICORN_SECRET": "fake-shell-uvicorn"}
DOTENV_KEYS = {"NOTION_TOKEN": "fake-dotenv-notion", "HA_TOKEN": "fake-dotenv-ha",
               "SNOWFLAKE_PRIVATE_KEY_PATH": "fake-dotenv-snowflake"}
FAKES = {*SHELL_KEYS.values(), *DOTENV_KEYS.values()}


def _only_its_own(call: dict, settings: dict) -> None:
    leaked = {k for k, v in call["env"].items() if any(fake in v for fake in FAKES)}
    assert leaked == set(), f"{call['argv'][0]} was given {sorted(leaked)}"
    assert {k: call["env"].get(k) for k in settings} == settings, call["argv"][0]


def test_no_installer_of_a_warm_sees_a_key_and_each_gets_its_settings(
    fleet: Path, installers: StandIns
):
    settings = {"UV_CACHE_DIR": str(installers.base / "uvcache"),
                "npm_config_registry": "https://registry.example.invalid/",
                "HTTPS_PROXY": "http://proxy.example.invalid:3128", "LC_ALL": "C.UTF-8"}
    in_shell = {k: settings.pop(k) for k in ("HTTPS_PROXY", "LC_ALL")}
    (fleet / ".env").write_text("".join(
        f"export {k}={v}\n" for k, v in {**DOTENV_KEYS, **settings}.items()))
    # patch.dict restores the whole environment: the warm loads the fleet's
    # `.env` into it.
    with mock.patch.dict(os.environ, {**SHELL_KEYS, **in_shell, "PATH": installers.path}):
        for k in settings:
            os.environ.pop(k, None)
        assert cmd_warm_cache(warm_cache_args(fleet)) == 0
        assert os.environ["NOTION_TOKEN"] == "fake-dotenv-notion", "the fixture .env was not read"
    seen = installers.seen()
    assert {c["argv"][0] for c in seen} == {"npm", "npx", "uv", "uvx"}, "every installer ran"
    for call in seen:
        _only_its_own(call, {**settings, **in_shell, "PATH": installers.path})


def test_the_validate_probe_gives_npx_no_key_either(fleet: Path, installers: StandIns):
    rows = load_lib_module("mcp-package-grammar").declared_packages(
        [str(fleet / "library" / "mcp" / "ranged.json")])
    settings = {"npm_config_registry": "https://registry.example.invalid/"}
    with mock.patch.dict(os.environ, {**SHELL_KEYS, **settings, "PATH": installers.path}):
        assert mcp_packages.resolution_findings(rows) == []
    [call] = installers.seen()
    assert call["argv"] == ["npx", "--yes", "--package", "@org/ranged-mcp@^1.0.0", "-c", "true"]
    _only_its_own(call, settings)
