"""Read native launch settings and hook approvals without modifying either."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import codex_permissions
from .native_session import NativeSessionError, NativeSessionPending, _plain


_EVENTS = {"SessionStart": "session_start", "UserPromptSubmit": "user_prompt_submit",
           "PreToolUse": "pre_tool_use"}


def _version(event: str, group: dict) -> str:
    # Codex hooks/engine/discovery.rs hook_hash and config/fingerprint.rs
    # version_for_toml. A matcher changes what the approved command covers.
    (command,) = group["hooks"]
    handler = {"timeout": 600, "async": False, **command}
    identity = {"event_name": event, "hooks": [handler]}
    if "matcher" in group:
        identity["matcher"] = group["matcher"]
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()


def _settings(home: Path, *, optional=False) -> dict:
    try:
        import tomllib
    except ImportError:  # Python 3.10
        try:
            import tomli as tomllib
        except ImportError:
            raise NativeSessionError("Codex hook review needs Python 3.11 or tomli") from None
    try:
        with _plain(home / "config.toml").open("rb") as config:
            settings = tomllib.load(config)
    except FileNotFoundError:
        if optional:
            return {}
        raise NativeSessionPending("waiting for Codex project and hook review") from None
    except (OSError, tomllib.TOMLDecodeError, UnicodeError):
        raise NativeSessionError("cannot read Codex settings") from None
    return settings


def require_launch_policy(home: Path, cwd: Path, root: Path, *, reviewing=False) -> dict:
    """An empty first-run home is valid until the terminal needs trust."""
    settings = _settings(home, optional=not reviewing)
    project = _settings(cwd / ".codex", optional=True)
    codex_permissions.require(root, cwd, settings, project)
    return settings


def _table(parent, key):
    value = parent.get(key, {})
    if not isinstance(value, dict):
        raise NativeSessionError("invalid Codex hook review state")
    return value


def require_definition(home: Path, expected: str) -> Path:
    try:
        path = _plain(home / "hooks.json")
        actual = path.read_bytes()
    except OSError:
        raise NativeSessionError("cannot read managed Codex session hooks") from None
    if actual != expected.encode():
        raise NativeSessionError("Codex session hook differs from the selected bot")
    return path


def require_review(home: Path, cwd: Path, expected: str, *, root: Path) -> None:
    """Check the exact rendered file and each approval before accepting input."""
    path = require_definition(home, expected)
    config = require_launch_policy(home, cwd, root, reviewing=True)
    project = _table(_table(config, "projects"), str(cwd))
    if project.get("trust_level") != "trusted":
        raise NativeSessionPending("waiting for Codex project trust at the bot root")
    features = _table(config, "features")
    if any(features.get(key, True) is not True for key in ("hooks", "codex_hooks")):
        raise NativeSessionError("Codex hooks are disabled")
    states = _table(_table(config, "hooks"), "state")
    for name, groups in json.loads(expected)["hooks"].items():
        event = _EVENTS[name]
        (group,) = groups
        state = _table(states, f"{path}:{event}:0:0")
        if state.get("enabled", True) is not True or state.get("trusted_hash") != _version(event, group):
            raise NativeSessionPending(f"review the Codex {name} command in /hooks")
