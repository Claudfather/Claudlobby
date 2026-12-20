"""Publish approved, local Claude directory marketplaces for an enrolled installation."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time

from .active_config import read_current_config, read_current_snapshot, snapshot_context, snapshot_from_plan
from .composer import account_settings_path, required_plugins, reviewed_plugin_masks
from .resources import get_resources
from .publication_review import read_decision, record_enrollment
from .stdio_json import unique_object
from .supervision_inventory import read_bounded_regular


class PluginHold(ValueError):
    """Only static messages are safe to return through service logs."""


def _require(ok, reason):
    if not ok:
        raise PluginHold(reason)


def _digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _physical(path):
    _require(path.is_absolute() and path.resolve(strict=True) == path, "redirected plugin path")
    return path


def _read(path):
    _, contents = read_bounded_regular(_physical(path), 1024 * 1024)
    return json.loads(contents, object_pairs_hook=unique_object)


def _inventory(directory, *, outer=0o755):
    """Match the independent canary's staged-inputs v1 format for the supported subset."""
    rows = []
    info = _physical(directory).stat()
    _require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == outer,
             "unexpected directory owner or mode")
    pending = [directory]
    while pending:
        parent = pending.pop()
        for path in parent.iterdir():
            info = path.lstat()
            mode = stat.S_IMODE(info.st_mode)
            name = path.relative_to(directory).as_posix()
            _require(info.st_uid == os.getuid(), "different plugin owner")
            if stat.S_ISDIR(info.st_mode) and mode == 0o755:
                pending.append(path)
                rows.append([name, "dir", mode])
            else:
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and mode in (0o444, 0o555),
                         "expected a read-only plugin file or a physical directory")
                rows.append([name, "file", mode, _digest(path)])
    rows.sort(key=lambda row: Path(row[0]))
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def _component(value):
    _require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*", value), "invalid plugin component")
    return value


@dataclass(frozen=True)
class Stage:
    ref: str
    directory: Path
    version: str
    plugin_sha256: str

    @property
    def market(self):
        return self.ref.split("@")[1]

    @classmethod
    def load(cls, root, ref, digest):
        name, market = map(_component, ref.split("@"))
        directory = root / "state/canary-promotion/plugin-stages" / digest
        _require(_inventory(directory, outer=0o555) == digest, "marketplace differs from canary")
        catalog = _read(directory / ".claude-plugin/marketplace.json")
        entry, = catalog["plugins"]
        _require(catalog["name"] == market and entry["name"] == name, "different marketplace or plugin")
        prefix, child = entry["source"].split("/")
        _require(prefix == ".", "local plugin required")
        folder = directory / _component(child)
        descriptor = _read(folder / ".claude-plugin/plugin.json")
        _require(not descriptor.get("dependencies") and not entry.get("dependencies"),
                 "implicit dependencies are not supported")
        version = _component(descriptor["version"])
        _require(descriptor["name"] == name and entry.get("version", version) == version,
                 "different plugin name or version")
        return cls(ref, directory, version, _inventory(folder))

    def inspect(self, profile):
        """Identify the next native step. Never adopt a remote or ambiguous installation."""
        registry = profile / "plugins"
        known = registry / "known_marketplaces.json"
        index = registry / "installed_plugins.json"
        base = registry / "cache" / self.market / self.ref.split("@")[0]
        target = base / self.version
        _require(target.resolve() == target, "redirected plugin cache")
        if os.path.lexists(target):
            try:
                matches = _inventory(target) == self.plugin_sha256
            except (OSError, PluginHold):
                matches = False
            _require(matches, "cache differs from stage, check for a partial install or reused version before retry")
        markets = _read(known) if os.path.lexists(known) else {}
        _require(isinstance(markets, dict), "invalid marketplace registry")
        registered = None
        if self.market in markets:
            record = markets[self.market]
            registered = Path(record["installLocation"])
            _require(record["source"] == {"source": "directory", "path": str(registered)}
                     and record.get("autoUpdate", False) is False
                     and registered.parent == self.directory.parent
                     and (registered == self.directory or _inventory(registered, outer=0o555) == registered.name),
                     "unreviewed marketplace registration")
        if os.path.lexists(index):
            data = _read(index)
            _require(data["version"] == 2, "unknown plugin registry")
            plugins = data["plugins"]
            _require(isinstance(plugins, dict)
                     and all(ref == self.ref or not ref.endswith("@" + self.market) for ref in plugins),
                     "shared marketplace")
        else:
            plugins = {}
        if self.ref not in plugins:
            return "install" if registered == self.directory else "register"
        entries = plugins[self.ref]
        _require(isinstance(entries, list) and len(entries) == 1,
                 "expected a single user installation, check for a duplicate local scope")
        item = entries[0]
        version = _component(item["version"])
        cache = base / version
        _require(registered and item["scope"] == "user" and item["installPath"] == str(cache)
                 and _physical(cache).is_dir(), "different plugin scope or cache")
        settings = profile / "settings.json"
        _require(settings.is_file() and _read(settings).get("enabledPlugins", {}).get(self.ref) is True,
                 "required plugin is not enabled in the user profile")
        if registered != self.directory:
            return "register"
        return "ready" if version == self.version else "update"


