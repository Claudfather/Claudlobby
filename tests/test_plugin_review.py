"""The native provider owns registration and user installs. Observe both, including on retry."""

import fcntl
import hashlib
import os
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from claudlobby import plugin_review as review
from claudlobby.publication_review import REVIEW_MARKER, review_required

REF = "sample@fixtures"
CONTEXT = dict(fleet="team", source_revision="1" * 40, config_fingerprint="2" * 64)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.chmod(0o600)
    path.write_text(json.dumps(data))
    path.chmod(0o600)


def stage(parent, version, payload):
    from staged_inputs import staged_identity

    market = parent / "incoming"
    plugin = market / "equipment"
    write(market / ".claude-plugin/marketplace.json", {
        "name": "fixtures", "plugins": [{"name": "sample", "source": "./equipment", "version": version}]})
    write(plugin / ".claude-plugin/plugin.json", {"name": "sample", "version": version})
    write(plugin / "skills/example/SKILL.md", "Read companion.txt")
    write(plugin / "skills/example/companion.txt", payload)
    for path in market.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o444)
    directory = market.rename(parent / staged_identity(market)["sha256"])
    directory.chmod(0o555)
    return directory


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "harness/fleet-canary"))
    root = tmp_path.resolve()
    private = root / "state/canary-promotion"
    private.mkdir(mode=0o700, parents=True)
    profile = root / "account"
    profile.mkdir()
    binary = root / "provider"
    binary.write_bytes(b"fixture")
    binary.chmod(0o755)
    first = stage(private / "plugin-stages", "1.0.0", "original")
    decision = private / "plugins.json"
    accounts = {profile: {REF}}
    data = dict(CONTEXT, purpose="approve-claude-plugins-v1", plugins={str(profile): {REF: first.name}},
                canary_inputs_sha256="3" * 64, canary_evidence_sha256="4" * 64,
                provider_sha256=hashlib.sha256(binary.read_bytes()).hexdigest())
    write(decision, data)
    registry = profile / "plugins"
    known, index = registry / "known_marketplaces.json", registry / "installed_plugins.json"
    calls = []

    def native(cmd, **kwargs):
        assert kwargs["env"]["CLAUDE_CONFIG_DIR"] == str(profile) and kwargs["cwd"] == profile
        assert cmd[:2] == [binary, "plugin"]
        calls.append(cmd[2])
        if cmd[2] == "marketplace":
            assert cmd[3:] == ["add", cmd[4], "--scope", "user"]
            write(known, {"fixtures": {"source": {"source": "directory", "path": cmd[4]},
                                       "installLocation": cmd[4]}})
        else:
            assert cmd[3:] == ["--scope", "user", REF]
            folder = Path(json.loads(known.read_text())["fixtures"]["installLocation"]) / "equipment"
            version = json.loads((folder / ".claude-plugin/plugin.json").read_text())["version"]
            cache = registry / "cache/fixtures/sample" / version
            shutil.copytree(folder, cache)
            if cmd[2] == "install":
                write(profile / "settings.json", {"enabledPlugins": {REF: True}})
            write(index, {"version": 2, "plugins": {REF: [
                {"version": version, "scope": "user", "installPath": str(cache)}]}})

    monkeypatch.setattr(review, "subprocess", SimpleNamespace(run=native, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError))

    def publish(verify=False):
        review.publish(root, binary, accounts, accounts, verify_only=verify, **CONTEXT)

    yield SimpleNamespace(root=root, profile=profile, first=first, private=private, accounts=accounts,
                          native=native, publish=publish, data=data, index=index, known=known, registry=registry,
                          binary=binary, decision=decision, calls=calls)
    for d in root.glob("*/**/plugin-stages/*"):
        d.chmod(0o700)


