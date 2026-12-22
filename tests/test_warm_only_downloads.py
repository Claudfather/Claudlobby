"""`host cache warm` against stand-in installers that run as real processes.

What each installer is given, and that what a warm leaves on disk is what
`check-npx-cache.sh` looks for. The stand-ins are on PATH as `npm`, `npx`, `uv`
and `uvx`; each writes down its arguments and environment, and lays out what the
real one would.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from claudlobby import mcp_direct, mcp_packages
from claudlobby.commands.core import cmd_warm_cache
from tests.conftest import (
    constructed_env,
    equip_bot_with_mcp,
    equip_grammar,
    load_lib_module,
    load_test_fleet,
    make_paths,
    warm_cache_args,
)

CHECKER = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts/check-npx-cache.sh"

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
    (Path(os.environ["UV_CACHE_DIR"]) / "wheels-v6" / "pypi" / spec.lower().replace("_", "-")).mkdir(parents=True, exist_ok=True)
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


def test_npm_gets_the_variables_its_own_settings_file_names(fleet: Path, installers: StandIns):
    npmrc = installers.base / "npmrc"
    npmrc.write_text("//registry.example.invalid/:_authToken=${CORP_TOKEN}\ncafile=${CORP_CA?}\n")
    corp = {"CORP_TOKEN": "corp-token", "CORP_CA": "/corp/ca.pem"}
    with mock.patch.dict(os.environ, {**SHELL_KEYS, **corp, "PATH": installers.path,
                                      "UV_CACHE_DIR": str(installers.base / "uvcache"),
                                      "NPM_CONFIG_USERCONFIG": str(npmrc)}):
        assert cmd_warm_cache(warm_cache_args(fleet)) == 0
    for call in installers.seen():
        reads_npmrc = call["argv"][0] in ("npm", "npx")
        _only_its_own(call, corp if reads_npmrc else dict.fromkeys(corp))


# --- a warm satisfies the check ----------------------------------------------------


def _compose(fleet: Path) -> None:
    from claudlobby.composer import compose_mcp_json

    paths = make_paths(fleet)
    target = paths.bot_runtime("lead") / ".mcp.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(compose_mcp_json(load_test_fleet(fleet).bots["lead"], paths)))


def test_a_warm_downloads_what_the_cache_check_counts(fleet: Path, installers: StandIns):
    """Both read the same servers by the launcher's rules, so a check that fails
    names what the next warm downloads, and passes once it has run."""
    _compose(fleet)
    uvcache = installers.base / "uvcache"
    env = constructed_env(CLAUDLOBBY_ROOT=fleet, PATH=installers.path, UV_CACHE_DIR=uvcache,
                          NPX_CACHE_DIR=installers.base / "_npx",
                          NPM_GLOBAL_ROOT=installers.base / "global")

    def check():
        return subprocess.run(["bash", str(CHECKER)], capture_output=True, text=True, env=env)

    cold = check()
    assert cold.returncode == 1, cold.stdout + cold.stderr
    missing = [line[4:] for line in cold.stdout.splitlines() if line.startswith("  - ")]
    assert missing == ["npx:@org/ranged-mcp@^1.0.0", "uvx:Undated_Mcp",
                       "copied-mcp@1.0.0", "shell-mcp@1.0.0", f"uvcopied==1.0 as of {AS_OF}"]

    with mock.patch.dict(os.environ, {"PATH": installers.path, "UV_CACHE_DIR": str(uvcache)}):
        assert cmd_warm_cache(warm_cache_args(fleet)) == 0
    warm = check()
    assert warm.returncode == 0, warm.stdout + warm.stderr
    # shell-mcp's copy installed but cannot run, so it is counted in npx's cache.
    assert warm.stdout == ("check-npx-cache: no pinned copy missing; all 3 npx or uvx packages "
                           "resolvable (3 cached, 0 preinstalled) ✓\n")


def test_beside_another_warm_the_copies_install_and_the_shared_caches_wait(
    fleet: Path, installers: StandIns, caplog
):
    """Fleets warm a minute apart: a slow one must not cost the next its copies."""
    summary: dict = {}
    with mock.patch.dict(os.environ, {"PATH": installers.path,
                                      "UV_CACHE_DIR": str(installers.base / "uvcache")}):
        with mcp_direct.only_cache_warm(make_paths(fleet).root) as alone:
            assert alone
            assert cmd_warm_cache(warm_cache_args(fleet), summary=summary) == 1
        assert {c["argv"][0] for c in installers.seen()} == {"npm", "uv"}
        assert summary["failed"] == ["@org/ranged-mcp@^1.0.0", "Undated_Mcp", "shell-mcp@1.0.0"]
        assert "another host cache warm is filling that cache" in caplog.text
        assert cmd_warm_cache(warm_cache_args(fleet)) == 0, "the lock ends with its warm"


def test_an_env_variable_that_only_ends_like_an_npm_setting_is_not_one(tmp_path: Path):
    """A plain USERCONFIG names no `.npmrc`; npm's own spelling does, in any letter case."""
    npmrc = tmp_path / "npmrc"
    npmrc.write_text("//registry.example.invalid/:_authToken=${CORP_TOKEN}\n")
    upper = "NPM_CONFIG_USERCONFIG"
    with mock.patch.dict(os.environ, {"HOME": str(tmp_path), "CORP_TOKEN": "corp"}):
        for name in (upper.lower(), upper):
            os.environ.pop(name, None)
        with mock.patch.dict(os.environ, {"USERCONFIG": str(npmrc)}):
            assert "CORP_TOKEN" not in mcp_direct.installer_env("npm")
        for name in (upper.lower(), upper, "Npm_Config_UserConfig"):
            with mock.patch.dict(os.environ, {name: str(npmrc)}):
                assert mcp_direct.installer_env("npm")["CORP_TOKEN"] == "corp", name