def masks_match(overrides, bot, fleet, paths) -> bool:
    """Check every project override against this account and its sibling bots."""
    return (isinstance(overrides, dict) and all(flag is False for flag in overrides.values())
            and set(overrides) == reviewed_plugin_masks(bot, fleet, paths))


def installed_for_bot(bot, fleet, paths) -> bool:
    """Read-only inventory, including channel plugins, before any startup decision.

    The registration names the local stage to compare. Only publish() can
    authorize that stage for this revision, configuration and executable.
    """
    refs = required_plugins(bot, fleet)
    if not refs:
        return True
    try:
        profile = account_settings_path(bot, fleet, paths).parent
        known = _read(profile / "plugins/known_marketplaces.json")
        for ref in refs:
            _, market = ref.split("@")
            digest = Path(known[market]["installLocation"]).name
            if not re.fullmatch("[a-f0-9]{64}", digest):
                return False
            if Stage.load(paths.root, ref, digest).inspect(profile) != "ready":
                return False
        return True
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError):
        return False


def _approved(root, accounts, expected):
    data = json.loads(read_decision(root, "plugins.json", 65536), object_pairs_hook=unique_object)
    plugins = data.pop("plugins")
    evidence = (data.pop("canary_inputs_sha256"), data.pop("canary_evidence_sha256"))
    _require(all(re.fullmatch("[a-f0-9]{64}", value) for value in evidence), "missing canary evidence")
    _require(data == expected
             and isinstance(plugins, dict) and set(plugins) == set(map(str, accounts)),
             "approval differs from selected accounts, fleet or runtime")
    for profile, required in accounts.items():
        refs = plugins[str(profile)]
        _require(isinstance(refs, dict) and set(refs) == required, "approval differs from plugin set")
        _require(all(re.fullmatch("[a-f0-9]{64}", digest) for digest in refs.values()),
                 "invalid marketplace digest")
        _require(len({ref.split("@")[-1].casefold() for ref in refs}) == len(refs),
                 "one plugin per marketplace required")
    return plugins, evidence


