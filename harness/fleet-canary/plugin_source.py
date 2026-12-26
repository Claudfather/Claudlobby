"""Compare a Claude user-scope directory marketplace and one cached plugin.

Run on a quiescent canary. This checks files, not native execution or a
publication lock. Keep the approved marketplace digest outside this account.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import re
import stat
import sys

from staged_inputs import compare, staged_identity


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _physical(path):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError
    return path


def _read(path):
    if not _physical(path).is_file():
        raise ValueError
    return json.loads(path.read_bytes(), object_pairs_hook=_unique)


@contextmanager
def _checking(step):
    """Keep paths, file contents and plugin names out of the CLI failure."""
    try:
        yield
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError) as exc:
        raise ValueError(f"unverified {step}") from exc


def _component(value):
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.+-]*", value):
        raise ValueError
    return value


def _observe(profile, ref, registered, approved):
    with _checking("arguments"):
        name, market = map(_component, ref.split("@"))
        _physical(profile)
        if (".." in registered.parts or not registered.is_absolute()
                or not re.fullmatch("[a-f0-9]{64}", approved)):
            raise ValueError
    with _checking("registration"):
        registry = profile / "plugins"
        record = _read(registry / "known_marketplaces.json")[market]
        if (record["source"] != {"source": "directory", "path": str(registered)}
                or record["installLocation"] != str(registered)):
            raise ValueError
        active = registered.resolve(strict=True)
    # The provider can retain an alias while reading from a new folder.
    with _checking("marketplace digest"):
        compare(active, approved)
    with _checking("plugin descriptor"):
        manifest = _read(active / ".claude-plugin/marketplace.json")
        if manifest["name"] != market:
            raise ValueError
        entry, = [p for p in manifest["plugins"] if p["name"] == name]
        prefix, *parts = entry["source"].split("/")
        if prefix != "." or len(parts) != 1 or parts[0] in ("", ".", ".."):
            raise ValueError
        source = _physical(active.joinpath(*parts))
        descriptor = _read(source / ".claude-plugin/plugin.json")
        version = _component(descriptor["version"])
        if descriptor["name"] != name or entry.get("version", version) != version:
            raise ValueError
        # staged_identity excludes the enclosing directory. Its mode is
        # covered by the marketplace digest and must also match the cache.
        wanted = staged_identity(source) | {"mode": stat.S_IMODE(source.stat().st_mode)}
    return active, registry / "cache" / market / name / version, wanted


def inspect(profile, ref, registered, approved):
    """Read only the narrow local-folder layout calibrated by the canary."""
    active, cache, wanted = _observe(profile, ref, registered, approved)
    with _checking("installed registry"):
        index = profile / "plugins/installed_plugins.json"
        installed = _read(index)
        entry, = installed["plugins"][ref]
        if (installed["version"] != 2 or entry["scope"] != "user"
                or entry["version"] != cache.name or entry["installPath"] != str(cache)):
            raise ValueError
    with _checking("plugin cache"):
        if stat.S_IMODE(_physical(cache).stat().st_mode) != wanted["mode"]:
            raise ValueError
        compare(cache, wanted["sha256"])
    with _checking("source recheck"):
        if (_read(index) != installed
                or _observe(profile, ref, registered, approved) != (active, cache, wanted)):
            raise ValueError
    return {"scope": "claude-user-directory-plugin", "marketplace_sha256": approved,
            "plugin_sha256": wanted["sha256"], "plugin_entries": wanted["entries"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("plugin")
    parser.add_argument("registered", type=Path)
    parser.add_argument("approved_sha256")
    args = parser.parse_args()
    try:
        result = inspect(args.profile, args.plugin, args.registered, args.approved_sha256)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