# --- the daily job -----------------------------------------------------------------


def _tick(fleet: Path, installers: StandIns, monkeypatch) -> int:
    from claudlobby import context
    from claudlobby.__main__ import main

    package = make_paths(fleet).package
    monkeypatch.setattr(context, "get_resources", lambda: package)
    name = load_test_fleet(fleet).name
    with mock.patch.dict(os.environ, {"PATH": installers.path, "UV_CACHE_DIR": str(installers.base / "uvcache")}):
        return main(["--root", str(fleet), "_connector-copies-tick", name])


def test_the_daily_job_downloads_beside_another_warm_and_says_what_it_is_at(
    fleet: Path, installers: StandIns, monkeypatch
):
    """What a neighbour fleet's run is downloading is left for tomorrow, which is no failure."""
    from claudlobby.commands.host_env_cache import daily_download

    record = daily_download(fleet, load_test_fleet(fleet).name)
    at, install = [], mcp_direct.install_copy
    monkeypatch.setattr(mcp_direct, "install_copy", lambda *a, **k: at.append(record.read_text()) or install(*a, **k))
    with mcp_direct.only_cache_warm(fleet):
        assert _tick(fleet, installers, monkeypatch) == 0
    assert {c["argv"][0] for c in installers.seen()} == {"npm", "uv"}
    assert [text.splitlines()[0] for text in at] == [f"pid={os.getpid()}"] * 3
    assert [text.splitlines()[2] for text in at] == [
        "step=copied-mcp@1.0.0", "step=shell-mcp@1.0.0", f"step=uvcopied==1.0 as of {AS_OF}"]
    assert not record.exists(), "a run that ended still says it is at a package"
    assert _tick(fleet, installers, monkeypatch) == 0
    assert {"npx", "uvx"} <= {c["argv"][0] for c in installers.seen()}


def test_a_copy_that_fails_fails_the_daily_job_after_the_rest_installed(
    fleet: Path, installers: StandIns, monkeypatch, caplog
):
    """A failed job is what the failed-unit alerts report. One copy could not even be started."""
    from claudlobby.commands.host_env_cache import daily_download

    make = mcp_direct.tempfile.mkdtemp

    def full(prefix="", **kwargs):
        if prefix.startswith(".copied-mcp"):
            raise OSError(28, "No space left on device")
        return make(prefix=prefix, **kwargs)

    monkeypatch.setattr(mcp_direct.tempfile, "mkdtemp", full)
    assert _tick(fleet, installers, monkeypatch) != 0
    assert "copied-mcp@1.0.0: [Errno 28] No space left on device" in caplog.text
    assert (fleet / f"state/mcp/uv/{AS_OF}/uvcopied@1.0").is_dir()
    assert not daily_download(fleet, load_test_fleet(fleet).name).exists()