@contextmanager
def _reviewed_profiles(root, binary, accounts, selected, *, fleet, source_revision, config_fingerprint,
                       verify_only, refresh=None, writing=False):
    """Inspect the selection under shared locks, or hold exclusive locks through publication."""
    _require(record_enrollment(root), "plugin review is not enrolled")
    with ExitStack() as stack:
        # A sibling start can still be installing the same account. Share reads
        # and allow time for one registration and install, across all locks.
        deadline = time.monotonic() + 120
        lock = fcntl.LOCK_EX if writing else fcntl.LOCK_SH
        for profile in sorted(selected):
            fd = os.open(_physical(profile), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            while True:
                try:
                    fcntl.flock(fd, lock | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    _require(time.monotonic() < deadline, "profile busy, retry after publication")
                    time.sleep(0.1)

        provider = _identity(binary)
        expected = dict(purpose="approve-claude-plugins-v1", fleet=fleet, source_revision=source_revision,
                        config_fingerprint=config_fingerprint, provider_sha256=_digest(binary))
        approval = _approved(root, accounts, expected)
        plugins, _ = approval
        stages = [(profile, Stage.load(root, ref, plugins[str(profile)][ref]))
                  for profile, refs in selected.items() for ref in refs]

        def inspect():
            steps = {}
            for profile, stage in stages:
                step = stage.inspect(profile)
                if verify_only or (refresh is not None and stage.ref not in refresh):
                    _require(step == "ready", "reviewed plugin is not installed")
                steps[profile, stage] = step
            for directory in {stage.directory for _, stage in stages}:
                _require(_inventory(directory, outer=0o555) == directory.name,
                         "approved marketplace changed")
            _require(_approved(root, accounts, expected) == approval and _identity(binary) == provider,
                     "approval or provider changed")
            return steps

        yield inspect(), inspect, expected["provider_sha256"]


def publish(root, binary, accounts, selected, *, fleet, source_revision, config_fingerprint,
            verify_only=False, refresh=None):
    """Validate all consumers before changing any. A retry observes both native steps again."""
    with _reviewed_profiles(root, binary, accounts, selected, fleet=fleet, source_revision=source_revision,
                            config_fingerprint=config_fingerprint, verify_only=verify_only, refresh=refresh,
                            writing=not verify_only and refresh != ()) as (steps, inspect, provider_sha256):
        for profile, stage in steps:
            for _ in range(2):
                step = steps[profile, stage]
                if step == "ready":
                    break
                args = (["marketplace", "add", str(stage.directory), "--scope", "user"]
                        if step == "register" else [step, "--scope", "user", stage.ref])
                subprocess.run([binary, "plugin", *args], check=True, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
                               env=dict(os.environ, CLAUDE_CONFIG_DIR=str(profile), DISABLE_AUTOUPDATER="1"),
                               cwd=profile, umask=0o022)
                _require(_digest(binary) == provider_sha256, "provider changed")
                steps = inspect()
        _require(all(step == "ready" for step in steps.values()), "native plugin publication incomplete")


def _provider(ctx, bot, *, builder=None):
    """Use startup's restricted tier reader and provider selector, without starting a bot."""
    from .path_audit import _anchor_values, _resolve_anchor_tokens, is_safe_anchored_path

    paths = ctx.paths
    project = paths.bot_runtime(bot.bot_id)
    account = account_settings_path(bot, ctx.fleet, paths).parent
    env = dict(HOME=str(Path.home()), PATH="/usr/local/bin:/usr/bin:/bin",
               CLAUDLOBBY_ROOT=str(paths.root), CLAUDLOBBY_INSTALLATION=str(paths.package.installation.directory),
               BOT_DIR=str(project), FLEET_NAME=ctx.fleet.name, FLEET_ROOT=str(paths.fleet_config_dir),
               CLAUDE_CONFIG_DIR=str(account))
    for key in ("CLAUDE_BIN", "CLAUDE_CONFIG_DIR"):
        if key in bot.env:
            value = bot.env[key]
            if is_safe_anchored_path(value):
                value = _resolve_anchor_tokens(value, _anchor_values(bot, paths))
            env[key] = value
    # session_cli_path adds the private CLI directory. Do not create it during review.
    script = r'''
        . "$1" || exit 1
        PATH="$BOT_DIR/.cli/bin:$(fleet_launch_path)"
        source_env_tiered || exit 1
        printf '%s\0' "${CLAUDE_CONFIG_DIR:-$HOME/.claude}" "$BOT_DIR" "$(fleet_claude_bin)" "$PATH"
    '''
    result = subprocess.run(["/bin/bash", "-c", script, "resolve", str(paths.lib / "lib-common.sh")],
                            check=True, capture_output=True, text=True, timeout=30, env=env)
    profile, directory, command, search, _ = result.stdout.split("\0")
    _require(Path(profile) == account and Path(directory) == project, "different startup account or directory")
    _require(command, "Claude CLI not found")
    if builder is not None:
        # The staged selector may appear after a fallback was chosen.
        builder.input(paths.root / "state/bin/claude")
    for prefix in ([""] if "/" in command else search.split(os.pathsep)):
        path = project / prefix / command
        if builder is not None:
            builder.input(path)
        if path.is_file() and os.access(path, os.X_OK):
            return path.resolve(strict=True)
    raise PluginHold("Claude CLI not found")


def _requirements(ctx):
    accounts = {}
    for bot in ctx.fleet.bots.values():
        profile = account_settings_path(bot, ctx.fleet, ctx.paths).parent
        accounts.setdefault(profile, set()).update(required_plugins(bot, ctx.fleet))
    return accounts


def enrolled_update(store, record):
    return (not any(record.get(key) is not None for key in ("initialization_scope", "conversion_scope", "addition_scope"))
            and not record.get("initialize") and record_enrollment(store.root))


def bind_inputs(builder, ctx):
    """Even an older installed updater checks frozen inputs before its first stop."""
    required = [bot for bot in ctx.fleet.bots.values() if required_plugins(bot, ctx.fleet)]
    if not required:
        return
    decision = ctx.paths.root / "state/canary-promotion/plugins.json"
    builder.input(decision, follow_links=False)
    if decision.exists():
        data = json.loads(read_decision(ctx.paths.root, "plugins.json", 65536), object_pairs_hook=unique_object)
        _require(isinstance(data, dict) and isinstance(data.get("plugins"), dict), "invalid plugin approval")
        stages = set()
        for refs in data["plugins"].values():
            _require(isinstance(refs, dict), "invalid plugin list")
            for digest in refs.values():
                _require(isinstance(digest, str) and re.fullmatch("[a-f0-9]{64}", digest), "invalid marketplace digest")
                stages.add(digest)
        for digest in stages:
            builder.input(decision.parent / "plugin-stages" / digest, follow_links=False)
    for bot in required:
        _provider(ctx, bot, builder=builder)


def check_update(store, record, package=None, *, rendered=None):
    """Inspect required plugins for an existing, enrolled Git fleet without installing them."""
    if not enrolled_update(store, record):
        return
    if package is None:
        package = get_resources(installation=store.installation)
    if rendered is not None:
        # The incoming render runs even on the first upgrade from an older updater.
        # A normal update preserves both registry identities and service placement.
        current = read_current_config(store.root, installation=store.installation)
        snapshot = snapshot_from_plan(rendered, store.installation, record["target"],
                                      identities=current["identities"], supervision=current.get("supervision"))
        record["plugin_candidate_fingerprint"] = snapshot["fingerprint"]
        store.save(record)
    else:
        snapshot = record["candidate_config"]
    for name, item in snapshot["fleets"].items():
        ctx = snapshot_context(store.root, name, item, bot=None, package=package)
        accounts = _requirements(ctx)
        selected = {profile: sorted(refs) for profile, refs in accounts.items() if refs}
        if not selected:
            continue
        try:
            verify = ctx.fleet.plugins.startup_policy == "verify-existing"
            _require(verify or not ctx.fleet.plugins.marketplaces, "automatic marketplace provisioning")
            binaries = {_provider(ctx, bot) for bot in ctx.fleet.bots.values() if required_plugins(bot, ctx.fleet)}
            for binary in binaries:
                with _reviewed_profiles(store.root, binary, accounts, selected, fleet=name,
                                        source_revision=snapshot["revision"],
                                        config_fingerprint=snapshot["fingerprint"], verify_only=verify):
                    pass  # Preflight never invokes the installer.
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
            raise PluginHold("check the plugin approval, provider and retained stages for the candidate") from exc


def _run(command, policy, fleet, bot_dir, *refs):
    package = get_resources()
    root = Path(os.environ["CLAUDLOBBY_ROOT"])
    _require(package.installation is not None and root == package.installation.data_root
             and record_enrollment(root), "managed plugin review required")
    snapshot, contexts = read_current_snapshot(root, installation=package.installation,
                                               revision=package.source_revision)
    ctx = contexts[fleet]
    _require(not ctx.fleet.plugins.marketplaces or ctx.fleet.plugins.startup_policy == "verify-existing",
             "automatic marketplace provisioning conflicts with reviewed plugins")
    accounts = _requirements(ctx)
    selected = {}
    if policy == "reload":
        _require(tuple(ctx.fleet.plugins.required) == refs and not bot_dir, "different reload set")
    for bot in ctx.fleet.bots.values():
        account = account_settings_path(bot, ctx.fleet, ctx.paths).parent
        required = required_plugins(bot, ctx.fleet)
        project = ctx.paths.bot_runtime(bot.bot_id)
        if policy != "reload" and project != Path(bot_dir):
            continue
        overrides = _read(project / ".claude/settings.local.json")["enabledPlugins"]
        _require(masks_match(overrides, bot, ctx.fleet, ctx.paths),
                 "recompose reviewed plugin settings before startup or reload")
        if policy != "reload":
            _require(policy == ctx.fleet.plugins.startup_policy and tuple(required) == refs
                     and Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") == account,
                     "different bot, startup policy, plugins or account")
            selected[account] = refs
    if policy == "reload":
        # The idle reload also reads channel dependencies. Check them before
        # any effects, but refresh only the explicitly selected fleet list.
        selected = {account: sorted(declared) for account, declared in accounts.items() if declared}
        if not selected:
            return
    _require(selected, "no selected account")
    executable = shutil.which(command)
    _require(executable, "Claude CLI not found")
    binary = Path(executable).resolve(strict=True)
    if any(selected.values()):
        publish(root, binary, accounts, selected, fleet=fleet, source_revision=snapshot["revision"],
                config_fingerprint=snapshot["fingerprint"], verify_only=policy == "verify-existing",
                refresh=refs if policy == "reload" else None)
    if policy != "reload":
        print(binary)


def main():
    try:
        _run(*sys.argv[1:])
        return 0
    except PluginHold as exc:
        reason = str(exc)
    except OSError as exc:
        reason = f"{type(exc).__name__} (errno {exc.errno})"
    except subprocess.SubprocessError:
        reason = "native plugin command failed"
    except (ValueError, TypeError, AttributeError, KeyError, RuntimeError):
        reason = "check the decision, stage and native installation"
    print(f"Required plugins held. {reason}", file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
