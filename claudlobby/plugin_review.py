"""Publish approved, local Claude directory marketplaces for an enrolled installation."""

from __future__ import annotations

from contextlib import ExitStack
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

from .active_config import read_current_snapshot
from .composer import account_settings_path, required_plugins
from .resources import get_resources
from .publication_review import read_decision, record_enrollment
from .stdio_json import unique_object


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _physical(path):
    _require(path.is_absolute() and path.resolve(strict=True) == path, "redirected plugin path")
    return path


def _read(path):
    _require(_physical(path).is_file(), "invalid plugin record")
    return json.loads(path.read_bytes(), object_pairs_hook=unique_object)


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
        _require(re.fullmatch("[a-f0-9]{64}", digest), "invalid marketplace digest")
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
            _require(_inventory(target) == self.plugin_sha256, "changed cache or reused plugin version")
        markets = _read(known) if os.path.lexists(known) else {}
        _require(isinstance(markets, dict), "invalid marketplace registry")
        registered = None
        if self.market in markets:
            record = markets[self.market]
            registered = Path(record["installLocation"])
            _require(record["source"] == {"source": "directory", "path": str(registered)}
                     and record.get("autoUpdate", False) is False
                     and registered.parent == self.directory.parent
                     and _inventory(registered, outer=0o555) == registered.name,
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
        item, = plugins[self.ref]
        version = _component(item["version"])
        cache = base / version
        _require(registered and item["scope"] == "user" and item["installPath"] == str(cache)
                 and _physical(cache).is_dir(), "different plugin scope or cache")
        if registered != self.directory:
            return "register"
        return "ready" if version == self.version else "update"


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
        _require(len({ref.split("@")[-1].casefold() for ref in refs}) == len(refs),
                 "one plugin per marketplace required")
    return plugins, evidence


def publish(root, binary, accounts, selected, *, fleet, source_revision, config_fingerprint,
            verify_only=False, refresh=None):
    """Validate all consumers before changing any. A retry observes both native steps again."""
    _require(record_enrollment(root), "plugin review is not enrolled")
    expected = dict(purpose="approve-claude-plugins-v1", fleet=fleet, source_revision=source_revision,
                    config_fingerprint=config_fingerprint, provider_sha256=_digest(binary))
    with ExitStack() as stack:
        for profile in sorted(selected):
            fd = os.open(_physical(profile), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        approval = _approved(root, accounts, expected)
        plugins, _ = approval
        stages = [(profile, Stage.load(root, ref, plugins[str(profile)][ref]),
                   not verify_only and (refresh is None or ref in refresh))
                  for profile, refs in selected.items() for ref in refs]

        def recheck():
            _require(_approved(root, accounts, expected) == approval
                     and _digest(binary) == expected["provider_sha256"], "approval or provider changed")
            for profile, stage, mutable in stages:
                _require(_inventory(stage.directory, outer=0o555) == stage.directory.name,
                         "approved marketplace changed")
                step = stage.inspect(profile)
                if not mutable:
                    _require(step == "ready", "reviewed plugin is not installed")

        recheck()
        for profile, stage, mutable in stages:
            for _ in range(2):
                step = stage.inspect(profile)
                if step == "ready":
                    break
                _require(mutable, "reviewed plugin is not installed")
                args = (["marketplace", "add", str(stage.directory), "--scope", "user"]
                        if step == "register" else [step, "--scope", "user", stage.ref])
                subprocess.run([binary, "plugin", *args], check=True, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
                               env=dict(os.environ, CLAUDE_CONFIG_DIR=str(profile), DISABLE_AUTOUPDATER="1"),
                               cwd=profile, umask=0o022)
                recheck()
        _require(all(stage.inspect(profile) == "ready" for profile, stage, _ in stages),
                 "native plugin publication incomplete")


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
    accounts = {}
    selected = {}
    if policy == "reload":
        _require(tuple(ctx.fleet.plugins.required) == refs and not bot_dir, "different reload set")
    for bot in ctx.fleet.bots.values():
        account = account_settings_path(bot, ctx.fleet, ctx.paths).parent
        required = required_plugins(bot, ctx.fleet)
        accounts.setdefault(account, set()).update(required)
        if policy != "reload" and ctx.paths.bot_runtime(bot.bot_id) == Path(bot_dir):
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
    binary = Path(shutil.which(command)).resolve(strict=True)
    if any(selected.values()):
        publish(root, binary, accounts, selected, fleet=fleet, source_revision=snapshot["revision"],
                config_fingerprint=snapshot["fingerprint"], verify_only=policy == "verify-existing",
                refresh=refs if policy == "reload" else None)
    if policy != "reload":
        print(binary)


def main():
    try:
        _run(*sys.argv[1:])
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError, subprocess.SubprocessError):
        print("Required plugins held. Check the current decision, stage and native installation.", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
