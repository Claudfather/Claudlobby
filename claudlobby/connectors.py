"""The one reader of a service's two files (#3402).

A service (PostHog, Slack, ...) is a server, ``library/mcp/<name>.json``, and a guide,
``library/integrations/<name>.md``; it can have either or both. Whatever in the package needs one of
them asks here, so only this module knows where the files are and what they look like.

A file that can't be used is still found. Each field it can't fill holds a ``ValueError`` that names the
file and the reason, and reading that field raises it: a caller that needs only the name goes on, and one
that needs the field refuses or catches it. When the file could not be read or parsed at all, the error's
``__cause__`` is what that raised.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING

from .loader import LibraryItem, _read_tool_grants, library_item, parse_frontmatter, requires_in

if TYPE_CHECKING:
    from .paths import Paths


class _Found:
    """A field that holds a ``ValueError`` raises it when it is read."""

    def __getattribute__(self, field: str):
        value = super().__getattribute__(field)
        if isinstance(value, ValueError):
            raise value.with_traceback(None)
        return value


@dataclass(frozen=True)
class Server(_Found):
    name: str
    path: Path
    shipped: bool  # from the install's own library, not a fleet's
    document: dict  # the file whole, for the path audit
    entries: dict[str, dict]  # each server in the file, by its name there; only the first is wired
    keys: dict  # what `_env_contract` holds
    tools: list
    read_only: list | None  # None: the file doesn't split its tools
    as_of: object  # as written; mcp_direct.fragment_as_of checks it
    wrapper: object  # as written; mcp_direct.fragment_wrapper checks it
    global_binary: str | None
    deprecated: str | None  # what to use instead

    @property
    def wire(self) -> dict | None:
        """The entry that goes into ``.mcp.json``."""
        return next(iter(self.entries.values()), None)


@dataclass(frozen=True)
class Guide(_Found):
    name: str
    path: Path
    head: dict  # the header whole
    item: LibraryItem  # what CLAUDE.md composes
    keys: dict  # what `env_contract` holds
    tool_grants: list[str]
    ask_grants: list[str]
    deny_grants: list[str]
    requires: dict[str, list[str]]


def find_server(paths: Paths, name: str) -> Server | None:
    """The server ``name``, or None. A fleet's own file wins over the install's."""
    path = paths.find_library_file("mcp", name, ".json")
    return None if path is None else _server(paths, name, path)


def find_guide(paths: Paths, name: str) -> Guide | None:
    """The guide ``name`` or ``dir/name``, or None. A fleet's own file wins over the install's."""
    path = paths.find_library_file("integrations", name, ".md")
    return None if path is None else _guide(paths, name, path)


def guides(paths: Paths, names: list[str]) -> list[Guide]:
    """The guides these entries name, in order: ``name``, ``dir/name``, or ``dir/`` for every one below
    the folder. An entry that names none is left out; a guide that two entries name comes twice."""
    out: list[Guide] = []
    for entry in names:
        if entry.endswith("/"):
            folder = entry.rstrip("/")
            for name, path in paths.expand_library_folder("integrations", folder).items():
                out.append(_guide(paths, f"{folder}/{name}" if folder else name, path))
        elif (guide := find_guide(paths, entry)) is not None:
            out.append(guide)
    return out


def servers(paths: Paths) -> list[Server]:
    """Every server: the install's, then the fleet's own, also one that replaces another."""
    return _all(paths, "mcp", "*.json", _server)


def all_guides(paths: Paths) -> list[Guide]:
    """Every guide, those in folders too: the install's, then the fleet's own, as in :func:`servers`."""
    return _all(paths, "integrations", "**/*.md", _guide)


def _all(paths: Paths, kind: str, pattern: str, read) -> list:
    return [
        read(paths, path.relative_to(library / kind).with_suffix("").as_posix(), path)
        for library in dict.fromkeys((paths.base_library, paths.overlay_library))
        for path in sorted((library / kind).glob(pattern))
        if not path.stem.lower().startswith("readme")
    ]


def _server(paths: Paths, name: str, path: Path) -> Server:
    found = (name, path, path.is_relative_to(paths.base_library))
    try:
        document = _parsed(path, json.loads, "invalid JSON in MCP fragment")
        if not isinstance(document, dict):
            raise ValueError(f"MCP fragment {path} is not a mapping")
    except ValueError as exc:
        return Server(*found, *[exc] * (len(fields(Server)) - len(found)))
    contract = _held(_mapping, document, "_permissions_contract", path)
    usable = isinstance(contract, dict)
    note = document.get("_deprecated")
    return Server(
        *found,
        document=document,
        entries={k: v for k, v in document.items() if not k.startswith("_") and isinstance(v, dict)},
        keys=_held(_mapping, document, "_env_contract", path),
        tools=(contract.get("tools") or []) if usable else contract,
        read_only=contract.get("read_only_tools") if usable else contract,
        as_of=document.get("_resolve_as_of"),
        wrapper=document.get("_wrapper"),
        global_binary=document.get("_global_binary"),
        deprecated=((note.strip() if isinstance(note, str) else "") or "no replacement is named")
        if "_deprecated" in document else None,
    )


def _guide(paths: Paths, name: str, path: Path) -> Guide:
    try:
        head, body = _parsed(path, parse_frontmatter, "cannot read integration")
    except ValueError as exc:
        # One that can't be opened grants and requires nothing: `config validate` goes on and reports it.
        rules = [[], [], [], {}] if isinstance(exc.__cause__, OSError) else [exc] * 4
        return Guide(name, path, exc, exc, exc, *rules)
    return Guide(
        name,
        path,
        head=head,
        item=_held(_item, path, head, body),
        keys=_held(_mapping, head, "env_contract", path),
        **{key: _held(_read_tool_grants, head, key, f"integration '{name}'")
           for key in ("tool_grants", "ask_grants", "deny_grants")},
        requires=requires_in(head),
    )


def _held(read, *args):
    """What ``read`` answers, or the ``ValueError`` it ends with, for the field to hold."""
    try:
        return read(*args)
    except ValueError as exc:
        return exc


def _mapping(document: dict, key: str, path: Path) -> dict:
    value = document.get(key) or {}
    if not isinstance(value, dict):
        raise ValueError(f"{path}: {key} is not a mapping")
    return value


def _item(path: Path, head: dict, body: str) -> LibraryItem:
    if not isinstance(head.get("title") or "", str):
        raise ValueError(f"{path}: title is not text")
    return library_item(path, head, body)


#: What each file held when it was last parsed, with its size and time of change then.
_PARSED: dict[Path, tuple[tuple[int, int], object]] = {}


def _parsed(path: Path, parse, failed: str):
    """What ``parse`` makes of a file, which is parsed again only once it has changed. The answer is a
    copy, so nothing a caller does to it reaches the next caller."""
    try:
        stat = path.stat()
        stamp = (stat.st_size, stat.st_mtime_ns)
        if path not in _PARSED or _PARSED[path][0] != stamp:
            _PARSED[path] = (stamp, parse(path.read_text()))
        return copy.deepcopy(_PARSED[path][1])
    except (OSError, ValueError) as exc:  # what is not JSON, or not UTF-8, is a ValueError
        raise ValueError(f"{failed} {path}: {exc}") from exc
