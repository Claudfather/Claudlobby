"""The one reader of a service's files (#3402).

A service (PostHog, Slack, ...) is a server, which a bot's tools come from, and a guide, which the bot
reads; it can have either or both. The install has one folder for each, ``library/connectors/<name>/``:
``connector.yaml`` holds each fact once, and ``guide.md`` is the guide's text. A fleet's own service is
still two files in its library, ``mcp/<name>.json`` and ``integrations/<name>.md``, and each of them wins
over that half of the install's folder. Whatever in the package needs a server or a guide asks here, so
only this module knows where the files are and what they look like.

A file that can't be used is still found. Each field it can't fill holds a ``ValueError`` that names the
file and the reason, and reading that field raises it: a caller that needs only the name goes on, and one
that needs the field refuses or catches it. When the file could not be read or parsed at all, the error's
``__cause__`` is what that raised.
"""

from __future__ import annotations

import copy
import json
import re
from contextlib import suppress
from dataclasses import dataclass, fields
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import yaml

from .loader import LibraryItem, PlacedLoader, _read_tool_grants, library_item, parse_frontmatter, requires_in
from .shown_text import shown_error, shown_path, shown_shape

if TYPE_CHECKING:
    from .config import ConnectorEntry
    from .paths import Paths


class _Found:
    """A field that holds a ``ValueError`` raises it when it is read."""

    def __getattribute__(self, field: str):
        value = super().__getattribute__(field)
        if isinstance(value, ValueError):
            raise value.with_traceback(None)
        return value

    @property
    def file(self) -> str:
        """The file as a message names it: ``slack/connector.yaml``, or a fleet's own ``slack.json``."""
        return f"{self.name}/{self.path.name}" if self.shipped else self.path.name


@dataclass(frozen=True)
class Server(_Found):
    name: str
    path: Path
    shipped: bool  # from the install's folder, not a fleet's file
    document: dict  # what the path audit walks: the entry, or a fleet's file whole
    entries: dict[str, dict]  # each server in the file, by its name there; only the first is wired
    keys: dict  # each key it needs: {description, default_tier, secret, scope, source, provided_by}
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
    shipped: bool
    head: dict  # the header, or connector.yaml, whole
    item: LibraryItem  # what CLAUDE.md composes
    keys: dict  # as in Server, without those only the server needs
    tool_grants: list[str]
    ask_grants: list[str]
    deny_grants: list[str]
    requires: dict[str, list[str]]


class Address(NamedTuple):
    """A value that says where its service's keys are sent."""

    sure: bool  # it stands where an address names its computer; otherwise nothing says that it is no address
    usual: bool  # without it they go to the provider's usual address


# ----------------------------------------------------------------------
# connector.yaml: its fields, each with the kind of its value
# ----------------------------------------------------------------------

#: How a key is tested with its provider; library/connectors/README.md says what each field means.
_CHECK = dict.fromkeys(
    "kind login request token scope send form json query instead only shape reads error codes rejected "
    "lacks_permission wrong_value status_page reaches choices settles empty refused clock means needs".split(),
    object,
)
_KEY = {"description": str, "level": str, "secret": bool, "source": str, "address": bool}
_TESTED = {"docs": [str], "read": date, "check": _CHECK, "not_checked": str, "either": str}
_WIRE = {"command": str, "args": [str], "env": {str: str}, "type": str, "url": str, "headers": {str: str}}
_PACK = {
    "title": str,
    "keys": {str: {**_KEY, **_TESTED}},
    "server": {
        **_WIRE, "as_of": date, "wrapper": str, "deprecated": str,
        "keys": {str: {**_KEY, **_TESTED, "scope": str}},
        "tools": {"read_only": [str], "ask": [str], "all": [str]},
    },
    "tool_grants": [str], "ask_grants": [str], "deny_grants": [str],
    "requires": {"skills": [str], "protocols": [str]},
}
_WORDS = {str: "text", bool: "true or false", date: "a date"}


def _check(value, kind, at: str = "") -> None:
    """Refuse a value that isn't of ``kind``: a type, ``[kind]`` for a list, ``{str: kind}`` for a table
    of any names, or ``{field: kind}`` for one of those fields alone."""
    if isinstance(kind, dict):
        if not isinstance(value, dict):
            raise ValueError(f"`{at}` is not a table" if at else "it is not a table")
        for name, held in value.items():
            here = f"{at}.{shown_path(str(name))}" if at else shown_path(str(name))
            if name not in kind and (str not in kind or type(name) is not str):
                raise ValueError(f"`{here}` is no field of a connector.yaml")
            _check(held, kind.get(name, kind.get(str)), here)
    elif isinstance(kind, list):
        if not isinstance(value, list):
            raise ValueError(f"`{at}` is not a list")
        for held in value:
            _check(held, kind[0], at)
    elif kind is not object and type(value) is not kind:
        raise ValueError(f"`{at}` holds {shown_shape(value)}, which is not {_WORDS[kind]}")


