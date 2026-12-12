"""Compare the installed Claude control with the independently authored fixture.

Run with the canary fleet's runtime/bots directory. This measures installed
equipment. Native discovery, invocation and effects are separate observations.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
from pathlib import Path
import stat
import sys


FIXTURE = Path(__file__).resolve().parent / "fixture"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def children(directory):
    return {entry.name for entry in directory.iterdir()} if directory.is_dir() else set()


def inventory(runtime, expected, install):
    counts = {}
    failures = []

    def check(bot, category, item, good):
        row = counts.setdefault(category, {"checked": 0, "matched": 0})
        row["checked"] += 1
        if good:
            row["matched"] += 1
        else:
            failures.append(f"{bot}/{category}/{item}")

    def names(bot, category, actual, wanted):
        for name in sorted(actual | wanted):
            check(bot, category, name, name in actual and name in wanted)

    if expected["schema"] != 1 or set(expected["bots"]) != {"manager", "worker"}:
        raise ValueError("expected both fixture identities")
    names("fleet", "roster", children(runtime), set(expected["bots"]))
    for bot, profile in expected["bots"].items():
        directory = runtime / bot
        instructions = (directory / "CLAUDE.md").read_text()
        prior = -1
        for row in profile["snippets"]:
            marker = row["marker"]
            pos = instructions.find(marker)
            check(bot, "snippets", row["source"], pos > prior and instructions.count(marker) == 1)
            prior = max(prior, pos)
        skill_dir = directory / ".claude/skills"
        shared = expected["shared_skill_resources"]
        entries = children(skill_dir)
        bundles = {name for name in entries if (skill_dir / name).is_dir()}
        names(bot, "skills", bundles, set(profile["skills"]))
        names(bot, "shared-resource-files", entries - bundles, set(shared))
        for name, row in shared.items():
            path = skill_dir / name
            regular = not path.is_symlink() and path.is_file()
            check(bot, "shared-resource-digests", name, regular and digest(path) == row["sha256"])
            check(bot, "shared-resource-modes", name, regular and stat.S_IMODE(path.stat().st_mode) == int(row["mode"], 8))
        for name, row in profile["skills"].items():
            skill = skill_dir / name
            resource = skill / row["resource"]
            actual = {path.relative_to(skill).as_posix() for path in skill.rglob("*") if path.is_file()}
            names(bot, "skill-files", actual, set(row["files"]))
            for member, sha in row["files"].items():
                path = skill / member
                check(bot, "skill-digests", name + "/" + member, path.is_file() and digest(path) == sha)
            if "marker" in row:
                check(bot, "resources", name, resource.is_file() and resource.read_text().strip() == row["marker"])
        tool_dir = directory / "tools"
        names(bot, "tools", children(tool_dir), set(profile["tools"]))
        for name, row in profile["tools"].items():
            script = tool_dir / name
            check(bot, "executables", name, script.is_file()
                  and stat.S_IMODE(script.stat().st_mode) == int(row["mode"], 8)
                  and row["marker"] in script.read_text())
        servers = json.loads((directory / ".mcp.json").read_bytes())["mcpServers"]
        names(bot, "servers", set(servers), set(profile["servers"]))
        for name, row in profile["servers"].items():
            check(bot, "server-config", name, servers.get(name) == row["native"])
        for name in profile["absent"]:
            check(bot, "absences", name, name not in servers)
        settings = json.loads((directory / ".claude/settings.local.json").read_bytes())
        sibling = runtime / ("manager" if bot == "worker" else "worker")
        for disposition, rules in profile["permissions"].items():
            wanted = {rule.replace("{sibling_dir}", str(sibling)) for rule in rules}
            names(bot, disposition, set(settings.get("permissions", {}).get(disposition, [])), wanted)
        hooks = [(event, group.get("matcher", ""), hook)
                 for event, groups in settings.get("hooks", {}).items()
                 for group in groups for hook in group["hooks"]]
        substitutions = {"{cli}": str(install / "bin/claudlobby"), "{bot_dir}": str(directory),
                         "{data_root}": str(runtime.parents[3])}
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
        path = FIXTURE / "expected.json"
        result = inventory(args.bots.resolve(strict=True), json.loads(path.read_bytes()), args.installation.resolve(strict=True))
        result["expectation_sha256"] = digest(path)
        print(json.dumps(result, sort_keys=True))
        return int(bool(result["mismatches"]))
    except (OSError, KeyError, ValueError, TypeError) as exc:
        print(f"Installed inventory unavailable: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