@pytest.mark.parametrize("marker", ["canary-promotion", REVIEW_MARKER])
def test_enrolled_projects_inherit_only_selected_user_plugins(host, marker):
    from claudlobby.composer import compose_settings_local
    from claudlobby.config import BotConfig, FleetConfig, PluginsConfig
    from claudlobby.paths import Paths
    from tests.package_fixtures import git_package

    root = host.root / "data"
    (root / "runtime/bots").mkdir(parents=True)
    paths = Paths(root=root, fleet_dir=root, package=git_package(root))
    worker = BotConfig(bot_id="worker", name="worker", expertise=["eng"], channels=[])
    manager = BotConfig(bot_id="manager", name="manager", expertise=["eng"], channels=["plugin:channel@source"])
    fleet = FleetConfig(manager="manager", name="team", service_prefix="demo",
                        bots={"worker": worker, "manager": manager}, accounts={"default": str(host.profile)},
                        plugins=PluginsConfig(required=[REF], include_defaults=False))
    write(host.profile / "settings.json", {"enabledPlugins": {REF: True, "extra@market": True}})
    assert compose_settings_local(worker, fleet, paths)["enabledPlugins"] == {REF: True, "extra@market": False}
    (paths.root / "state" / marker).mkdir(parents=True)
    assert compose_settings_local(worker, fleet, paths)["enabledPlugins"] == {
        "channel@source": False, "extra@market": False}
    assert compose_settings_local(manager, fleet, paths)["enabledPlugins"] == {"extra@market": False}


def test_registration_user_cache_verify_and_versioned_upgrade(host):
    with pytest.raises(ValueError):
        host.publish(verify=True)
    assert not host.calls
    host.publish()
    host.publish(verify=True)
    host.publish()
    assert host.calls == ["marketplace", "install"]
    second = stage(host.first.parent, "1.0.1", "new")
    host.data["plugins"][str(host.profile)][REF] = second.name
    write(host.decision, host.data)
    host.publish()
    assert host.calls == ["marketplace", "install", "marketplace", "update"]
    host.publish(verify=True)
    assert json.loads(host.known.read_text())["fixtures"]["installLocation"] == str(second)


@pytest.mark.parametrize("key", ["purpose", "fleet", "source_revision", "config_fingerprint", "provider_sha256",
                                 "canary_inputs_sha256", "canary_evidence_sha256", "plugins", "extra"])
def test_authority_before_registration(host, key):
    host.data[key] = "different"
    write(host.decision, host.data)
    with pytest.raises(ValueError):
        host.publish()
    assert not host.calls


@pytest.mark.parametrize("fault", ["source", "cache", "version", "duplicate", "scope", "mode", "remote",
                                    "auto", "missing", "provider", "redirect"])
def test_mismatch_holds_before_new_calls(host, fault):
    host.publish()
    host.calls.clear()
    if fault in ("source", "cache"):
        parent = host.first / "equipment" if fault == "source" else host.registry / "cache/fixtures/sample/1.0.0"
        file = parent / "skills/example/companion.txt"
        write(file, "different")
        file.chmod(0o444)
    elif fault == "version":
        reused = stage(host.first.parent, "1.0.0", "different")
        host.data["plugins"][str(host.profile)][REF] = reused.name
        write(host.decision, host.data)
    elif fault in ("duplicate", "scope"):
        index = json.loads(host.index.read_text())
        rows = index["plugins"][REF]
        if fault == "scope":
            rows[0]["scope"] = "local"
        else:
            rows.append(rows[0])
        write(host.index, index)
    elif fault == "mode":
        host.decision.chmod(0o644)
    elif fault in ("remote", "auto"):
        known = json.loads(host.known.read_text())
        if fault == "remote":
            known["fixtures"]["source"] = {"source": "github"}
        else:
            known["fixtures"]["autoUpdate"] = True
        write(host.known, known)
    elif fault == "missing":
        host.private.rename(host.root / "retired")
        assert review.record_enrollment(host.root)
    elif fault == "provider":
        host.binary.write_bytes(b"other")
    elif fault == "redirect":
        host.registry.symlink_to(host.registry.rename(host.root / "moved"))
    with pytest.raises((OSError, ValueError)):
        host.publish()
    assert not host.calls


@pytest.mark.parametrize("enabled", [{}, {REF: False}, {REF: 1}])
def test_installed_plugin_must_be_enabled_by_its_user(host, enabled):
    host.publish()
    write(host.profile / "settings.json", {"enabledPlugins": enabled})
    with pytest.raises(review.PluginHold, match="not enabled"):
        host.publish(verify=True)
    assert host.calls == ["marketplace", "install"]