class _PackLoader(PlacedLoader):
    """Refuses a key written twice in one table. Yaml takes the last one and says nothing."""

    def compose_mapping_node(self, anchor):
        table, seen = super().compose_mapping_node(anchor), set()
        for key, _ in table.value:
            if isinstance(key, yaml.ScalarNode):
                if key.value in seen:
                    raise ValueError(f"`{shown_path(key.value)}` is written a second time in line "
                                     f"{key.start_mark.line + 1}")
                seen.add(key.value)
        return table


def _read_pack(text: str) -> dict:
    try:
        pack = yaml.load(text, Loader=_PackLoader)
    except yaml.YAMLError as exc:
        raise ValueError(shown_error(exc)) from exc
    _check(pack, _PACK)
    if "title" not in pack:
        raise ValueError("it has no `title`")
    tools = pack.get("server", {}).get("tools", {})
    if "all" in tools and len(tools) > 1:
        raise ValueError("`server.tools` has `all` beside another list: `all` is for a server whose every tool may "
                         "run without asking")
    return pack


# ----------------------------------------------------------------------
# What a caller asks for
# ----------------------------------------------------------------------


def find_server(paths: Paths, name: str) -> Server | None:
    """The server ``name``, or None. A fleet's own file wins over the install's folder."""
    path = _own_file(paths, "mcp", f"{name}.json")
    return _pack_server(paths, name) if path is None else _server(name, path)


def find_guide(paths: Paths, name: str) -> Guide | None:
    """The guide ``name``, or a fleet's own ``dir/name``, or None. A fleet's own file wins over the
    install's folder."""
    path = _own_file(paths, "integrations", f"{name}.md")
    return _pack_guide(paths, name) if path is None else _guide(name, path)


def of_origin(paths: Paths, origin: str) -> Server | Guide | None:
    """What asks for a key whose ``RequiredVar.origin`` is ``mcp/NAME`` or ``integration/NAME``, or the login of a bot's
    ``github`` line, or None."""
    kind, _, name = origin.partition("/")
    if kind == "github_login":
        return find_guide(paths, "github")
    return find_server(paths, name) if kind == "mcp" else find_guide(paths, name) if kind == "integration" else None


def guides(paths: Paths, names: list[str]) -> list[Guide]:
    """The guides these entries name, in order: ``name``, ``dir/name``, or ``dir/`` for every one of a
    fleet's own below that folder. An entry that names none is left out; a guide that two entries name
    comes twice."""
    out: list[Guide] = []
    for entry in names:
        if entry.endswith("/"):
            folder = entry.rstrip("/")
            for name, path in paths.expand_library_folder("integrations", folder).items():
                out.append(_guide(f"{folder}/{name}" if folder else name, path))
        elif (guide := find_guide(paths, entry)) is not None:
            out.append(guide)
    return out


def wired(paths: Paths, entries: list[ConnectorEntry]) -> list[tuple[ConnectorEntry, Server]]:
    """The entries of a bot's ``connectors`` that give it a server, each with that server."""
    return [(entry, server) for entry in entries if entry.server and (server := find_server(paths, entry.name)) is not None]


def servers(paths: Paths) -> list[Server]:
    """Every server: the install's, then the fleet's own, also one that replaces another."""
    return _all(paths, _pack_server) + _all_own(paths, "mcp", "*.json", _server)


def all_guides(paths: Paths) -> list[Guide]:
    """Every guide, a fleet's in folders too: the install's, then the fleet's own, as in :func:`servers`."""
    return _all(paths, _pack_guide) + _all_own(paths, "integrations", "**/*.md", _guide)


def title(paths: Paths, name: str) -> str | None:
    """What a person calls the service ``name``, by the install's folder, or None without one that can be used. A title can
    say more, for the bot that reads it: "Linear MCP", "Google Calendar (native connector)"."""
    path = _pack_file(paths.base_library, name)
    pack = _held(_parsed, path, _read_pack, "cannot use") if path else None
    return re.sub(r"(?: MCP)?(?: \(.*\))?$", "", pack["title"]) if isinstance(pack, dict) else None


def key_tests(library: Path) -> dict[str, dict[str, dict]]:
    """How each key is tested, by service and key: what the folders of the install's ``library`` say, and
    never a fleet's file, since a test sends the key to the address it names. Raises for a broken folder."""
    return {name: tests for name in _names(library) if (tests := _tests(library, name))}