def test_the_daily_job_prints_a_reason_through_the_redaction(fleet: Path, installers: StandIns, monkeypatch, caplog):
    for name in ("npm", "npx"):
        (installers.bin / name).write_text(
            "#!/bin/sh\necho 'npm error 401 GET https://team:made-up-0@registry.example.invalid/x' >&2\n"
            "echo 'npm error //registry.example/:_auth=made-up-1 //registry.example/:_password=made-up-2' >&2\nexit 1\n")
    assert _tick(fleet, installers, monkeypatch) != 0
    said = ("exited 1: npm error 401 GET https://[redacted]@registry.example.invalid/x; npm error "
            "//registry.example/:_auth=[redacted] //registry.example/:_password=[redacted]")
    assert f"copied-mcp@1.0.0: npm install {said}" in caplog.text
    assert f"@org/ranged-mcp@^1.0.0: npx {said}" in caplog.text
    assert "made-up" not in caplog.text


def test_an_install_removes_the_folders_of_killed_ones_beside_it_and_no_other(fleet: Path, installers: StandIns):
    ended = subprocess.Popen(["true"])
    ended.wait()
    beside = fleet / f"state/mcp/uv/{AS_OF}"
    kept = [f".running@1.0.pid{os.getpid()}.abcd1234", ".other@1.0.0.abcd1234", "installed@1.0"]
    for name in (*kept, f".killed@1.0.pid{ended.pid}.abcd1234"):
        (beside / name / "part").mkdir(parents=True)
    with mock.patch.dict(os.environ, {"PATH": installers.path, "UV_CACHE_DIR": str(installers.base / "uvcache")}):
        assert cmd_warm_cache(warm_cache_args(fleet)) == 0
    assert sorted(path.name for path in beside.iterdir()) == sorted([*kept, "uvcopied@1.0"])


@pytest.mark.parametrize(("printed", "said"), [
    (("npm error code E404", "npm error 404 Not Found - GET https://registry.npmjs.org/ghost-mcp",
      "npm error 404 Note that you can also install from a tarball",
      "npm error A complete log of this run can be found in: /x/debug-0.log"),
     "npm error code E404; npm error 404 Not Found - GET https://registry.npmjs.org/ghost-mcp"),
    # uv 0.11.7's own words, with UV_NO_WRAP=1.
    (("Using Python 3.14.4 environment at: /x/v", "  × No solution found when resolving dependencies:",
      "  ╰─▶ Because ghost was not found in the package registry and you require ghost==1.0, we can "
      "conclude that your requirements are unsatisfiable."),
     "╰─▶ Because ghost was not found in the package registry and you require ghost==1.0, we can "
     "conclude that your requirements are unsatisfiable."),
    (("  × No solution found when resolving dependencies:",
      "  ╰─▶ Because there is no version of hass-mcp==0.6.0 and you require hass-mcp==0.6.0, we can "
      "conclude that your requirements are unsatisfiable.", "",
      "      hint: `hass-mcp` was filtered by `exclude-newer` to only include packages uploaded before "
      "2020-01-01T23:59:59Z."),
     "╰─▶ Because there is no version of hass-mcp==0.6.0 and you require hass-mcp==0.6.0, we can "
     "conclude that your requirements are unsatisfiable.; hint: `hass-mcp` was filtered by "
     "`exclude-newer` to only include packages uploaded before 2020-01-01T23:59:59Z."),
    (("error: Failed to fetch: `http://127.0.0.1:9/simple/x/`", "  Caused by: tcp connect error"),
     "error: Failed to fetch: `http://127.0.0.1:9/simple/x/`"),
    (("something else", "went wrong"), "went wrong"),
    ((), "(no output)"),
])
def test_a_failed_download_says_why(printed, said):
    script = "import sys; print(*sys.argv[1:], sep='\\n', file=sys.stderr); sys.exit(1)"
    assert mcp_direct.download([sys.executable, "-c", script, *printed]) == (
        "failed", f"{sys.executable} exited 1: {said}")