def test_same_cache_local_registration_cannot_authorize_a_user_upgrade(host):
    host.publish()
    index = json.loads(host.index.read_text())
    entries = index["plugins"][REF]
    entries.append(dict(entries[0], scope="local", projectPath=str(host.root / "worker")))
    write(host.index, index)
    second = stage(host.first.parent, "1.0.1", "new")
    host.data["plugins"][str(host.profile)][REF] = second.name
    write(host.decision, host.data)
    with pytest.raises(review.PluginHold, match="single user"):
        host.publish()
    assert host.calls == ["marketplace", "install"]


@pytest.mark.parametrize("change", ["approval", "resource", "provider"])
def test_recheck_between_registration_and_install(host, monkeypatch, change):
    def interrupt(*args, **kwargs):
        host.native(*args, **kwargs)
        if change == "approval":
            write(host.decision, host.data | {"canary_evidence_sha256": "a" * 64})
        elif change == "resource":
            write(host.first / "equipment/skills/example/companion.txt", "different")
        else:
            host.binary.write_bytes(b"different")

    monkeypatch.setattr(review.subprocess, "run", interrupt)
    with pytest.raises(ValueError):
        host.publish()
    assert host.calls == ["marketplace"]
    if change == "approval":
        monkeypatch.setattr(review.subprocess, "run", host.native)
        host.publish()
        assert host.calls == ["marketplace", "install"]


@pytest.mark.parametrize("override", ["provider", "account"])
def test_update_checks_the_new_snapshot_before_stop_and_cutover(host, monkeypatch, override):
    from claudlobby import config_staging, update_entry, update_operation
    from tests.test_update_operation import Store, record

    from claudlobby.active_config import snapshot_from_plan
    from claudlobby.config_plan import ConfigPlanBuilder
    from tests.package_fixtures import git_package

    package = git_package(host.root)
    manifest, projects = host.root / "fleet.yaml", host.root / "projects.yaml"
    manifest.write_text(json.dumps({"fleet": {
        "name": "team", "manager": "worker", "service_prefix": "example",
        "accounts": {"default": str(host.profile)}, "plugins": {"include_defaults": False, "additional": [REF]},
        "bots": {"worker": {"expertise": ["testing"], "channels": [], "env": {"CLAUDE_BIN": str(host.binary)}}},
    }}))
    builder = ConfigPlanBuilder(host.root, fleets=("team",),
                                effects={"fleet_manifests": {"team": str(manifest)}, "units": []})
    builder.effects["fleet_sources"] = {"team": {
        "fleet": {"path": str(manifest), "sha256": builder.input_content(manifest)},
        "projects": {"path": str(projects), "sha256": builder.input_content(projects)}}}
    rendered = builder.freeze(CONTEXT["source_revision"])
    snapshot = snapshot_from_plan(rendered, package.installation, rendered.revision)
    monkeypatch.setattr(review, "subprocess", subprocess)
    monkeypatch.setenv("CLAUDE_BIN", "/unrelated/operator/command")
    monkeypatch.setattr(review, "get_resources", lambda **kwargs: package)
    prepared = record()
    prepared.update(target=snapshot["revision"], candidate_config=snapshot, request_id="same-request")
    store = Store(prepared)
    store.root = host.root
    store.installation = package.installation
    adapter = SimpleNamespace(package=package)
    # During an upgrade the incoming application renders, the older one stops services.
    monkeypatch.setattr(update_entry, "_render_paths", lambda *args: [])
    monkeypatch.setattr(config_staging, "render_git_configuration", lambda *args, **kwargs: rendered)
    monkeypatch.setattr(review, "read_current_config", lambda *args, **kwargs: {"identities": None}, raising=False)
    effects = []
    monkeypatch.setattr(update_operation, "quiesce_consumer", lambda *args: effects.append("stop"))
    monkeypatch.setattr(update_operation, "observe_quiet", lambda *args: effects.append("observe"))
    monkeypatch.setattr(update_operation, "read_current_config", lambda *args, **kwargs: {"fingerprint": "previous"})
    monkeypatch.setattr(update_operation, "read_rendered", lambda *args: SimpleNamespace(check_inputs=lambda: None))

    def render():
        update_entry._render_candidate(store, store.load(), package)

    write(host.decision, host.data | {"config_fingerprint": "5" * 64})
    with pytest.raises(review.PluginHold):
        render()
    assert "candidate_render" not in store.load()
    write(host.decision, host.data | {"config_fingerprint": snapshot["fingerprint"]})
    render()
    assert store.load()["candidate_render"] == rendered.fingerprint
    assert not host.calls and not host.registry.exists()

    # The launcher reads the bot tier after bot.conf, including shell whitespace.
    tier = host.root / "runtime/bots/worker/.env"
    tier.parent.mkdir(parents=True, exist_ok=True)
    other = host.root / "other"
    other.mkdir()
    provider = other / "provider"
    provider.write_text("different")
    provider.chmod(0o755)
    line = f"export\tCLAUDE_BIN={provider}" if override == "provider" else f"CLAUDE_CONFIG_DIR={other}"
    tier.write_text(line + "\n")
    with pytest.raises(review.PluginHold):
        render()
    with pytest.raises(review.PluginHold):
        update_operation.quiesce_operation(store, adapter)
    assert not effects and not host.calls
    tier.unlink()

    # The same update can be prepared again. Its previous decision is now stale.
    changed = store.load()
    changed["candidate_config"]["fingerprint"] = "6" * 64
    store.save(changed)
    with pytest.raises(review.PluginHold):
        update_operation.quiesce_operation(store, adapter)
    with pytest.raises(review.PluginHold):
        update_operation.assert_operation_quiet(store, adapter)
    changed.update(phase="environment", maintenance=True, git_complete=True,
                   dependencies={"environment_complete": True})
    store.save(changed)
    monkeypatch.setattr(update_operation, "_head", lambda _: changed["target"])
    monkeypatch.setattr(update_operation, "_schema", lambda *_: changed["sql_schema"])
    with pytest.raises(review.PluginHold):
        update_operation.publish_operation(store)
    assert not effects and not host.calls
    write(host.decision, host.data | {"config_fingerprint": "6" * 64})
    review.check_update(store, store.load(), None)
    assert not host.calls and not host.registry.exists()
    host.binary.write_bytes(b"changed")
    with pytest.raises(review.PluginHold):
        review.check_update(store, store.load(), None)
    changed["candidate_config"]["fleets"] = {}
    host.decision.unlink()
    review.check_update(store, changed, package)
    assert not host.calls