def _tests(library: Path, name: str) -> dict[str, dict]:
    path = _pack_file(library, name)
    pack = _parsed(path, _read_pack, "cannot use") if path else {}
    return {key: held for key, held in {**pack.get("keys", {}), **pack.get("server", {}).get("keys", {})}.items()
            if "check" in held or "not_checked" in held}


def addresses(paths: Paths, name: str) -> dict[str, Address]:
    """The values that say where the keys of the service ``name`` are sent, by the names in its files: what stands in the
    computer's part of an address that its server or the test of a key asks, and what its file calls one. Any other value
    that is no key counts too, though not surely, unless it stands behind that part or its file says ``address: false``."""
    keys, texts, usual = {}, [], set()
    for found in (find_guide(paths, name), find_server(paths, name)):
        with suppress(ValueError):  # a file that can't be used is reported where its fields are needed
            keys |= found.keys if found else {}
            wire = isinstance(found, Server) and found.wire or {}
            texts += [text for text in (wire.get("url"), *(wire.get("args") or ())) if "://" in str(text)]
    for held in _tests(paths.base_library, name).values():
        check = held.get("check", {})
        request, instead = check.get("request", ""), check.get("instead", {})
        texts += [str(one).partition(" ")[2] for one in (
            *(request.values() if isinstance(request, dict) else [request]), check.get("token", ""), *instead.values())]
        usual |= {*instead, *check.get("only", {})}
    hosts, behind = {*usual}, set()
    for text in map(str, texts):
        usual |= {one for one, default in _NAMED.findall(text) if default}
        text = _NAMED.sub(r"${\1}", text)
        host = re.match(r"(?:[^/?#]*://)?[^/?#]*", text)[0]
        hosts |= {one for one, _ in _NAMED.findall(host)}
        behind |= {one for one, _ in _NAMED.findall(text[len(host):])}
    is_key = {key for key, held in keys.items() if isinstance(held, dict) and held.get("secret")}  # such as a webhook's address
    said = {key: held.get("address") for key, held in keys.items() if isinstance(held, dict) and key not in is_key}
    return {**{key: Address(told is True, True) for key, told in said.items() if told or told is None and key not in behind},
            **{key: Address(True, key in usual) for key in hosts - is_key}}


def signing(paths: Paths, name: str) -> set[str]:
    """The keys of the service ``name`` that sign on this computer and are never sent."""
    return {key for key, held in _tests(paths.base_library, name).items()
            if held.get("check", {}).get("kind") in ("google", "snowflake")}


def shapes(paths: Paths, name: str) -> dict[str, str]:
    """The patterns that values of the service ``name`` have to match for a test of its keys to ask with them."""
    return {key: pattern for held in _tests(paths.base_library, name).values()
            for key, pattern in held.get("check", {}).get("shape", {}).items()}


#: ``${NAME}``, or ``${NAME:-default}``.
_NAMED = re.compile(r"\$\{([A-Za-z_]\w*)(?::-([^}]*))?\}")


def unread_folder(paths: Paths) -> Path | None:
    """A fleet's own ``library/connectors/``, which nothing reads yet: `config validate` says so."""
    folder = paths.overlay_library / "connectors"
    return folder if folder.is_dir() and paths.overlay_library != paths.base_library else None


# ----------------------------------------------------------------------
# The install's folders
# ----------------------------------------------------------------------


def _pack_file(library: Path, name: str) -> Path | None:
    """The folder's connector.yaml, or None. The name is the folder's own, so one with a slash is none."""
    path = library / "connectors" / name / "connector.yaml"
    return path if "/" not in name and path.is_file() else None


def _names(library: Path) -> list[str]:
    return sorted(path.parent.name for path in (library / "connectors").glob("*/connector.yaml"))


def _all(paths: Paths, read) -> list:
    return [found for name in _names(paths.base_library) if (found := read(paths, name)) is not None]


def _pack_server(paths: Paths, name: str) -> Server | None:
    """The folder's server: None where it has none. A folder that can't be used counts as having one."""
    path = _pack_file(paths.base_library, name)
    if path is None:
        return None
    pack = _held(_parsed, path, _read_pack, "cannot use")
    if isinstance(pack, ValueError):
        return _broken(Server, pack, name, path, True)
    if "server" not in pack:
        return None
    server = pack["server"]
    tools = server.get("tools", {})
    entry = {field: value for field, value in server.items() if field in _WIRE}
    return Server(
        name, path, True,
        document={name: entry},
        entries={name: entry},
        keys=_contract({**pack.get("keys", {}), **server.get("keys", {})}),
        tools=[tool for held in tools.values() for tool in held],
        read_only=None if "all" in tools or not tools else tools.get("read_only", []),
        as_of=server["as_of"].isoformat() if "as_of" in server else None,
        wrapper=server.get("wrapper"),
        global_binary=None,
        deprecated=server.get("deprecated"),
    )


