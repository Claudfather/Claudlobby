"""Compare the installed Claude control with the independently authored fixture.

Run with the canary fleet's runtime/bots directory. This measures installed
equipment. Native discovery, invocation and effects are separate observations.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import sys


FIXTURE = Path(__file__).resolve().parent / "fixture"
EXPECTED = FIXTURE / "expected.json"
DISPOSITIONS = ("allow", "deny", "ask")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_expected():
    content = EXPECTED.read_bytes()
    return json.loads(content), hashlib.sha256(content).hexdigest()


def load_expected():
    return read_expected()[0]


def bind_paths(value, paths):
    """Fill host-local paths in reviewed config: each ``{key}`` of ``paths``.
    Any other text is kept as written, ``${VAR}`` placeholders included."""
    if isinstance(value, str):
        for key, path in paths.items():
            value = value.replace("{" + key + "}", path)
        return value
    if isinstance(value, list):
        return [bind_paths(item, paths) for item in value]
    if isinstance(value, dict):
        return {key: bind_paths(item, paths) for key, item in value.items()}
    return value


def object_value(value, field):
    require(isinstance(value, dict), f"{field} must be an object")
    return value


def unique_strings(value, field):
    require(isinstance(value, list) and all(isinstance(item, str) and item for item in value),
            f"{field} must be a list of names or rules")
    require(len(set(value)) == len(value), f"{field} contains duplicate entries")
    return set(value)


def nodes(directory, *, recursive=False):
    """Record every child with lstat. Only descend into actual directories."""
    found = {}
    pending = [directory]
    while pending:
        for child in pending.pop().iterdir():
            mode = child.lstat().st_mode
            found[child.relative_to(directory).as_posix()] = mode
            if recursive and stat.S_ISDIR(mode):
                pending.append(child)
    return found


def inventory(runtime, expected, install, *, rendered_runtime=None):
    # A frozen render projected elsewhere still contains its original absolute paths.
    rendered_runtime = runtime if rendered_runtime is None else rendered_runtime
    counts = {}
    failures = []

    def check(bot, category, item, good):
        row = counts.setdefault(category, {"checked": 0, "matched": 0})
        row["checked"] += 1
        if good:
            row["matched"] += 1
        else:
            failures.append(f"{bot}/{category}/{item}")
        return good

    def names(bot, category, actual, wanted, prefix=""):
        for name in sorted(actual | wanted):
            check(bot, category, prefix + name, name in actual and name in wanted)

    require(expected["schema"] == 1 and set(expected["bots"]) == {"manager", "worker"},
            "expected both fixture identities")
    require(stat.S_ISDIR(runtime.lstat().st_mode), "expected a physical bots directory")
    roster = nodes(runtime)
    names("fleet", "roster", set(roster), set(expected["bots"]))
    for bot, profile in expected["bots"].items():
        directory = runtime / bot
        if not check(bot, "directories", ".", stat.S_ISDIR(roster.get(bot, 0))):
            continue
        top = nodes(directory)
        check(bot, "project-inputs", "CLAUDE.local.md", not os.path.lexists(directory / "CLAUDE.local.md"))
        if check(bot, "files", "CLAUDE.md", stat.S_ISREG(top.get("CLAUDE.md", 0))):
            content = (directory / "CLAUDE.md").read_bytes()
            shared_path = os.fsencode(rendered_runtime.parent.parent / "shared")
            shared_line = b"\nFleet-shared docs at `" + shared_path + b"`:\n"
            canonical = content.replace(shared_line, b"\nFleet-shared docs at `{shared_dir}`:\n", 1)
            check(bot, "instruction-digests", "CLAUDE.md", content.count(shared_line) == 1
                  and hashlib.sha256(canonical).hexdigest() == profile["instruction_sha256"])
            instructions = content.decode("utf-8")
            prior = -1
            for row in profile["snippets"]:
                marker = row["marker"]
                pos = instructions.find(marker)
                check(bot, "snippets", row["source"], pos > prior and instructions.count(marker) == 1)
                prior = max(prior, pos)

        tool_dir = directory / "tools"
        if check(bot, "directories", "tools", stat.S_ISDIR(top.get("tools", 0))):
            tools = nodes(tool_dir)
            # Beside the declared tools, every bot has the composer's own: its gh
            # wrapper and the name it signs GitHub posts with.
            composed = profile["composed_tools"]
            names(bot, "tools", set(tools), set(profile["tools"]) | set(composed))
            for name, row in composed.items():
                mode = tools.get(name, 0)
                content = (tool_dir / name).read_bytes() if stat.S_ISREG(mode) else None
                check(bot, "composed-tools", name, content is not None and stat.S_IMODE(mode) == int(row["mode"], 8)
                      and hashlib.sha256(content).hexdigest() == row["sha256"])
            for name, row in profile["tools"].items():
                mode = tools.get(name, 0)
                content = (tool_dir / name).read_bytes() if stat.S_ISREG(mode) else None
                check(bot, "executables", name, content is not None
                      and stat.S_IMODE(mode) == int(row["mode"], 8) and row["marker"].encode() in content)
                check(bot, "tool-digests", name,
                      content is not None and hashlib.sha256(content).hexdigest() == row["sha256"])

        if check(bot, "files", ".mcp.json", stat.S_ISREG(top.get(".mcp.json", 0))):
            mcp = object_value(json.loads((directory / ".mcp.json").read_bytes()), ".mcp.json")
            for extra in sorted(set(mcp) - {"mcpServers"}):
                check(bot, "mcp-fields", extra, False)
            servers = object_value(mcp.get("mcpServers"), "mcpServers")
            names(bot, "servers", set(servers), set(profile["servers"]))
            # A local server starts through the install's connector launcher
            # (#3399), named by its absolute path.
            native = {"native": str(install / "src/claudlobby/_runtime_scripts")}
            for name, row in profile["servers"].items():
                check(bot, "server-config", name, servers.get(name) == bind_paths(row["native"], native))
            for name in profile["absent"]:
                check(bot, "absences", name, name not in servers)

        if not check(bot, "directories", ".claude", stat.S_ISDIR(top.get(".claude", 0))):
            continue
        claude = nodes(directory / ".claude")
        # Claude creates a project-local write cache. The fleet can also keep
        # its session handoff here. Neither is an additional equipment source.
        state = {"session.md": stat.S_ISREG, ".cc-writes": stat.S_ISDIR}
        for name in sorted(set(claude) - {"skills", "settings.local.json"}):
            check(bot, "project-inputs", ".claude/" + name, name in state and state[name](claude[name]))
        skill_dir = directory / ".claude/skills"
        if check(bot, "directories", ".claude/skills", stat.S_ISDIR(claude.get("skills", 0))):
            shared = expected["shared_skill_resources"]
            entries = nodes(skill_dir)
            bundles = {name for name, mode in entries.items() if stat.S_ISDIR(mode)}
            names(bot, "skills", bundles, set(profile["skills"]))
            names(bot, "shared-resource-files", set(entries) - bundles, set(shared))
            for name, row in shared.items():
                mode = entries.get(name, 0)
                regular = stat.S_ISREG(mode)
                check(bot, "shared-resource-digests", name, regular and digest(skill_dir / name) == row["sha256"])
                check(bot, "shared-resource-modes", name, regular and stat.S_IMODE(mode) == int(row["mode"], 8))
            for name, row in profile["skills"].items():
                if name not in bundles:
                    continue
                skill = skill_dir / name
                members = nodes(skill, recursive=True)
                directories = {member for member, mode in members.items() if stat.S_ISDIR(mode)}
                files = set(row["files"])
                parents = {str(parent) for member in files for parent in Path(member).parents if parent != Path(".")}
                names(bot, "skill-directories", directories, parents, prefix=name + "/")
                names(bot, "skill-files", set(members) - directories, files, prefix=name + "/")
                for member, sha in row["files"].items():
                    regular = stat.S_ISREG(members.get(member, 0))
                    check(bot, "skill-digests", f"{name}/{member}", regular and digest(skill / member) == sha)
                if "marker" in row:
                    member = row["resource"]
                    check(bot, "resources", name, stat.S_ISREG(members.get(member, 0))
                          and (skill / member).read_text().strip() == row["marker"])

        if not check(bot, "files", ".claude/settings.local.json", stat.S_ISREG(claude.get("settings.local.json", 0))):
            continue
        settings = object_value(json.loads((directory / ".claude/settings.local.json").read_bytes()), "settings")
        trusted = unique_strings(settings.get("enabledMcpjsonServers"), "enabledMcpjsonServers")
        names(bot, "trusted-servers", trusted, set(profile["servers"]))
        host_paths = {"cli": str(install / "bin/claudlobby"), "bot_dir": str(rendered_runtime / bot),
                      "data_root": str(rendered_runtime.parents[3])}
        wanted_settings = bind_paths(object_value(expected["project_settings"], "project_settings"), host_paths)
        other_settings = set(settings) - {"permissions", "hooks", "enabledMcpjsonServers"}
        for key in sorted(other_settings | set(wanted_settings)):
            # JSON equality also distinguishes native booleans from numbers.
            check(bot, "project-settings", key, key in other_settings and key in wanted_settings
                  and json.dumps(settings[key], sort_keys=True) == json.dumps(wanted_settings[key], sort_keys=True))

        permissions = object_value(settings.get("permissions"), "settings.permissions")
        oracle = object_value(profile.get("permissions"), "expected permissions")
        require(set(oracle) == set(DISPOSITIONS), "expected permissions must specify allow, deny and ask")
        for extra in sorted(set(permissions) - set(DISPOSITIONS)):
            check(bot, "permissions", extra, False)
        sibling = rendered_runtime / ("manager" if bot == "worker" else "worker")
        for disposition in DISPOSITIONS:
            rules = unique_strings(oracle[disposition], "expected permissions." + disposition)
            wanted = {rule.replace("{sibling_dir}", str(sibling)).replace("{data_root}", host_paths["data_root"])
                      for rule in rules}
            if disposition == "ask" and not wanted and disposition not in permissions:
                actual = set()
            else:
                actual = unique_strings(permissions.get(disposition), "permissions." + disposition)
            names(bot, disposition, actual, wanted)

        hooks = []
        for event, groups in object_value(settings.get("hooks"), "settings.hooks").items():
            require(isinstance(groups, list) and groups, "expected a nonempty list of hook groups")
            for group in groups:
                group = object_value(group, "hook group")
                require(set(group) <= {"matcher", "hooks"}, "unexpected hook group field")
                registered = group.get("hooks")
                require(isinstance(registered, list) and registered, "expected a nonempty list of hooks")
                for hook in registered:
                    hooks.append((event, group.get("matcher", ""), object_value(hook, "hook")))
        substitutions = {"{" + key + "}": value for key, value in host_paths.items()}
        for row in profile["hooks"]:
            command = (shlex.join(substitutions.get(arg, arg) for arg in row["argv"])
                       if "argv" in row else row["command"])
            wanted = (row["event"], row["matcher"], {"type": "command", "command": command, "timeout": row["timeout"]})
            check(bot, "hooks", row["event"], hooks.count(wanted) == 1)
            if wanted in hooks:
                hooks.remove(wanted)
        for event, _, _ in hooks:
            check(bot, "hooks", f"unexpected-{event}", False)
    return {"scope": "installed", "counts": counts, "mismatches": failures}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bots", type=Path)
    parser.add_argument("--installation", required=True, type=Path)
    args = parser.parse_args()
    try:
        bots = args.bots.parent.resolve(strict=True) / args.bots.name
        expected, sha = read_expected()
        result = inventory(bots, expected, args.installation.resolve(strict=True))
        result["expectation_sha256"] = sha
        print(json.dumps(result, sort_keys=True))
        return int(bool(result["mismatches"]))
    except (OSError, KeyError, ValueError, TypeError, AttributeError, IndexError, RuntimeError) as exc:
        print(f"Installed inventory unavailable: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