def test_first_upgrade_binds_withdrawal_to_the_installed_input_check(host, monkeypatch):
    from claudlobby import update_entry
    from claudlobby.config_plan import ConfigInputChanged, read_rendered
    from tests.package_fixtures import git_package
    from tests.test_config_staging import _fleet
    from tests.test_update_operation import Store
    import yaml

    host.publish()
    package = git_package(host.root)
    paths = _fleet(host.root, host.root, "team", package)
    data = yaml.safe_load(paths.fleet_yaml.read_text())
    data["fleet"].update(accounts={"default": str(host.profile)},
                         plugins={"include_defaults": False, "additional": [REF]})
    paths.fleet_yaml.write_text(yaml.safe_dump(data))
    link = host.root / "selector"
    link.symlink_to(host.binary)
    paths.env_file.write_text(f"CLAUDE_BIN={link}\n")
    monkeypatch.setattr(review, "subprocess", subprocess)
    revision = package.source_revision
    store = Store(dict(target=revision, phase="prepare", finalized=False, request_id="same-request",
                       maintenance=False, git_complete=False))
    store.root, store.installation = host.root, package.installation
    store.work = host.root / "state/update-work"
    monkeypatch.setattr(update_entry, "_render_paths", lambda *args: [paths])
    monkeypatch.setattr(review, "read_current_config", lambda *args, **kwargs: {"identities": None})
    with pytest.raises(review.PluginHold):
        update_entry._render_candidate(store, store.load(), package)
    fingerprint = store.load()["plugin_candidate_fingerprint"]
    assert not store.load().get("candidate_render")
    update_entry._retire_unconsented_render(store)
    write(host.decision, host.data | {"config_fingerprint": fingerprint, "source_revision": revision})
    update_entry._render_candidate(store, store.load(), package)
    # The previous checkout has no plugin gate. Its only pre-stop check is check_inputs().
    frozen = read_rendered(host.root, store.load()["candidate_render"])
    assert store.load()["plugin_candidate_fingerprint"] == fingerprint
    frozen.check_inputs()
    for path in (host.decision, link, host.binary, host.first / "equipment/skills/example/companion.txt"):
        aside = path.rename(host.root / "withdrawn")
        try:
            with pytest.raises(ConfigInputChanged):
                frozen.check_inputs()
        finally:
            aside.rename(path)
        frozen.check_inputs()
    assert host.calls == ["marketplace", "install"]


