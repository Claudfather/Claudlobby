"""Account-local host routes and inert labels shared through fleet manifests."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

import yaml


class HostDirectoryError(ValueError):
    """Safe for display. Never include file contents or connection settings."""


_LABEL = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
_DNS_PART = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_SSH_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_LAUNCHER = re.compile(r"(?:/[A-Za-z0-9_.+ -]+)+")


def validate_host_label(value: object) -> str:
    if not isinstance(value, str) or not _LABEL.fullmatch(value) or value == "local":
        raise HostDirectoryError("external_hosts requires lowercase host labels other than local")
    return value


@dataclass(frozen=True)
class HostTarget:
    ssh: str
    cli: str | None = None

    def __post_init__(self):
        if (not isinstance(self.ssh, str) or len(self.ssh) > 253
                or not (_SSH_ALIAS.fullmatch(self.ssh)
                        or all(_DNS_PART.fullmatch(part) for part in self.ssh.split(".")))):
            raise HostDirectoryError("ssh must be a single SSH alias or DNS name")
        if self.cli is not None and (
                not isinstance(self.cli, str) or not _LAUNCHER.fullmatch(self.cli)
                or " -" in self.cli
                or any(part != part.strip() or part in (".", "..") for part in self.cli.split("/"))):
            raise HostDirectoryError("cli must be an absolute launcher path")


class _HostsLoader(yaml.SafeLoader):
    """Reject ambiguous routes before PyYAML collapses duplicate keys."""

    def construct_object(self, node, deep=False):
        if node.tag not in ("tag:yaml.org,2002:map", "tag:yaml.org,2002:str"):
            raise HostDirectoryError("hosts.yaml accepts only mappings and strings")
        return super().construct_object(node, deep=deep)

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, yaml.MappingNode):
            raise HostDirectoryError("expected a mapping in hosts.yaml")
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise HostDirectoryError("hosts.yaml requires unique string keys")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def hosts_path() -> Path:
    return Path.home() / ".config/claudlobby/hosts.yaml"


def parse_host_target(label: str, raw: dict) -> HostTarget:
    """Use the same validation for a proposed entry and the saved directory."""
    validate_host_label(label)
    if (not isinstance(raw, dict) or raw.keys() - {"ssh", "cli"}
            or ("cli" in raw and raw["cli"] is None)):
        raise HostDirectoryError("each host must be a mapping with optional ssh and cli")
    return HostTarget(raw.get("ssh", label), raw.get("cli"))


def load_hosts(path: Path | None = None) -> dict[str, HostTarget]:
    """Load only on demand. A workstation with no directory knows just local."""
    if path is None:
        path = hosts_path()
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        raise HostDirectoryError("cannot read hosts.yaml") from exc
    try:
        doc = yaml.load(content, Loader=_HostsLoader)
    except HostDirectoryError:
        raise
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise HostDirectoryError("invalid YAML in hosts.yaml") from exc
    if (not isinstance(doc, dict) or set(doc) != {"external_hosts"}
            or not isinstance(doc["external_hosts"], dict)):
        raise HostDirectoryError("hosts.yaml requires one external_hosts mapping")
    return {name: parse_host_target(name, entry) for name, entry in doc["external_hosts"].items()}


def visible_hosts(directory: dict[str, HostTarget] | None,
                  references: list[str] | None = None) -> list[dict[str, str]]:
    """Generated callers have no account directory and see references only."""
    items = [{"host": "local", "connection": "this machine"}]
    names = references if references is not None else directory or {}
    for name in sorted(names):
        if directory is None:
            connection = "referenced"
        else:
            connection = "configured" if name in directory else "unconfigured"
        items.append({"host": name, "connection": connection})
    return items
