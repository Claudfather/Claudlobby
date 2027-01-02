"""Native command and filesystem limits for a private Codex bot."""

from __future__ import annotations

import json
from pathlib import Path
import sys

from .native_session import NativeSessionError, _plain

PROFILE = "claudlobby_read_only"
# The interactive CLI adds this server independently of project settings.
TERMINAL_SERVER = "codex_tui"
_LINUX = sys.platform == "linux"
_BOT_READS = ("AGENTS.md", ".agents/skills", "tools")
FLEET_READS = {
    "Bash(claudlobby --json message receipt *)": ["claudlobby", "--json", "message", "receipt"],
    "Bash(claudlobby --json assignment show *)": ["claudlobby", "--json", "assignment", "show"],
}
TASK_COMMANDS = {
    f"Bash(claudlobby --json {op} *)": ["claudlobby", "--json", *op.split()]
    for op in ("task admit", "task assign", "assignment deliver", "assignment accept", "assignment complete")
} | FLEET_READS


def supports_task_denials(permissions) -> bool:
    """Only a withdrawal of an entire translated command has a native equivalent here."""
    return not permissions.allow and set(permissions.deny).issubset(TASK_COMMANDS)


def require_published_policy(snapshot, cwd, layout) -> None:
    """Check policy content and mode against the selected publication."""
    from .config_plan import path_state

    owned = {row["target"]: row["state"] for row in snapshot["owned_outputs"]}
    for name in layout.project_policy:
        target = cwd / name
        expected = owned.get(str(target))
        if (not expected or expected["kind"] != "file" or not target.is_file()
                or path_state(_plain(target))["node"] != expected):
            raise NativeSessionError("managed Codex policy differs from the active configuration")


def _filesystem(root: Path, cwd: Path, binary: Path | None = None) -> dict[str, str]:
    if not root.is_absolute() or root == cwd or not cwd.is_relative_to(root) or ".." in cwd.parts:
        raise NativeSessionError("expected a bot directory inside the installation data root")
    if _LINUX:
        files = {":minimal": "read"}
        if binary is not None:
            # The sandbox re-execs the exact Codex binary selected at launch.
            if binary.is_relative_to(root) or binary.resolve() != binary or not binary.is_file():
                raise NativeSessionError("expected a Codex executable outside the data root")
            files[str(binary)] = "read"
        # A nested .env mask inside a read-only bind can prevent bubblewrap
        # from mounting the workspace at all. Bind only the bot's inputs.
        files.update({str(cwd / name): "read" for name in _BOT_READS})
        return files
    # macOS also grants scratch access at the physical /private paths.
    return {
        ":minimal": "read", ":tmpdir": "deny", "/tmp": "deny", "/private/tmp": "deny",
        "/var/tmp": "deny", "/private/var/tmp": "deny",
        str(root): "deny", str(cwd): "read", str(cwd / ".env"): "deny",
    }


def _rules(files: dict[str, str]) -> list[str]:
    return [f"{json.dumps(path, ensure_ascii=False)} = {json.dumps(mode)}"
            for path, mode in files.items()]


def render(root: Path, cwd: Path) -> str:
    return "\n".join((f"[permissions.{PROFILE}.filesystem]", *_rules(_filesystem(root, cwd)),
                      f"[permissions.{PROFILE}.network]", "enabled = false"))


def launch_args(root: Path, cwd: Path, *, binary: Path | None = None) -> tuple[str, ...]:
    """Codex also resolves the selected profile before loading a trusted project."""
    rules = ", ".join(_rules(_filesystem(root, cwd, binary)))
    definition = f"permissions.{PROFILE} = {{filesystem = {{{rules}}}, network = {{enabled = false}}}}"
    return "-c", definition, "-c", f'default_permissions="{PROFILE}"'


def require(root: Path, cwd: Path, home: dict, project: dict) -> None:
    """Check both layers again before readiness. Native TOML tables can merge."""
    if any("sandbox_mode" in layer or "sandbox_workspace_write" in layer for layer in (home, project)):
        raise NativeSessionError("Codex legacy sandbox settings conflict with the managed Codex profile")
    # Only the managed project owns the selector. Never override an operator choice.
    if "default_permissions" in home or project.get("default_permissions", PROFILE) != PROFILE:
        raise NativeSessionError("Codex launch would override a selected permissions profile")
    # This launch profile admits no connectors. Codex merges private
    # servers into the project, even after a managed server is removed.
    if any(layer.get("mcp_servers", {}) != {} for layer in (home, project)):
        raise NativeSessionError("unexpected MCP server configuration for a connector-free Codex bot")
    private = home.get("permissions", {})
    if not isinstance(private, dict) or PROFILE in private:
        raise NativeSessionError("private settings conflict with the managed Codex profile")
    profiles = project.get("permissions", {})
    selected = profiles.get(PROFILE) if isinstance(profiles, dict) else None
    expected = {"filesystem": _filesystem(root, cwd), "network": {"enabled": False}}
    if (selected != expected or selected["network"]["enabled"] is not False
            or "default_permissions" not in project or project.get("approval_policy") != "never"):
        raise NativeSessionError("managed Codex permissions differ from the selected bot")
    if _LINUX and any((cwd / name).is_symlink() for name in (".agents", *_BOT_READS)):
        raise NativeSessionError("managed Codex input path is redirected")