def test_preflight_other_account_before_first_effect(host):
    second = host.root / "other"
    second.mkdir()
    host.accounts[second] = {REF}
    host.data["plugins"][str(second)] = {REF: "a" * 64}
    write(host.decision, host.data)
    with pytest.raises(FileNotFoundError):
        host.publish()
    assert not host.calls


@pytest.mark.parametrize("policy", ["manage", "verify-existing", "reload"])
def test_selection_uses_the_snapshot_not_the_callers_account(host, monkeypatch, policy):
    other = host.root / "other"
    worker = SimpleNamespace(account="worker", bot_id="worker", channels=["plugin:channel@source"])
    manager = SimpleNamespace(account="default", bot_id="manager", channels=[])
    plugins = SimpleNamespace(required=[REF], startup_policy=policy if policy != "reload" else "manage",
                              marketplaces={})
    fleet = SimpleNamespace(bots={"manager": manager, "worker": worker}, plugins=plugins,
                            accounts={"worker": str(host.profile), "default": str(other)})
    ctx = SimpleNamespace(fleet=fleet, paths=SimpleNamespace(bot_runtime=lambda name: host.root / name))
    pkg = SimpleNamespace(installation=SimpleNamespace(data_root=host.root), source_revision=CONTEXT["source_revision"])
    monkeypatch.setattr(review, "get_resources", lambda: pkg)
    snapshot = dict(revision=CONTEXT["source_revision"], fingerprint=CONTEXT["config_fingerprint"])
    monkeypatch.setattr(review, "read_current_snapshot", lambda *a, **kw: (snapshot, {"team": ctx}))
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(host.root))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(host.profile))
    seen = []
    monkeypatch.setattr(review, "publish", lambda *args, **kwargs: seen.append((args, kwargs)))
    if policy == "reload":
        args = ("", REF)
        selected = {host.profile: sorted([REF, "channel@source"]), other: [REF]}
    else:
        args = (str(host.root / "worker"), REF, "channel@source")
        selected = {host.profile: (REF, "channel@source")}
    for bot in (worker, manager):
        write(ctx.paths.bot_runtime(bot.bot_id) / ".claude/settings.local.json", {"enabledPlugins": {}})
    local = ctx.paths.bot_runtime("worker") / ".claude/settings.local.json"
    write(local, {"enabledPlugins": {REF: True}})
    with pytest.raises(review.PluginHold, match="recompose"):
        review._run(str(host.binary), policy, "team", *args)
    assert not seen
    write(local, {"enabledPlugins": {}})
    review._run(str(host.binary), policy, "team", *args)
    accounts = {host.profile: {REF, "channel@source"}, other: {REF}}
    assert seen == [((host.root, host.binary, accounts, selected),
                     CONTEXT | {"verify_only": policy == "verify-existing",
                                "refresh": (REF,) if policy == "reload" else None})]
    with pytest.raises(ValueError):
        review._run(str(host.binary), policy, "team", *args, "another@source")
    with pytest.raises(ValueError):
        review._run(str(host.binary), policy, "team", args[0])
    if policy != "reload":
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
        with pytest.raises(ValueError):
            review._run(str(host.binary), policy, "team", *args)
    assert len(seen) == 1


