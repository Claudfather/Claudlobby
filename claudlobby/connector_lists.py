"""The settings file of a team from before ``connectors:``, rewritten in its own text (#2156).

``mcp:`` and ``integrations:``, under ``defaults:`` or on a bot, become the one list ``connectors:``. Every comment stays
word for word, and everything else in the file keeps its bytes and its order. ``with_logins`` then puts a ``github`` line
into the list of a bot (#3402). A file that can't be rewritten this way raises ``CannotRewrite`` with the reason and stays
as it is: the older settings go on being read.

This module only knows the text. ``connector_conversion`` says when an update does it, and proves what the bots get.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Callable, NamedTuple

import yaml

from .config import _connectors_of

OLD = ("mcp", "integrations")
_NULL = "tag:yaml.org,2002:null"
_TEXT = "tag:yaml.org,2002:str"


class CannotRewrite(ValueError):
    """This file can't be changed in its own text. The message is for the person whose file it is."""


class _Item(NamedTuple):
    node: yaml.Node
    value: object  # as the new list has it
    text: str | None  # what stands in the node's place, or None for a line that goes away


class _List(NamedTuple):
    key: yaml.Node
    node: yaml.Node
    items: list[_Item]

    @property
    def block(self) -> bool:
        return isinstance(self.node, yaml.SequenceNode) and not self.node.flow_style and bool(self.items)


def _child(node, name):
    found = [value for key, value in node.value if key.value == name] if isinstance(node, yaml.MappingNode) else []
    return found[0] if len(found) == 1 else None


def _line(text, index):
    return text.rfind("\n", 0, index) + 1


def _after(text, index):
    """The start of the line after ``index``, or the end of the text."""
    if index and text[index - 1] == "\n":
        return index
    newline = text.find("\n", index)
    return len(text) if newline < 0 else newline + 1


def _end(node):
    """Where a node's last text ends. A block's own end lies past the comments after it."""
    while isinstance(node, yaml.CollectionNode) and node.value and not node.flow_style:
        node = node.value[-1][1] if isinstance(node, yaml.MappingNode) else node.value[-1]
    return node.end_mark.index


def comments(text) -> list[tuple[int, str]]:
    """Every comment in the text, with where it starts. The parser drops them, so they are what stands between its
    scalars after a blank and a ``#``."""
    found, at = [], 0
    spans = [(token.start_mark.index, token.end_mark.index) for token in yaml.scan(text, Loader=yaml.SafeLoader)
             if isinstance(token, yaml.ScalarToken)]
    for start, end in [*spans, (len(text), len(text))]:
        found += [(at + match.start(), match[0].rstrip()) for match in re.finditer(r"(?<!\S)#[^\n]*", text[at:start])]
        at = end
    return found


def _wrong(node):
    return CannotRewrite(f"line {node.start_mark.line + 1} has an entry that `connectors:` has no form for")


def _instances(node) -> list[str]:
    """The accounts in ``{instances: [work]}`` of an old entry, which has no other field that counts."""
    named = _child(node, "instances")
    if (len(node.value) != 1 or not isinstance(named, yaml.SequenceNode)
            or not all(isinstance(one, yaml.ScalarNode) and one.tag == _TEXT and one.value.strip() for one in named.value)):
        raise _wrong(node)
    return [one.value for one in named.value]


def _servers(node, text) -> list[_Item]:
    """The entries of ``mcp:``. The new list has the same form for each, so their text stays."""
    if not isinstance(node, yaml.SequenceNode):
        return _word(node, lambda name: (name, name))
    items = []
    for one in node.value:
        shown = text[one.start_mark.index:_end(one)]
        if isinstance(one, yaml.ScalarNode) and one.tag == _NULL:
            items.append(_Item(one, None, None))  # a dash with nothing after it: read as nothing
        elif isinstance(one, yaml.ScalarNode) and one.tag == _TEXT and one.value.strip():
            items.append(_Item(one, one.value, shown))
        elif isinstance(one, yaml.MappingNode) and len(one.value) == 1 and one.value[0][0].tag == _TEXT:
            (name, more), = one.value
            if isinstance(more, yaml.ScalarNode) and more.tag == _NULL:
                items.append(_Item(one, {name.value: None}, shown))
            elif isinstance(more, yaml.MappingNode):
                items.append(_Item(one, {name.value: {"instances": _instances(more)}}, shown))
            else:
                raise _wrong(one)
        else:
            raise _wrong(one)
    return items


