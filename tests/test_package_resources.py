"""Installed resource, composition and authoring smoke without service operation."""

import hashlib
from email.parser import BytesParser
from importlib import metadata as importlib_metadata
import json
import sysconfig
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import zipfile

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from claudlobby.commands._setup_parsers import TEMPLATES
from tests.conftest import constructed_env


REPO = Path(__file__).resolve().parents[1]
TEAM_SEEDS = tuple(f"examples/teams/{team}/fleet.yaml" for team in TEMPLATES)


def _run(args, cwd):
    result = subprocess.run(
        [str(arg) for arg in args], cwd=cwd, env=constructed_env(),
        text=True, capture_output=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _pre_move_launcher(package):
    """Restore the launcher and its sibling updater lookup from before the package move."""
    launcher = package / "standalone/installation.py"
    flat = package / "installation.py"
    flat.write_text(launcher.read_text().replace('Path(__file__).parent.parent / "git_update.py"',
                                                'Path(__file__).with_name("git_update.py")'))
    launcher.unlink()


def _source_installation(tmp_path):
    """A real tiny Git checkout, with no built resource/artifact copies."""
    from claudlobby.standalone.installation import Installation, write_installation
    installation = Installation(tmp_path / "installation", tmp_path / "persistent-data")
    source = installation.source
    for name in ("library/voices", "templates", "claudlobby/_runtime_scripts"):
        (source / name).mkdir(parents=True, exist_ok=True)
    for name in ("fleet.yaml.seed", "projects.yaml.seed", ".env.seed.example", "claudlobby/system.yaml"):
        (source / name).write_text("fixture\n")
    shutil.copy2(REPO / "claudlobby/__init__.py", source / "claudlobby/__init__.py")
    shutil.copytree(REPO / "claudlobby/standalone", source / "claudlobby/standalone",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (source / "templates/candidate.txt").write_text("original template\n")
    (source / "claudlobby/_runtime_scripts/fixture.sh").write_text("#!/bin/sh\nexit 0\n")
    (source / "library/voices/example.md").write_text("example voice\n")
    _run(["git", "init", "--quiet", source], tmp_path)
    # Git 2.47 and later end a commit, fetch or merge by detaching `git maintenance run --auto`,
    # which still holds .git/objects/maintenance.lock after the command returns. A test that then
    # deletes this checkout can list that file and find it gone at its unlink (#2717), so no
    # command in this repository starts that maintenance.
    _run(["git", "-C", source, "config", "maintenance.auto", "false"], tmp_path)
    _run(["git", "-C", source, "add", "."], tmp_path)
    _run(["git", "-C", source, "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
          "commit", "--quiet", "-m", "Fixture source"], tmp_path)
    installation.bin.mkdir()
    installation.cli.write_text("# fixture launcher\n")
    installation.data_root.mkdir()
    write_installation(installation)
    return installation


def test_source_fixture_repository_starts_no_git_maintenance(tmp_path, monkeypatch):
    """Neither the fixture's commit nor a later one in its repository starts `git maintenance`,
    which since Git 2.47 outlives the command and races the tests that delete the checkout (#2717)."""
    trace = tmp_path / "trace2.jsonl"
    untraced = constructed_env
    monkeypatch.setattr(sys.modules[__name__], "constructed_env",
                        lambda **env: untraced(GIT_TRACE2_EVENT=trace, **env))
    installation = _source_installation(tmp_path)
    _run(["git", "-C", installation.source, "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
          "commit", "--quiet", "--allow-empty", "-m", "Later commit"], tmp_path)
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    commits = [event for event in events if event.get("event") == "start" and "commit" in event["argv"]]
    assert len(commits) == 2, "the trace must see both commits, or its silence below proves nothing"
    maintenance = [event["argv"] for event in events if "maintenance" in event.get("argv", [])]
    assert not maintenance, maintenance


def test_source_resources_execute_from_explicit_installation_outside_checkout(tmp_path):
    installation = _source_installation(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    output = _run([sys.executable, "-I", "-B", "-c", """
import pathlib, sys
sys.path.insert(0, sys.argv[1])
from claudlobby.standalone.installation import read_installation
from claudlobby.standalone.resources import get_resources, selected_cli
installation = read_installation(pathlib.Path(sys.argv[2]))
resources = get_resources(installation=installation)
assert resources.library == installation.source / 'library'
assert resources.voices == resources.library / 'voices'
assert resources.templates == installation.source / 'templates'
assert resources.seeds == installation.source
assert resources.native == resources.runtime_native == installation.native
assert resources.runtime_library == installation.source / 'library'
assert resources.source_revision == installation.preflight()
assert resources.artifact_id == resources.content_sha256 == ''
assert selected_cli(installation=installation) == installation.cli
assert not (installation.source / 'claudlobby/_artifact.json').exists()
assert not (installation.source / 'claudlobby/_resources').exists()
print(resources.source_revision)
""", installation.source, installation.directory], outside)
    assert output.strip() == installation.preflight()


def test_source_installation_preflight_refuses_dirty_and_wrong_revision(tmp_path):
    from claudlobby.standalone.installation import InstallationError
    installation = _source_installation(tmp_path)
    revision = installation.preflight()
    with pytest.raises(InstallationError, match="revision"):
        installation.preflight(expected_revision="0" * len(revision))
    template = installation.source / "templates/candidate.txt"
    template.write_text("operator edit must survive\n")
    with pytest.raises(InstallationError, match="dirty"):
        installation.preflight()
    assert template.read_text() == "operator edit must survive\n"
    template.write_text("original template\n")
    (installation.source / "untracked.txt").write_text("untracked work\n")
    with pytest.raises(InstallationError, match="dirty"):
        installation.preflight()
    assert (installation.source / "untracked.txt").read_text() == "untracked work\n"


def test_candidate_resources_keep_final_runtime_paths(tmp_path):
    from claudlobby.standalone.resources import get_resources, selected_cli
    installation = _source_installation(tmp_path)
    candidate = tmp_path / "candidate"
    _run(["git", "clone", "--quiet", "--no-hardlinks", installation.source, candidate], tmp_path)
    (candidate / "templates/candidate.txt").write_text("candidate bytes\n")
    _run(["git", "-C", candidate, "add", "."], tmp_path)
    _run(["git", "-C", candidate, "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
          "commit", "--quiet", "-m", "Candidate"], tmp_path)
    resources = get_resources(installation=installation, checkout=candidate)
    assert (resources.templates / "candidate.txt").read_text() == "candidate bytes\n"
    assert resources.native == candidate / "claudlobby/_runtime_scripts"
    assert resources.runtime_native == installation.native
    assert resources.runtime_library == installation.source / "library"
    assert resources.source_revision != installation.preflight()
    rendered_paths = f"{selected_cli(installation=installation)}\n{resources.runtime_native}\n{resources.runtime_library}\n"
    assert str(candidate) not in rendered_paths
    assert str(installation.bin) in rendered_paths and str(installation.source) in rendered_paths


def test_installation_selection_is_explicit_and_data_stays_separate(tmp_path, monkeypatch):
    from claudlobby.standalone.installation import Installation, InstallationError
    from claudlobby.standalone.resources import get_resources, selected_cli
    installation = _source_installation(tmp_path)
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(installation.directory))
    monkeypatch.chdir(installation.data_root)
    assert get_resources().installation == installation
    assert selected_cli() == installation.cli
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(tmp_path / "missing"))
    with pytest.raises(InstallationError):
        get_resources()
    for directory, data in ((installation.directory, installation.source / "data"),
                            (installation.data_root / "nested", installation.data_root)):
        with pytest.raises(InstallationError, match="separate"):
            Installation(directory, data)


def test_source_resource_reads_do_not_scan_dirty_checkout(tmp_path, monkeypatch):
    import claudlobby.standalone.installation as owner
    from claudlobby.standalone.resources import get_resources
    installation = _source_installation(tmp_path)
    (installation.source / "untracked.txt").write_text("pending operator work\n")
    commands = []
    run = owner.subprocess.run
    def recorded(argv, **kwargs):
        commands.append(argv)
        return run(argv, **kwargs)
    monkeypatch.setattr(owner.subprocess, "run", recorded)
    assert get_resources(installation=installation).source_revision
    assert not any("status" in command for command in commands)


def test_installation_record_cannot_rebind_data_or_accept_nested_git_root(tmp_path):
    from claudlobby.standalone.installation import Installation, InstallationError, write_installation
    installation = _source_installation(tmp_path)
    with pytest.raises(InstallationError, match="another data root"):
        write_installation(Installation(installation.directory, tmp_path / "other-data"))
    # Git's parent search must not silently accept a directory inside a repo.
    nested = Installation(installation.source / "nested-installation", tmp_path / "other-data")
    nested.source.mkdir(parents=True)
    with pytest.raises(InstallationError, match="exact Git checkout root"):
        nested.preflight()


def test_source_resources_refuse_unbound_candidate_and_escaping_resources(tmp_path):
    from claudlobby.standalone.installation import InstallationError
    from claudlobby.standalone.resources import get_resources
    installation = _source_installation(tmp_path)
    with pytest.raises(InstallationError, match="explicit installation"):
        get_resources(checkout=installation.source)
    templates = installation.source / "templates"
    shutil.rmtree(templates)
    outside = tmp_path / "foreign-templates"
    outside.mkdir()
    templates.symlink_to(outside, target_is_directory=True)
    with pytest.raises(InstallationError, match="resources are incomplete"):
        get_resources(installation=installation)


def _stable_launcher(tmp_path):
    from claudlobby.standalone.installation import install_launcher
    installation = _source_installation(tmp_path)
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    return installation


def test_stable_launcher_requires_explicit_host_interpreter(tmp_path):
    from claudlobby.standalone.installation import InstallationError, install_launcher
    installation = _source_installation(tmp_path)
    with pytest.raises(InstallationError, match="absolute host Python"):
        install_launcher(installation, interpreter=Path("python3"))
    assert installation.cli.read_text() == "# fixture launcher\n"


def _launch(installation, *args, **env):
    return subprocess.run([str(installation.cli), *map(str, args)], cwd=installation.data_root,
                          env=constructed_env(**env), capture_output=True, text=True, timeout=30)


def test_source_update_requires_the_installed_launcher(capsys):
    from claudlobby.__main__ import main

    with pytest.raises(SystemExit) as help_requested:
        main(["update", "--help"])
    assert help_requested.value.code == 0
    help_text = capsys.readouterr().out
    assert "installed launcher" in help_text and "--json" in help_text
    assert main(["update"]) == 6
    assert "installed launcher" in capsys.readouterr().err
    assert main(["update", "--json"]) == 6
    answer = json.loads(capsys.readouterr().out)
    assert answer["error"]["code"] == "unavailable" and "installed launcher" in answer["error"]["message"]
    assert main(["--host", "example", "--json", "update"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_argument"
    with pytest.raises(SystemExit) as abbreviated:
        main(["update", "--j"])
    assert abbreviated.value.code == 2


def test_stable_launcher_executes_actual_source_cli_without_resource_copies(tmp_path):
    installation = _stable_launcher(tmp_path)
    shutil.copytree(REPO / "claudlobby", installation.source / "claudlobby", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("_artifact.json", "_resources", "__pycache__"))
    (installation.source / "claudlobby/__init__.py").write_text('__version__ = "source-fixture"\n')
    _run([sys.executable, "-m", "venv", "--without-pip", installation.environment], tmp_path)
    purelib = Path(_run([installation.environment / "bin/python", "-c",
                        "import sysconfig; print(sysconfig.get_path('purelib'))"], tmp_path).strip())
    # Reuse the already installed test dependencies, without an installer/network.
    (purelib / "test-dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n")
    outcome = _launch(installation, "--version")
    assert outcome.returncode == 0, outcome.stderr
    assert outcome.stdout == "claudlobby source-fixture\n"
    assert not (installation.source / "claudlobby/_artifact.json").exists()
    assert not (installation.source / "claudlobby/_resources").exists()
    (installation.data_root / "state").mkdir(exist_ok=True)
    (installation.data_root / "state/update.json").write_text('{"schema":1,"maintenance":false,"phase":"saving"}')
    for selector in (("--host=mini",), ("--host", "mini")):
        refused = _launch(installation, *selector, "--json", "host", "update", "status")
        assert refused.returncode == 2, refused.stderr
        assert json.loads(refused.stdout)["error"]["code"] == "invalid_argument"
        missing = _launch(installation, *selector, "--json", "fleet", "list")
        assert missing.returncode in (3, 4), missing.stderr
        assert json.loads(missing.stdout)["command"] == "fleet.list"
    # Quiescing bots still need the CLI until the updater raises maintenance.
    assert _launch(installation, "--version").stdout == "claudlobby source-fixture\n"


@pytest.mark.parametrize("record", [
    {"schema": 1, "maintenance": True, "phase": "stopping"},
    {"schema": 2, "maintenance": False, "phase": "complete"},
    {"schema": 1, "phase": "complete"},
    {"schema": 1, "maintenance": 0, "phase": "complete"},
    "not-json",
])
def test_stable_launcher_fences_before_loading_missing_source_or_environment(tmp_path, record):
    installation = _stable_launcher(tmp_path)
    (installation.data_root / "state").mkdir(exist_ok=True)
    (installation.data_root / "state/update.json").write_text(record if isinstance(record, str) else json.dumps(record))
    shutil.rmtree(installation.source)
    outcome = _launch(installation, "--version")
    assert outcome.returncode != 0
    assert "maintenance" in outcome.stderr and "Traceback" not in outcome.stderr
    assert not outcome.stdout


def test_stable_launcher_rejects_wrong_root_before_import(tmp_path):
    installation = _stable_launcher(tmp_path)
    other = tmp_path / "other-data"
    for args, env in ((("--root", other, "--version"), {}),
                      ((f"--root={other}", "--version"), {}),
                      (("--roo", other, "--version"), {}),
                      (("--version",), {"CLAUDLOBBY_ROOT": str(other)})):
        outcome = _launch(installation, *args, **env)
        assert outcome.returncode != 0 and "data root" in outcome.stderr
        assert "Traceback" not in outcome.stderr


@pytest.mark.parametrize("prefix", [(), ("--json",), ("--j",), ("--fl", "example"),
                                    ("--fl=example",), ("--verb",), ("--se",)],
                         ids=["plain", "json", "json-prefix", "fleet-prefix", "inline-fleet-prefix",
                              "verbose-prefix", "seed-prefix"])
def test_stable_launcher_update_route_is_independent_and_never_falls_back(tmp_path, prefix):
    installation = _stable_launcher(tmp_path)
    missing = _launch(installation, *prefix, "host", "update", "status")
    assert missing.returncode != 0 and "updater is unavailable" in missing.stderr
    updater = installation.bin / "claudlobby-update"
    updater.write_text(f"#!{Path(sys.executable).resolve()}\nimport sys\nprint('independent update ' + sys.argv[-1])\n")
    updater.chmod(0o755)
    shutil.rmtree(installation.source)
    (installation.data_root / "state").mkdir(exist_ok=True)
    (installation.data_root / "state/update.json").write_text('{"schema":1,"maintenance":true,"phase":"cutover"}')
    outcome = _launch(installation, *prefix, "host", "update", "status")
    assert outcome.returncode == 0 and outcome.stdout == "independent update status\n"
    local = _launch(installation, "--host=local", *prefix, "host", "update", "status")
    assert local.stdout == "independent update status\n"
    for action in ("runtime", "siblings"):
        outcome = _launch(installation, *prefix, "host", "update", action)
        assert outcome.returncode != 0 and "maintenance" in outcome.stderr
        assert "independent update" not in outcome.stdout


def _wheel_payload(path):
    with zipfile.ZipFile(path) as wheel:
        return {
            item.filename: (wheel.read(item), (item.external_attr >> 16) & 0o111)
            for item in wheel.infolist() if item.filename.startswith("claudlobby/")
        }


def _asset_hashes(package):
    paths = [package / "system.yaml", package / "_artifact.json"]
    for directory in ("_resources", "_runtime_scripts"):
        paths.extend(path for path in (package / directory).rglob("*") if path.is_file())
    return {
        path.relative_to(package).as_posix(): (
            hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mode & 0o111,
        ) for path in paths
    }


def _copy_installed_dependencies(wheel, installed):
    """Copy this wheel's core dependency closure from the test interpreter.

    A nested --system-site-packages venv sees the base interpreter's packages,
    not its parent venv's. Use the wheel's requirements and installed RECORDs
    instead, without downloading or adding the source checkout to sys.path.
    """
    with zipfile.ZipFile(wheel) as archive:
        metadata_file, = [name for name in archive.namelist()
                          if name.endswith(".dist-info/METADATA")]
        metadata = BytesParser().parsebytes(archive.read(metadata_file))
    pending = [Requirement(value) for value in metadata.get_all("Requires-Dist", [])
               if Requirement(value).marker is None
               or Requirement(value).marker.evaluate({"extra": ""})]
    copied, expanded = set(), set()
    while pending:
        requirement = pending.pop()
        name = canonicalize_name(requirement.name)
        assert name != "claudlobby", "dependency closure must not copy the source package"
        distribution = importlib_metadata.distribution(requirement.name)
        assert requirement.specifier.contains(distribution.version, prereleases=True), (
            f"Installed {name}=={distribution.version} does not satisfy {requirement}")
        if name not in copied:
            source_root = Path(distribution.locate_file("")).resolve()
            files = distribution.files
            assert files is not None, f"{name} has no installed file inventory"
            assert any(str(path).endswith(".dist-info/WHEEL") for path in files), (
                f"{name} must be an installed wheel, not an editable source dependency")
            for relative in files:
                relative = Path(relative)
                if (relative.is_absolute() or ".." in relative.parts
                        or "__pycache__" in relative.parts or relative.suffix in {".pyc", ".pyo"}):
                    continue
                source = Path(distribution.locate_file(relative)).resolve()
                if not source.is_relative_to(source_root):
                    continue
                assert source.is_file(), f"{name} installed file is missing: {relative}"
                destination = installed / relative
                assert destination.resolve().is_relative_to(installed.resolve())
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists():
                    assert destination.read_bytes() == source.read_bytes(), (
                        f"Dependency files conflict at {relative}")
                else:
                    shutil.copy2(source, destination)
            copied.add(name)
        for extra in {"", *requirement.extras}:
            if (name, extra) in expanded:
                continue
            expanded.add((name, extra))
            for value in distribution.requires or []:
                dependency = Requirement(value)
                if dependency.marker is None or dependency.marker.evaluate({"extra": extra}):
                    pending.append(dependency)
    return sorted(copied)


def test_installed_resources_match_direct_and_sdist_wheels(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    for directory in ("claudlobby", "library", "templates", "missions", "examples"):
        shutil.copytree(REPO / directory, source / directory,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "_artifact.json", "_resources"))
    for name in ("pyproject.toml", "setup.py", "README.md", ".gitignore", "fleet.yaml.seed", "fleet.yaml.example",
                 "projects.yaml.seed", ".env.seed.example"):
        shutil.copy2(REPO / name, source / name)
    removed_module = source / "claudlobby/_removed_for_build_smoke.py"
    removed_module.write_text("REMOVED_BUILD_SMOKE = True\n")
    # A private local revision lets the real bundle consumer validate its wheel identity.
    _run(["git", "init", "--quiet"], source)
    _run(["git", "add", "."], source)
    assert set(TEAM_SEEDS) <= set(_run(["git", "ls-files"], source).splitlines())
    _run(["git", "-c", "user.name=Build fixture", "-c", "user.email=fixture@example.invalid",
          "commit", "--quiet", "-m", "Record isolated package fixture"], source)
    ignored = ("voices/local/operator.md", "library/skills/printify/config.json",
               "claudlobby/_runtime_scripts/fleet-state.json", "examples/teams/private/fleet.yaml")
    for name in ignored:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("PRIVATE-OPERATOR-FIXTURE-DO-NOT-PACKAGE\n")
    assert _run(["git", "check-ignore", "examples/teams/private/fleet.yaml"], source).strip() == "examples/teams/private/fleet.yaml"

    before_removal = tmp_path / "before-removal"
    _run([sys.executable, "-m", "build", "--no-isolation", "--wheel",
          "--outdir", before_removal, source], tmp_path)
    assert "claudlobby/_removed_for_build_smoke.py" in _wheel_payload(
        next(before_removal.glob("*.whl")))
    removed_module.unlink()
    direct, rebuilt = tmp_path / "direct", tmp_path / "rebuilt"
    _run([sys.executable, "-m", "build", "--no-isolation", "--wheel",
          "--outdir", direct, source], tmp_path)
    # The frontend's default builds an sdist and then builds the wheel FROM it.
    _run([sys.executable, "-m", "build", "--no-isolation",
          "--outdir", rebuilt, source], tmp_path)
    direct_payload = _wheel_payload(next(direct.glob("*.whl")))
    wheel = next(rebuilt.glob("*.whl"))
    payload = _wheel_payload(wheel)
    assert payload == direct_payload
    assert "claudlobby/_removed_for_build_smoke.py" not in payload
    assert all(b"PRIVATE-OPERATOR-FIXTURE-DO-NOT-PACKAGE" not in contents
               for contents, _ in payload.values())

    source_inputs = {source / "setup.py", source / "pyproject.toml"}
    # Assert complete base assets, not just a sentinel file in each directory.
    for directory in ("library", "templates"):
        expected = {path.relative_to(source).as_posix(): path for path in
                    (source / directory).rglob("*") if path.is_file()
                    and path.relative_to(source).as_posix() not in ignored}
        prefix = "claudlobby/_resources/"
        actual = {name.removeprefix(prefix) for name in payload
                  if name.startswith(prefix + directory + "/")}
        assert actual == set(expected)
        for name, path in expected.items():
            assert payload[prefix + name] == (path.read_bytes(), path.stat().st_mode & 0o111)
        source_inputs.update(expected.values())
    # Voices are library content (#2150): they ship there and nowhere else.
    assert "claudlobby/_resources/library/voices/vito-corleone.md" in payload
    assert not any(name.startswith("claudlobby/_resources/voices/") for name in payload)
    for name in ("fleet.yaml.seed", "fleet.yaml.example", "projects.yaml.seed", ".env.seed.example",
                 "missions/fleet.md.seed", *TEAM_SEEDS):
        assert payload["claudlobby/_resources/seeds/" + name][0] == (source / name).read_bytes()
        source_inputs.add(source / name)
    assert payload["claudlobby/system.yaml"][0] == (source / "claudlobby/system.yaml").read_bytes()
    probe = source / "claudlobby/preinstall/host-readiness-probe.sh"
    assert payload["claudlobby/preinstall/host-readiness-probe.sh"] == (probe.read_bytes(), 0o111)
    installer = source / "claudlobby/preinstall/host-install-v1.sh"
    assert payload["claudlobby/preinstall/host-install-v1.sh"] == (installer.read_bytes(), 0o111)
    entry = source / "claudlobby/preinstall/linux-system-entry-v1.sh"
    assert payload["claudlobby/preinstall/linux-system-entry-v1.sh"] == (entry.read_bytes(), 0o111)

    native = {name.removeprefix("claudlobby/_runtime_scripts/") for name in payload
              if name.startswith("claudlobby/_runtime_scripts/")}
    # Runtime scripts install at their authored package path, never twice.
    assert not any(name.startswith("claudlobby/_native/") for name in payload)
    with zipfile.ZipFile(wheel) as archive:
        assert not any(name.startswith("lib/") for name in archive.namelist())
    assert {"keepalive.sh", "lib-common.sh", "supervisor.sh", "git-credential-github-app",
            "plane-socket-client.py"} <= native
    assert "env-tiers.sh" not in native
    assert "claudlobby/standalone/env_files.py" in payload
    assert not native.intersection({"setup-fleet", "setup-fleets"})
    assert not any(name.startswith(("rehearse-", "ab-", "boot-strand-", "plane-canary-"))
                   for name in native)
    assert not native.intersection({
        "CLAUDE.md", "coldstart-harness.sh", "freshbox-boot-gate.sh",
        "naked-bot-observe.py", "plane-durability-driver.py", "send-size-probe.sh",
        "validate-bot-change.sh", "vault-git-base-rate.py", "personal/finance-presync.sh",
    })
    for name in native:
        path = source / "claudlobby/_runtime_scripts" / name
        assert payload["claudlobby/_runtime_scripts/" + name] == (path.read_bytes(), path.stat().st_mode & 0o111)
        source_inputs.add(path)
    for name in payload:
        if not name.startswith(("claudlobby/_resources/", "claudlobby/_runtime_scripts/")):
            if name != "claudlobby/_artifact.json":
                source_inputs.add(source / name)

    metadata = json.loads(payload["claudlobby/_artifact.json"][0])
    digest = hashlib.sha256()
    for path in sorted(source_inputs):
        record = [path.relative_to(source).as_posix(), path.stat().st_mode & 0o111,
                  hashlib.sha256(path.read_bytes()).hexdigest()]
        digest.update((json.dumps(record, separators=(",", ":")) + "\n").encode())
    assert metadata["content_sha256"] == digest.hexdigest()
    revision = _run(["git", "rev-parse", "HEAD"], source).strip()
    assert metadata["source_revision"] == revision
    assert metadata["artifact_id"] == revision + "-" + digest.hexdigest()
    assert "release_id" not in metadata
    assert not set(metadata["resource_sources"]).intersection(ignored)
    with tarfile.open(next(rebuilt.glob("*.tar.gz"))) as archive:
        prefix = archive.getnames()[0].split("/")[0] + "/"
        assert json.load(archive.extractfile(prefix + "claudlobby/_artifact.json")) == metadata
        assert all(prefix + path.relative_to(source).as_posix() in archive.getnames()
                   for path in source_inputs)
        assert prefix + "bin/claudlobby" not in archive.getnames()
        assert not any(prefix + name in archive.getnames() for name in ignored)
        assert not any(prefix + "claudlobby/_runtime_scripts/" + name in archive.getnames()
                       for name in ("CLAUDE.md", "personal/finance-presync.sh"))
        assert len(archive.getnames()) == len(set(archive.getnames()))

    release = tmp_path / "release"
    _run([sys.executable, "-m", "venv", release], tmp_path)
    python, cli = release / "bin/python", release / "bin/claudlobby"
    # Install only into the private environment. Populate its dependency closure
    # from the current test interpreter's installed distributions below.
    _run([python, "-m", "pip", "install", "--ignore-installed", "--no-deps",
          "--no-index", "--no-compile", wheel], tmp_path)
    installed = Path(_run([python, "-I", "-c",
                          "import sysconfig; print(sysconfig.get_path('purelib'))"], tmp_path).strip())
    dependencies = _copy_installed_dependencies(wheel, installed)
    _run([sys.executable, "-I", "-S", "-B", "-c", """
import sys
sys.path.insert(0, sys.argv[1])
from claudlobby.standalone.resources import get_resources
try:
    get_resources()
except RuntimeError as exc:
    assert 'not built' in str(exc)
else:
    raise AssertionError('unbuilt checkout was accepted as an installed release')
""", source], tmp_path)
    source.rename(tmp_path / "source-unavailable")
    # -S removes third-party packages, -I removes ambient Python configuration.
    # Reading paths/identity must work using only the installed artifact + stdlib.
    script = """
import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
from claudlobby.standalone.resources import get_resources
r = get_resources()
assert all(path.is_absolute() and path.exists() for path in
           (r.library, r.voices, r.templates, r.seeds, r.native, r.system_yaml))
assert r.native.is_relative_to(pathlib.Path(sys.argv[1]).resolve())
assert (r.native / 'git-credential-github-app').stat().st_mode & 0o111
assert (r.seeds / '.env.seed.example').is_file()
assert (r.seeds / 'missions/fleet.md.seed').is_file()
assert (r.seeds / 'examples/teams/revenue-web-app/fleet.yaml').is_file()
assert not {'yaml', 'jinja2', 'pydantic'} & sys.modules.keys()
assert not hasattr(r, 'release_id')
print(json.dumps({'artifact_id': r.artifact_id, 'content_sha256': r.content_sha256}))
"""
    installed_identity = json.loads(_run(
        [python, "-I", "-S", "-B", "-c", script, installed], tmp_path))
    assert installed_identity == {key: metadata[key] for key in installed_identity}
    # The installed consumer works with the source tree unavailable, not by
    # resolving a nearby repository recipe.
    _run([python, "-I", "-B", "-c", """
from pathlib import Path
from claudlobby.commands.setup import _template_config
from claudlobby.config import load_fleet_snapshot
content = _template_config('revenue-web-app', 'shop', 'example-org/shop', 'Improve checkout tests')
fleet, _ = load_fleet_snapshot(Path('/unused/fleet.yaml'), content, None)
assert fleet.name == 'shop' and fleet.service_prefix == 'com.claudlobby.shop'
assert set(fleet.bots) == {'lead', 'engineer', 'reviewer'}
assert all(bot.scope.repos == ['example-org/shop'] for bot in fleet.bots.values())
assert 'Improve checkout tests' in fleet.mission
assert all(not bot.channels and not bot.remote_control for bot in fleet.bots.values())
import os
os.environ['HOME'] = str(Path.cwd())
project = Path.cwd() / 'local-project'
project.mkdir()
local = _template_config('local-project', 'local-team', None, 'Review local code', project_directory=str(project))
local_fleet, _ = load_fleet_snapshot(Path('/unused/fleet.yaml'), local, None)
assert set(local_fleet.bots) == {'lead', 'engineer', 'reviewer'}
assert not local_fleet.plugins.required
assert all(not bot.connectors and (bot.scope is None or not bot.scope.repos) and bot.mounts == {'project': str(project)} for bot in local_fleet.bots.values())
"""], tmp_path)
    template_help = _run([cli, "fleet", "setup", "--help"], tmp_path)
    assert "--template {" + ",".join(TEMPLATES) + "}" in " ".join(template_help.split()) and "--repository OWNER/REPO" in template_help

    data, outside = tmp_path / "data", tmp_path / "outside"
    data.mkdir()
    outside.mkdir()
    assert not data.resolve().is_relative_to(REPO.resolve())
    (data / "fleet.yaml").write_text("""fleet:
  name: installed-smoke
  manager: manager
  service_prefix: com.installed-smoke
  system_defaults: false
  defaults:
    channels: []
  bots:
    manager:
      expertise: [orchestration]
    worker:
      expertise: [software-engineering]
      skills: [installed-smoke]
""")
    package = installed / "claudlobby"
    immutable_before = _asset_hashes(package)
    _run([cli, "--root", data, "library", "create", "--kind", "skill", "--name", "installed-smoke",
          "--description", "Authored outside the installed package"], outside)
    authored = data / "library/skills/installed-smoke/SKILL.md"
    assert "Authored outside the installed package" in authored.read_text()
    assert not authored.resolve().is_relative_to(package.resolve())

    # No sys.path or resource injection: these imports must come from the
    # installed wheel while the working directory and data root are unrelated.
    _run([python, "-I", "-B", "-c", """
import importlib.metadata, pathlib, sys
import claudlobby
from claudlobby.activation_state import ActivationError
from claudlobby.context import resolve_context
from claudlobby.composer import compose_fleet
from claudlobby.plane.owner_access import VerifiedReader
from claudlobby.plane.owner_messages import OwnerMessages
assert "starlette" not in sys.modules
from claudlobby.standalone.resources import get_resources, selected_cli
root, package, cli = map(pathlib.Path, sys.argv[1:4])
assert pathlib.Path(claudlobby.__file__).resolve().parent == package.resolve()
for name in sys.argv[4:]:
    distribution = importlib.metadata.distribution(name)
    assert pathlib.Path(distribution.locate_file('')).resolve() == package.parent.resolve()
resources = get_resources()
assert resources.native == package / '_runtime_scripts'
assert selected_cli() == cli
context = resolve_context(root=root)
assert context.paths.package == resources
assert context.fleet.manager == 'manager'
assert all(bot.channels == [] for bot in context.fleet.bots.values())
assert context.paths.find_library_file('expertise', 'orchestration') == resources.library / 'expertise/orchestration.md'
# Wheel resources still support inspection and authoring, but cannot create a
# second native runtime outside the managed Git installation.
try:
    compose_fleet(context.fleet, context.paths)
except ActivationError as error:
    assert str(error) == 'native unit generation requires a managed Git installation'
else:
    raise AssertionError('wheel-only composition admitted a native runtime')
assert not list(context.paths.runtime_bots.rglob('bot.conf'))
assert not list(context.paths.runtime_bots.rglob('*.plist'))
assert not list(context.paths.runtime_bots.rglob('*.service'))
""", data, package, cli, *dependencies], outside)
    assert _asset_hashes(package) == immutable_before
    assert not any((data / name).exists() for name in (".git", "pyproject.toml", "claudlobby", "lib"))


def test_public_launcher_foreground_owner_action_uses_positive_operator_proof(tmp_path):
    """Actual launcher/interpreter/serve dispatch; native ancestry is the fixture seam."""
    installation = _stable_launcher(tmp_path)
    shutil.copytree(REPO / "claudlobby", installation.source / "claudlobby", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("_artifact.json", "_resources", "__pycache__"))
    main = installation.source / "claudlobby/__main__.py"
    shutil.copy2(main, main.with_name("_test_original_main.py"))
    main.write_text("""
import json
from ._test_original_main import main as original_main

def main(argv):
    from .commands import operator_context
    from .plane import owner_server
    from .plane.owner_service import admitted_action, check_action_process
    checks = []
    operator_context.require_operator_context = lambda root, **_k: checks.append(root)
    def serve(root, *, package, **kwargs):
        class Action:
            @admitted_action
            def perform(self):
                check_action_process(self.root, self.package)
                assert checks == [root]
                print(json.dumps({"foreground_action": "admitted", "root": str(root)}))
        action = Action()
        action.root, action.package = root, package
        action.perform()
    owner_server.serve = serve
    return original_main(argv)
""")
    _run(["git", "-C", installation.source, "add", "."], tmp_path)
    _run(["git", "-C", installation.source, "-c", "user.name=Example", "-c",
          "user.email=example@example.invalid", "commit", "--quiet", "-m", "Foreground fixture"], tmp_path)
    _run([sys.executable, "-m", "venv", "--without-pip", installation.environment], tmp_path)
    purelib = Path(_run([installation.environment / "bin/python", "-c",
                        "import sysconfig; print(sysconfig.get_path('purelib'))"], tmp_path).strip())
    (purelib / "test-dependencies.pth").write_text("\n".join(
        entry for entry in sys.path if "site-packages" in entry and Path(entry).is_dir()) + "\n")
    outcome = _launch(installation, "--root", installation.data_root, "host", "owner", "serve",
                      "--origin", "https://example.invalid", "--tailscale", "/bin/false")
    assert outcome.returncode == 0, outcome.stdout + outcome.stderr
    assert json.loads(outcome.stdout.splitlines()[0]) == {
        "foreground_action": "admitted", "root": str(installation.data_root)}
    assert "Owner server stopped." in outcome.stdout


_SETUP_BINDING=['00000000-0000-4000-8000-000000000009','00000000-0000-4000-8000-000000000010','b'*64,'a'*40]


def _setup_status_entry(installation,body):
    # Synthetic independent read-only updater; production launcher/wait/exec are real.
    target=installation.bin/'claudlobby-update'
    target.write_text('#!'+str(Path(sys.executable).resolve())+'\n'+body)
    target.chmod(0o755)
    return target


def _until_file(path,condition=lambda text:bool(text)):
    import time
    deadline=time.monotonic()+8
    while time.monotonic()<deadline:
        if path.exists() and condition(path.read_text()):return
        time.sleep(.02)
    pytest.fail('owned setup fixture did not reach its boundary: '+str(path))


def test_setup_continuation_exec_releases_old_lease_waits_without_source_then_loads_new_code(tmp_path):
    import fcntl,os,time
    installation=_stable_launcher(tmp_path)
    _run([sys.executable,'-m','venv','--without-pip',installation.environment],tmp_path)
    root=installation.data_root;state=root/'state';reads=root/'status-reads'
    record={'schema':1,'request_id':_SETUP_BINDING[1],'target':_SETUP_BINDING[3],
        'config_fingerprint':_SETUP_BINDING[2],'phase':'restore','maintenance':True,'health_errors':{},'config_committed':False}
    status=root/'status.json';status.write_text(json.dumps(record))
    _setup_status_entry(installation,"""import json,os,sys
from pathlib import Path
root=Path(sys.argv[sys.argv.index('--root')+1])
assert sys.argv[-5:]==['host','update','status','--full','--json']
assert not any(name.startswith('claudlobby') for name in sys.modules)
assert sys.flags.isolated and sys.flags.no_site
with (root/'status-reads').open('a') as f:f.write(str(os.getpid())+'\\n')
print(json.dumps({'read_only':True,'update':json.loads((root/'status.json').read_text())}))
""")
    main=installation.source/'claudlobby/__main__.py'
    main.write_text("""import os
from .standalone.installation import Installation,setup_handoff_argv
from pathlib import Path
def main(argv):
    installation=Installation(Path(os.environ['CLAUDLOBBY_INSTALLATION']),Path(os.environ['CLAUDLOBBY_ROOT']))
    data={'state':'launch_handoff',**dict(zip(('generation','request_id','config_fingerprint','source_revision'),"""+repr(_SETUP_BINDING)+"""))}
    command=setup_handoff_argv(installation,data)
    os.execve(command[0],command,dict(os.environ))
""")
    process=subprocess.Popen([str(installation.cli),'start-handoff'],cwd=root,env=constructed_env(),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    saved_source=installation.directory/'offline-src';saved_env=installation.directory/'offline-env';exclusive=None
    try:
        _until_file(reads)
        exclusive=os.open(state/'runtime-use.lock',os.O_RDONLY)
        fcntl.flock(exclusive,fcntl.LOCK_EX|fcntl.LOCK_NB)  # The old guide's CLOEXEC reader is gone.
        installation.source.rename(saved_source);installation.environment.rename(saved_env)
        count=len(reads.read_text().splitlines())
        _until_file(reads,lambda text:len(text.splitlines())>count)
        assert process.poll() is None  # Stable wait imported neither unavailable tree.
        saved_source.rename(installation.source);saved_env.rename(installation.environment)
        main.write_text("""import fcntl,json,os,sys
from pathlib import Path
def main(argv):
    root=Path(os.environ['CLAUDLOBBY_ROOT']);fd=os.open(root/'state/runtime-use.lock',os.O_RDONLY)
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:pass
        else:raise AssertionError('fresh current admission has no reader')
    finally:os.close(fd)
    print(json.dumps({'new_code':True,'argv':argv,'isolated':bool(sys.flags.isolated)}))
    return 0
""")
        os.close(exclusive);exclusive=None
        record.update(phase='done',maintenance=False,config_committed=True)
        temporary=root/'next-status';temporary.write_text(json.dumps(record));temporary.replace(status)
        output,errors=process.communicate(timeout=10)
        assert process.returncode==0,errors
        result=json.loads(output)
        assert result=={'new_code':True,'isolated':True,'argv':['--root',str(root),'host','owner','setup','--_finish-setup',*_SETUP_BINDING]}
    finally:
        if exclusive is not None:os.close(exclusive)
        if saved_source.exists():saved_source.rename(installation.source)
        if saved_env.exists():saved_env.rename(installation.environment)
        if process.poll() is None:process.terminate();process.wait(timeout=5)


@pytest.mark.parametrize('number',[2,15])
def test_setup_wait_cancellation_reaps_only_its_read_child_without_importing_runtime(tmp_path,number):
    import os,time
    installation=_stable_launcher(tmp_path);root=installation.data_root
    _setup_status_entry(installation,"""import os,sys,time
from pathlib import Path
root=Path(sys.argv[sys.argv.index('--root')+1]);(root/'read-pid').write_text(str(os.getpid()))
while True:time.sleep(.1)
""")
    other=subprocess.Popen([sys.executable,'-I','-S','-c','import time;time.sleep(60)'],env=constructed_env())
    process=subprocess.Popen([str(installation.cli),'--root',str(root),'_setup-wait',*_SETUP_BINDING],cwd=root,env=constructed_env(),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        _until_file(root/'read-pid');child=int((root/'read-pid').read_text())
        process.send_signal(number);output,errors=process.communicate(timeout=8)
        assert process.returncode==128+number and _SETUP_BINDING[1] in errors
        with pytest.raises(ProcessLookupError):os.kill(child,0)
        assert other.poll() is None
        assert not installation.environment.exists()
    finally:
        if process.poll() is None:process.kill();process.wait(timeout=3)
        other.terminate();other.wait(timeout=3)


@pytest.mark.parametrize('change',['old-launcher','extra-field','bad-binding'])
def test_setup_handoff_refuses_incompatible_or_unbound_entry_before_exec(tmp_path,change):
    from claudlobby.standalone.installation import setup_handoff_argv,InstallationError
    installation=_stable_launcher(tmp_path)
    data={'state':'launch_handoff',**dict(zip(('generation','request_id','config_fingerprint','source_revision'),_SETUP_BINDING))}
    if change=='old-launcher':installation.cli.write_text('#!'+str(Path(sys.executable).resolve())+'\nraise SystemExit(6)\n')
    elif change=='extra-field':data['command']='unapproved'
    else:data['request_id']='wrong'
    with pytest.raises(InstallationError):setup_handoff_argv(installation,data)


@pytest.mark.parametrize("change", ["malformed", "duplicate", "replacement", "health", "maintenance", "refused",
                                    "stage_error"])
def test_setup_wait_refuses_unknown_or_unhealthy_status_without_runtime_import(tmp_path, change):
    installation = _stable_launcher(tmp_path)
    record = {"schema": 1, "request_id": _SETUP_BINDING[1], "target": _SETUP_BINDING[3],
              "config_fingerprint": _SETUP_BINDING[2], "phase": "done", "maintenance": False,
              "health_errors": {}, "config_committed": True}
    if change == "replacement":
        record["request_id"] = _SETUP_BINDING[0]
    elif change == "health":
        record["health_errors"] = {"fixture": "not ready"}
    elif change == "maintenance":
        record["maintenance"] = True
    elif change == "stage_error":
        record["stage_error"] = "fixture stage failed"
    payload = json.dumps({"read_only": True, "update": record})
    if change == "malformed":
        payload = "not JSON"
    elif change == "duplicate":
        payload = '{"read_only":true,"read_only":true,"update":{}}'
    _setup_status_entry(installation, "import sys\nprint(" + repr(payload) + ")\nraise SystemExit(" + ("6" if change == "refused" else "0") + ")\n")
    outcome = _launch(installation, "--root", installation.data_root, "_setup-wait", *_SETUP_BINDING)
    assert outcome.returncode == 6
    assert _SETUP_BINDING[1] in outcome.stderr and "inspect the original operation" in outcome.stderr
    assert not installation.environment.exists()


def test_setup_wait_timeout_reaps_owned_status_reader_and_retains_original_refs(tmp_path, capsys, monkeypatch):
    import os
    from claudlobby.standalone.installation import _setup_wait, InstallationError
    installation = _stable_launcher(tmp_path)
    _setup_status_entry(installation, """import os,sys,time
from pathlib import Path
root=Path(sys.argv[sys.argv.index('--root')+1]);(root/'read-pid').write_text(str(os.getpid()))
while True:time.sleep(.1)
""")
    real = subprocess.Popen

    def running(*args, **kwargs):
        """The read's time counts from here, so a slow computer cannot spend it before the reader runs."""
        process = real(*args, **kwargs)
        try:
            _until_file(installation.data_root / "read-pid")
        except BaseException:
            process.kill()
            process.wait()
            raise
        return process

    monkeypatch.setattr(subprocess, "Popen", running)
    with pytest.raises(InstallationError, match="original operation"):
        _setup_wait(installation, _SETUP_BINDING, constructed_env(), seconds=.5, read_seconds=.2)
    child = int((installation.data_root / "read-pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)
    assert _SETUP_BINDING[1] in capsys.readouterr().err
    assert not installation.environment.exists()