@pytest.mark.parametrize("reviewed", [False, True])
@pytest.mark.parametrize("operation", ["manage", "verify-existing", "reload"])
@pytest.mark.parametrize("has_plugin", [False, True])
def test_native_entry_points_never_fall_back_or_signal_success_on_refusal(tmp_path, operation, reviewed, has_plugin):
    from tests.test_reload_fleet_native import _script_host

    root, bots, calls, env, reload_command = _script_host(tmp_path)
    (root / "state").mkdir()
    (root / "state/claude-review-required").touch()
    # Observe the managed interpreter boundary in both shells. The Python
    # publisher and its native calls are exercised independently above.
    installation = Path(env["CLAUDLOBBY_INSTALLATION"])
    python = installation / "env/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(env["CLAUDLOBBY_NATIVE_PYTHON"])
    package = installation / "src/claudlobby"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package / "plugin_review.py").write_text(
        "import os, sys\nfrom pathlib import Path\n"
        "(Path.home() / 'review').write_text('\\n'.join(sys.argv[1:]) + '\\n')\n"
        "if os.environ['PASS'] != 'yes': sys.exit(3)\n"
        "if sys.argv[2] != 'reload': print(sys.argv[1])\n")
    home = Path(env["HOME"])
    home.mkdir()
    env.update(PASS="yes" if reviewed else "no")
    offset = reload_command.index("--plugin")
    required = [reload_command[offset + 1]] if has_plugin else []
    if not required:
        reload_command = reload_command[:offset] + reload_command[offset + 2:]
    bot = bots / "lead"
    if operation == "reload":
        command = reload_command
        signal = bot / "data/.reload-pending"
    else:
        native = Path(env["CLAUDLOBBY_NATIVE_DIR"])
        source = (Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts/start-bot.sh").read_text()
        step = source[source.index('cd "$BOT_DIR"'):source.index("# --- end headless consent")]
        step += source[source.index('if [ "$_sb_plugin_startup_policy" = reviewed ]'):source.index("# Spawn marker")]
        signal = bot / "started"
        env_file = bot / ".tmux-env"
        env_file.write_text('export CLAUDE_CODE_SYNC_PLUGIN_INSTALL=1 CLAUDE_CONFIG_DIR=wrong\n')
        env.update(BOT_DIR=str(bot), BOT_ENV_FILE=str(env_file), FLEET_NAME="demo",
                   FLEET_PLUGINS_REQUIRED=" ".join(required), FLEET_PLUGINS_MARKETPLACES="sample=github:example/sample",
                   _sb_plugin_startup_policy=operation, _NATIVE_ADMISSION_PYTHON=env["CLAUDLOBBY_NATIVE_PYTHON"],
                   SESSION_NAME="lead", TMUX_SOCKET="socket", TMUX_SESSION="lead", LOG=str(bot / "log"))
        command = ["/bin/bash", "-euc", f'. "{native}/lib-common.sh"\n' + '''
bot_session_spawn() {
    . "$BOT_ENV_FILE"
    [ -z "${CLAUDE_CONFIG_DIR+x}${CLAUDE_CODE_SYNC_PLUGIN_INSTALL+x}" ] || exit 5
    touch "$BOT_DIR/started"
}
''' + step]
    result = subprocess.run(command, env=env, cwd=bot, capture_output=True, text=True, timeout=20)
    assert (result.returncode == 0) == reviewed, result.stderr
    assert signal.exists() == reviewed
    if not reviewed:
        assert not (home / ".claude/settings.json").exists()
    assert (home / "review").read_text().splitlines() == [
        env["CLAUDE_BIN"], operation, "demo", "" if operation == "reload" else str(bot), *required]
    assert not calls.exists() or "plugin " not in calls.read_text()
    if reviewed and operation != "reload":
        (bot / "logs").mkdir(exist_ok=True)
        changed = subprocess.run(["/bin/bash", "-c", '. "$1"', "_", str(env_file)], cwd=bot, text=True,
                                 capture_output=True, env=dict(env, HOME=str(tmp_path / "other")), timeout=10)
        assert changed.returncode == 3
        assert "default account HOME changed" in (bot / "logs/startup.log").read_text()


def test_channel_only_reload_checks_without_installing(host):
    def check():
        review.publish(host.root, host.binary, host.accounts, host.accounts, refresh=(), **CONTEXT)

    with pytest.raises(ValueError):
        check()
    assert not host.calls
    host.publish()
    check()
    assert host.calls == ["marketplace", "install"]
    host.index.unlink()
    with pytest.raises(ValueError):
        check()
    assert host.calls == ["marketplace", "install"]


def test_shared_profile_waits_for_publication_then_verifies(host, monkeypatch):
    host.publish()
    stream = os.open(host.profile, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(stream, fcntl.LOCK_EX)
        waits = []

        def release(delay):
            assert not waits
            waits.append(delay)
            fcntl.flock(stream, fcntl.LOCK_SH)

        monkeypatch.setattr(review, "time", SimpleNamespace(monotonic=lambda: 0, sleep=release))
        host.publish(verify=True)
        assert len(waits) == 1
    finally:
        os.close(stream)
    assert host.calls == ["marketplace", "install"]


def test_profile_lock_wait_is_bounded(host, monkeypatch):
    def busy(*args):
        raise BlockingIOError()

    clock = iter((0, 121))
    monkeypatch.setattr(review, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(review.fcntl, "flock", busy)
    with pytest.raises(review.PluginHold, match="profile busy"):
        host.publish()
    assert not host.calls


def test_unselected_digest_checked_before_start(host):
    other = host.root / "other"
    host.accounts[other] = {REF}
    host.data["plugins"][str(other)] = {REF: "bad"}
    write(host.decision, host.data)
    with pytest.raises(review.PluginHold, match="marketplace digest"):
        review.publish(host.root, host.binary, host.accounts, {host.profile: [REF]}, **CONTEXT)
    assert not host.calls


def test_native_registry_size_is_bounded(host):
    host.publish()
    host.index.write_bytes(host.index.read_bytes() + b" " * (1024 * 1024))
    with pytest.raises(ValueError):
        host.publish()
    assert host.calls == ["marketplace", "install"]


@pytest.mark.parametrize("error, public", [
    (review.PluginHold("profile busy"), "profile busy"),
    (FileNotFoundError(2, "private"), "errno 2"),
    (ValueError("private"), "check the decision"),
])
def test_only_static_hold_reasons_are_logged(error, public, monkeypatch, capsys):
    def refuse(*args):
        raise error

    monkeypatch.setattr(review, "_run", refuse)
    assert review.main() == 3
    captured = capsys.readouterr()
    assert not captured.out and "private" not in captured.err and public in captured.err


@pytest.mark.parametrize("withdraw", ["provider", "decision", "stage"])
def test_recheck_after_preflight_before_first_write(host, monkeypatch, withdraw):
    inspect = review.Stage.inspect

    def change(stage, profile):
        step = inspect(stage, profile)
        if withdraw == "provider":
            host.binary.write_bytes(b"updated")
        elif withdraw == "stage":
            file = host.first / "equipment/skills/example/companion.txt"
            file.chmod(0o644)
            file.write_text("changed")
            file.chmod(0o444)
        else:
            host.data["canary_evidence_sha256"] = "9" * 64
            write(host.decision, host.data)
        return step

    monkeypatch.setattr(review.Stage, "inspect", change)
    with pytest.raises(review.PluginHold, match="approved marketplace changed|approval or provider changed"):
        host.publish()
    assert not host.calls


def test_partial_upgrade_holds_until_operator_sets_unindexed_cache_aside(host):
    host.publish()
    second = stage(host.first.parent, "1.0.1", "new")
    host.data["plugins"][str(host.profile)][REF] = second.name
    write(host.decision, host.data)
    partial = host.registry / "cache/fixtures/sample/1.0.1"
    partial.mkdir()
    partial.chmod(0o755)
    before = host.index.read_bytes()
    with pytest.raises(review.PluginHold, match="partial install"):
        host.publish()
    assert host.index.read_bytes() == before
    assert host.calls == ["marketplace", "install"]
    partial.rename(host.root / "retained-partial")
    host.publish()
    assert host.calls == ["marketplace", "install", "marketplace", "update"]


@pytest.mark.parametrize("marker", ["canary-promotion", REVIEW_MARKER])
def test_shell_matches_python_enrollment_even_if_dangling(tmp_path, marker):
    from tests.conftest import constructed_env

    library = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts/lib-common.sh"
    state = tmp_path / "state"
    state.mkdir()
    for expected in (False, True):
        if expected:
            (state / marker).symlink_to(tmp_path / "missing")
        result = subprocess.run(["/bin/bash", "-c", '. "$1"; plugin_review_required', "_", str(library)],
                                env=constructed_env(CLAUDLOBBY_ROOT=tmp_path), timeout=10)
        assert result.returncode == (0 if expected else 1)
        assert review_required(tmp_path) == expected


def test_reviewed_account_validation_and_runtime_audit_agree(host):
    """An enrolled bot inherits its verified user install, even with no masks."""
    from claudlobby.config import BotConfig, FleetConfig, IsolationConfig, PluginsConfig
    from claudlobby.freshbox import audit_bot
    from claudlobby.paths import Paths
    from claudlobby.validator import ValidationReport, _validate_fleet
    from tests.package_fixtures import git_package

    host.publish()
    paths = Paths(root=host.root, fleet_dir=host.root, package=git_package(host.root))
    bot = BotConfig(bot_id="worker", name="worker", expertise=["eng"], channels=[],
                    isolation=IsolationConfig(shared_config=True))
    fleet = FleetConfig(manager="worker", name="team", service_prefix="demo", bots={"worker": bot},
                        accounts={"default": str(host.profile)},
                        plugins=PluginsConfig(required=[REF], include_defaults=False, startup_policy="verify-existing"))
    host.decision.unlink()  # Static checks also run before the operator authorizes startup.
    host.calls.clear()

    def check(ready):
        report = ValidationReport()
        _validate_fleet(fleet, report, paths)
        assert report.warning_categories == ({} if ready else {"plugin-uninstalled": 1})
        found = [f.kind for f in audit_bot(bot, fleet, paths) if f.kind == "missing_tier_a"]
        assert found == ([] if ready else ["missing_tier_a"])
        assert not host.calls and not host.decision.exists()

    check(True)
    write(host.profile / "settings.json", {"enabledPlugins": []})
    check(False)
    (host.profile / "settings.json").write_bytes(b"\xff")
    check(False)
    assert "isolation_not_composed" in {f.kind for f in audit_bot(bot, fleet, paths)}
    write(host.profile / "settings.json", {"enabledPlugins": {REF: False, "extra@market": True}})
    check(False)
    write(host.profile / "settings.json", {"enabledPlugins": {REF: True, "extra@market": True}})
    check(True)
    fleet.accounts["default"] = str(host.root / "other")
    check(False)
    fleet.accounts["default"] = str(host.profile)
    bot.channels.append("plugin:channel@source")
    check(False)
    bot.channels.clear()
    fleet.bots["peer"] = BotConfig(bot_id="peer", name="peer", expertise=["eng"], channels=["plugin:channel@source"])
    assert not review.masks_match({"extra@market": False}, bot, fleet, paths)
    assert review.masks_match({"extra@market": False, "channel@source": False}, bot, fleet, paths)
    del fleet.bots["peer"]
    index = json.loads(host.index.read_text())
    index["plugins"][REF].append(dict(index["plugins"][REF][0], scope="local"))
    write(host.index, index)
    check(False)
    index["plugins"][REF].pop()
    write(host.index, index)
    write(host.known, {"fixtures": {"installLocation": str(host.root / "unreviewed")}})
    check(False)


@pytest.mark.parametrize("pane_shell", sorted({"/bin/bash", shutil.which("dash") or "/bin/sh"}))
def test_reviewed_versioned_launcher_keeps_claude_ancestry(tmp_path, pane_shell):
    """The exact pinned path may be versioned. Its hook must still find the pane PID."""
    import shlex

    native = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts"
    source = (native / "start-bot.sh").read_text()
    step = source[source.index('if [ "$_sb_plugin_startup_policy" = reviewed ]'):source.index("# Update third-party")]
    binary = tmp_path / "versioned provider"
    binary.symlink_to("/bin/bash")
    # The real query must identify the process running this fixture, without a PATH lookup.
    probe = 'printf "%s\\n" "$$"; "$LOOKUP" --from "$$"; printf "%s\\n" "$@"'
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "SESSION_NAME": "test",
           "_sb_plugin_startup_policy": "reviewed", "_sb_binary": str(binary),
           "PANE_SHELL": pane_shell, "LOOKUP": str(native / "claude-session-pid.sh"), "BOT_ENV_FILE": str(tmp_path / "bot.env"),
           "CLAUDE_FLAGS": "-c " + shlex.quote(probe) + " test"}
    result = subprocess.run(["/bin/bash", "-ec", step + '\necho "$$"; exec "$PANE_SHELL" -c "$CLAUDE_CMD"'],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    pane, pid, observed, *args = result.stdout.splitlines()
    assert pane == pid == observed and args == ["--name", "test"], result.stderr