def _guides(node, text, has_server, given, listed) -> list[_Item]:
    """The entries of ``integrations:``. A name whose server is ``given`` with the team's list, or that has none, needs
    no more than itself. One that is ``listed`` for its server beside it says nothing more. Any other is a guide alone."""
    def entry(name, shown, block):
        if name in given or not has_server(name):
            return name, shown
        value = {name: {"server": False}}
        return value, f"{shown}: {{server: false}}" if block else f"{{{shown}: {{server: false}}}}"

    if not isinstance(node, yaml.SequenceNode):
        return _word(node, lambda name: entry(name, name, False))
    items = []
    for one in node.value:
        if not isinstance(one, yaml.ScalarNode) or one.tag not in (_TEXT, _NULL) or one.tag == _TEXT and not one.value.strip():
            raise _wrong(one)
        if one.tag == _NULL:
            items.append(_Item(one, None, None))
        elif one.value in listed:
            items.append(_Item(one, one.value, None))
        else:
            items.append(_Item(one, *entry(one.value, text[one.start_mark.index:one.end_mark.index], not node.flow_style)))
    return items


def _word(node, entry) -> list[_Item]:
    """A key with nothing after it, or one plain word in place of a list. The old reader took that word letter by letter,
    so the list with the word in it can give a bot more: whoever compares the bots finds out."""
    if not isinstance(node, yaml.ScalarNode) or node.style in ("|", ">"):
        raise _wrong(node)
    if node.tag == _NULL:
        return []
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", node.value) or node.tag != _TEXT:
        raise _wrong(node)
    return [_Item(node, *entry(node.value))]


class _Edits:
    """Replacements in one text, each with its place in the original. The same one twice, as an alias gives it, is one."""

    def __init__(self, text):
        self.text, self.all = text, set()

    def put(self, start, end, new):
        self.all.add((start, end, new))

    def applied(self, start=0, end=None) -> str:
        """The part of the text from ``start`` to ``end`` with the edits that lie in it."""
        end = len(self.text) if end is None else end
        out, at = [], start
        for first, last, new in sorted(one for one in self.all if start <= one[0] and one[1] <= end):
            if first < at:
                raise CannotRewrite("its lists stand in a place that two bots share")
            out += [self.text[at:first], new]
            at = last
        return "".join([*out, self.text[at:end]])


def _write_items(edits, one, more=()):
    """The entries of a list in its own place, with the texts ``more`` after them."""
    text, node = edits.text, one.node
    if one.block:
        for item in one.items:
            if item.text is None:
                # Its whole line goes, but for a comment.
                start, end = _line(text, item.node.start_mark.index), _after(text, _end(item.node))
                kept = [said for _, said in comments(text[start:end])]
                pad = " " * node.start_mark.column
                edits.put(start, end, "".join(f"{pad}{said}{_newline(text)}" for said in kept))
            else:
                edits.put(item.node.start_mark.index, _end(item.node), item.text)
        return
    texts = [*(item.text for item in one.items if item.text is not None), *more]
    start, end = node.start_mark.index, node.end_mark.index
    if isinstance(node, yaml.SequenceNode) and texts == [text[item.node.start_mark.index:_end(item.node)] for item in one.items]:
        return
    if isinstance(node, yaml.SequenceNode) and comments(text[start:end]):
        if any(item.text is None for item in one.items) or not one.items:
            raise CannotRewrite(f"line {node.start_mark.line + 1} has a comment inside a list in brackets")
        for item in one.items:
            edits.put(item.node.start_mark.index, _end(item.node), item.text)
        edits.put(_end(one.items[-1].node), _end(one.items[-1].node), "".join(f", {said}" for said in more))
    elif isinstance(node, yaml.SequenceNode) or texts:
        space = "" if start and text[start - 1] in " \t\n" else " "
        edits.put(start, end, f"{space}[{', '.join(texts)}]")