def _pack_guide(paths: Paths, name: str) -> Guide | None:
    path = _pack_file(paths.base_library, name)
    if path is None:
        return None
    pack = _held(_parsed, path, _read_pack, "cannot use")
    if isinstance(pack, ValueError):
        return _broken(Guide, pack, name, path, True)
    text = path.with_name("guide.md")
    body = _held(_parsed, text, str, "cannot read integration")
    grants = {key: _held(_read_tool_grants, pack, key, f"integration '{name}'")
              for key in ("tool_grants", "ask_grants", "deny_grants")}
    grants["tool_grants"] = [*_granted(name, pack.get("server", {})), *grants["tool_grants"]]
    return Guide(
        name, path, True,
        head=pack,
        item=body if isinstance(body, ValueError) else library_item(text, pack, body),
        keys=_contract(pack.get("keys", {})),
        **grants,
        requires=requires_in(pack),
    )


def _contract(keys: dict) -> dict:
    """Each key without how it is tested, and its level by the name a fleet's own file has for it."""
    return {key: {"default_tier" if field == "level" else field: value
                  for field, value in held.items() if field not in _TESTED} for key, held in keys.items()}


def _granted(name: str, server: dict) -> list[str]:
    """What a bot may use without asking, by the server's own lists. A deprecated server's tools are left
    out: only a bot that lists that server has them."""
    tools = server.get("tools", {})
    if "deprecated" in server:
        return []
    return [f"mcp__{name}__*"] if tools.get("all") else [f"mcp__{name}__{tool}" for tool in tools.get("read_only", [])]


# ----------------------------------------------------------------------
# A fleet's own files
# ----------------------------------------------------------------------


def _own_file(paths: Paths, kind: str, name: str) -> Path | None:
    if ".." in name:
        raise ValueError(f"path traversal in library file name: {name!r}")
    path = paths.overlay_library / kind / name
    return path if path.is_file() else None


def _all_own(paths: Paths, kind: str, pattern: str, read) -> list:
    library = paths.overlay_library / kind
    return [read(path.relative_to(library).with_suffix("").as_posix(), path) for path in sorted(library.glob(pattern))
            if not path.stem.lower().startswith("readme")]


def _server(name: str, path: Path) -> Server:
    try:
        document = _parsed(path, json.loads, "invalid JSON in MCP fragment")
        if not isinstance(document, dict):
            raise ValueError(f"MCP fragment {path} is not a mapping")
    except ValueError as exc:
        return _broken(Server, exc, name, path, False)
    contract = _held(_mapping, document, "_permissions_contract", path)
    usable = isinstance(contract, dict)
    note = document.get("_deprecated")
    return Server(
        name, path, False,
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


def _guide(name: str, path: Path) -> Guide:
    try:
        head, body = _parsed(path, parse_frontmatter, "cannot read integration")
    except ValueError as exc:
        # One that can't be opened grants and requires nothing: `config validate` goes on and reports it.
        rules = [[], [], [], {}] if isinstance(exc.__cause__, OSError) else [exc] * 4
        return Guide(name, path, False, exc, exc, exc, *rules)
    return Guide(
        name, path, False,
        head=head,
        item=library_item(path, head, body),
        keys=_held(_mapping, head, "env_contract", path),
        **{key: _held(_read_tool_grants, head, key, f"integration '{name}'")
           for key in ("tool_grants", "ask_grants", "deny_grants")},
        requires=requires_in(head),
    )


# ----------------------------------------------------------------------


def _broken(kind, exc: ValueError, *found):
    """A server or a guide whose file can't be used: every field but ``found`` holds why."""
    return kind(*found, *[exc] * (len(fields(kind)) - len(found)))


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


#: Each file's text when it was last parsed, and what that gave.
_PARSED: dict[Path, tuple[str, object]] = {}


def _parsed(path: Path, parse, failed: str):
    """What ``parse`` makes of a file, which is parsed again only once its text has changed. The answer is
    a copy, so nothing a caller does to it reaches the next caller."""
    try:
        text = path.read_text()
        if path not in _PARSED or _PARSED[path][0] != text:
            _PARSED[path] = (text, parse(text))
        return copy.deepcopy(_PARSED[path][1])
    except (OSError, ValueError) as exc:  # what is not JSON, or not UTF-8, is a ValueError
        raise ValueError(f"{failed} {path}: {exc}") from exc