def _newline(text):
    return "\r\n" if "\r\n" in text else "\n"


def _put_lines(edits, at, pad, lines):
    """``lines`` as lines of their own, from the start of the line at ``at`` or the end of the text."""
    newline = _newline(edits.text)
    edits.put(at, at, ("" if edits.text[:at].endswith("\n") or not lines else newline)
              + "".join(f"{pad}{one}{newline}" for one in lines))


def _merge(edits, holder, first, second):
    """Two lists of one holder become one. The entries stay where they stand when nothing but blanks and comments lies
    between the two, and move to the end of the other list otherwise."""
    text = edits.text
    if holder.flow_style:
        _write_items(edits, first, [item.text for item in second.items if item.text is not None])
        edits.put(first.key.start_mark.index, first.key.end_mark.index, "connectors")
        before = [value for _, value in holder.value]
        before = before[before.index(second.node) - 1]
        edits.put(_end(before), _end(second.node), "")
        return
    # The one that stays keeps its form. A list in brackets goes into one with a line each, never the other way.
    stays, goes = (second, first) if second.block and not first.block or second.items and not first.items else (first, second)
    begin, end = _line(text, goes.key.start_mark.index), _after(text, _end(goes.node))
    if text[begin:goes.key.start_mark.index].strip():
        raise CannotRewrite(f"line {goes.key.start_mark.line + 1} has more than one thing on it")
    pad, newline = " " * goes.key.start_mark.column, _newline(text)
    edits.put(stays.key.start_mark.index, stays.key.end_mark.index, "connectors")
    if goes.block and stays.block:
        body = _after(text, goes.key.end_mark.index)
        inner, shift = " " * stays.node.start_mark.column, stays.node.start_mark.column - goes.node.start_mark.column
        said = "".join(f"{inner}{one}{newline}" for _, one in comments(text[begin:body]))
        _write_items(edits, stays)
        moved = _Edits(text)
        _write_items(moved, goes)
        lines = "".join(_shifted(line, shift) for line in moved.applied(body, end).splitlines(keepends=True))
        at = _after(text, _end(stays.node))
        if stays is first and all(not line.strip() or line.lstrip().startswith("#") for line in text[at:begin].splitlines()):
            edits.put(begin, end, said + lines)
            return
        # The comment lines right above the key speak of its list, so they go with it.
        while begin and text[_line(text, begin - 1):begin].lstrip().startswith("#"):
            begin, below = _line(text, begin - 1), begin
            said = f"{inner}{text[begin:below].strip()}{newline}{said}"
        edits.put(begin, end, "")
        lines = said + lines
        lines += "" if not lines or lines.endswith("\n") else newline
        edits.put(at, at, ("" if text[:at].endswith("\n") else newline) + lines)
        return
    kept = [one for _, one in comments(text[begin:end])]
    added = [item.text for item in goes.items if item.text is not None]
    if stays.block:
        at, inner = _after(text, _end(stays.node)), " " * stays.node.start_mark.column
        _write_items(edits, stays)
        _put_lines(edits, at, inner, [*kept, *(f"- {one}" for one in added)] if added else [])
        kept = [] if added else kept
    else:
        _write_items(edits, stays, added)
    edits.put(begin, end, "".join(f"{pad}{one}{newline}" for one in kept))


def _shifted(line, by):
    if by >= 0 or not line.strip():
        return " " * by + line if line.strip() else line
    return line[min(-by, len(line) - len(line.lstrip(" "))):]


def rewritten(content: bytes, has_server: Callable[[str], bool]) -> bytes | None:
    """The file with one list in place of the two, or None when neither is in it.

    ``has_server(name)`` tells whether a service has a server, for the team of this file. ``mcp: [x]`` becomes
    ``connectors: [x]``, and ``integrations: [x]`` a plain ``x`` or ``x: {server: false}``. The result is proved: read as
    YAML it has these entries and everything else as it was, and it has every comment."""
    try:
        text = content.decode()
        root, fleet = _child(yaml.compose(text, Loader=yaml.SafeLoader), "fleet"), yaml.safe_load(text)["fleet"]
        if not any(set(OLD) & set(one or ()) for one in (fleet.get("defaults"), *(fleet.get("bots") or {}).values())):
            return None  # wherever else in the file its bots stand
        defaults, bots = _child(root, "defaults"), _child(root, "bots")
        holders = [("defaults", defaults, fleet.get("defaults")), *(
            (key.value, bot, fleet["bots"][key.value]) for key, bot in (bots.value if fleet.get("bots") else ()))]
        edits, wanted, given = _Edits(text), {}, set()
        for name, holder, read in holders:
            if not isinstance(read, dict):
                continue
            if "connectors" in read:  # With both, the old lists are empty: anything else is refused where it is read.
                if holder is defaults:
                    given = {entry.name for entry in _connectors_of(read, where="`defaults:`") if entry.server}
                continue
            nodes = {key.value: (key, value) for key, value in holder.value if key.value in OLD}
            if nodes.keys() != read.keys() & set(OLD):
                raise CannotRewrite(f"`{name}:` takes a list from another place of the file")
            if not nodes:
                continue
            servers = _servers(nodes["mcp"][1], text) if "mcp" in nodes else []
            listed = {item.value if isinstance(item.value, str) else next(iter(item.value))
                      for item in servers if item.text is not None}
            lists = {"mcp": servers, "integrations": _guides(nodes["integrations"][1], text, has_server, given, listed)
                     if "integrations" in nodes else []}
            if name == "defaults" and holder is defaults:
                given = listed
            found = sorted((_List(*nodes[key], lists[key]) for key in nodes), key=lambda one: one.key.start_mark.index)
            if len(found) == 1:
                edits.put(found[0].key.start_mark.index, found[0].key.end_mark.index, "connectors")
                _write_items(edits, found[0])
            else:
                _merge(edits, holder, *found)
            wanted[name, holder is defaults] = Counter(
                yaml.safe_dump(item.value) for item in [*lists["mcp"], *lists["integrations"]] if item.text is not None)
        if not wanted:
            return None
        result = edits.applied()
        if (_rest(text) == _rest(result) and _listed(result, wanted)
                and Counter(said for _, said in comments(text)) == Counter(said for _, said in comments(result))):
            return result.encode()
    except CannotRewrite:
        raise
    except (yaml.YAMLError, KeyError, IndexError, TypeError, AttributeError, ValueError, RecursionError):
        pass
    raise CannotRewrite("its lists are written in a way that an update can't change in place")


def _rest(text):
    """The document without the lists of connectors."""
    def without(holder):
        return ({key: value for key, value in holder.items() if key not in (*OLD, "connectors")}
                if isinstance(holder, dict) else holder)
    document = dict(yaml.safe_load(text))
    fleet = document["fleet"] = dict(document["fleet"])
    if "defaults" in fleet:
        fleet["defaults"] = without(fleet["defaults"])
    if "bots" in fleet:
        fleet["bots"] = {name: without(bot) for name, bot in fleet["bots"].items()}
    return document, list(document), list(fleet), list(fleet.get("bots") or ())


def _listed(text, wanted):
    """Whether each holder now lists exactly the entries that its two lists had."""
    fleet = yaml.safe_load(text)["fleet"]
    for (name, is_defaults), entries in wanted.items():
        holder = fleet["defaults"] if is_defaults else fleet["bots"][name]
        if set(OLD) & set(holder) or Counter(yaml.safe_dump(one) for one in holder["connectors"] or []) != entries:
            return False
    return True


def with_logins(content: bytes, lines: dict[str, dict]) -> bytes:
    """The file with each bot's ``github`` entry from ``lines``, such as ``{"login": "computer"}``. It takes the place of the
    one that the bot has, and else stands at the end of its ``connectors:``. No bot has either older list by now.

    The result is proved, as that of ``rewritten`` is."""
    try:
        text = content.decode()
        bots, before = _child(_child(yaml.compose(text, Loader=yaml.SafeLoader), "fleet"), "bots"), _by_holder(text)
        nodes, edits, wanted = {key.value: bot for key, bot in bots.value}, _Edits(text), dict(before)
        for name, line in lines.items():
            bot, own = nodes[name], before["bots", name]
            found = [_List(*pair, []) for pair in bot.value if pair[0].value == "connectors"]
            if len(found) != ("connectors" in own):
                raise CannotRewrite(f"`{name}:` takes a list from another place of the file")
            listed = own.get("connectors") or []
            at = next((number for number, one in enumerate(listed) if _service(one) == "github"), len(listed))
            wanted["bots", name] = {**own, "connectors": [
                *listed[:at], {"github": line}, *(one for one in listed[at:] if _service(one) != "github")]}
            _put_login(edits, bot, found[0] if found else None, listed, at,
                       "github: " + yaml.safe_dump(line, default_flow_style=True, sort_keys=False, width=1000).strip())
        result = edits.applied()
        if (_rest(text) == _rest(result) and _by_holder(result) == wanted
                and Counter(said for _, said in comments(text)) == Counter(said for _, said in comments(result))):
            return result.encode()
    except CannotRewrite:
        raise
    except (yaml.YAMLError, KeyError, IndexError, TypeError, AttributeError, ValueError, RecursionError):
        pass
    raise CannotRewrite("its bots are written in a way that an update can't change in place")


def _put_login(edits, bot, listed, entries, at, line):
    """``line`` as entry number ``at`` of the bot's list, which has the ``entries``. Without a list the bot gets one."""
    text = edits.text
    if listed is None:
        key, last = bot.value[-1]
        end = _end(last) if last.start_mark.index > key.start_mark.index else key.end_mark.index  # an alias stands elsewhere
        if bot.flow_style:
            edits.put(end, end, f", connectors: [{{{line}}}]")
        else:
            pad = " " * bot.value[0][0].start_mark.column
            _put_lines(edits, _after(text, end), pad, ["connectors:", f"  - {line}"])
        return
    nodes = listed.node.value if isinstance(listed.node, yaml.SequenceNode) else []
    block = bool(nodes) and not listed.node.flow_style
    items = []
    for number, (node, one) in enumerate(zip(nodes, entries, strict=True)):
        said = text[node.start_mark.index:_end(node)]
        if _service(one) == "github":
            said = (line if block else f"{{{line}}}") if number == at else None
        items.append(_Item(node, one, said))
    new = at == len(entries)
    _write_items(edits, listed._replace(items=items), [f"{{{line}}}"] if new else [])
    if new and block:
        _put_lines(edits, _after(text, _end(listed.node)), " " * listed.node.start_mark.column, [f"- {line}"])


def _service(entry):
    return next(iter(entry), None) if isinstance(entry, dict) else entry


def _by_holder(text):
    """What ``defaults:`` and each bot list."""
    fleet = yaml.safe_load(text)["fleet"]
    holders = {("defaults", ""): fleet.get("defaults"), **{("bots", name): bot for name, bot in fleet["bots"].items()}}
    return {name: {key: holder[key] for key in (*OLD, "connectors") if key in holder} if isinstance(holder, dict) else {}
            for name, holder in holders.items()}
