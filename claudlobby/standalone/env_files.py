"""The four .env levels and the literal assignments a start can take from each."""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple


class EnvTier(NamedTuple):
    tier: str
    path: Path | None
    state: str

    @property
    def exists(self) -> bool:
        return self.state == "present"

    @property
    def applies(self) -> bool:
        """A selected folder without a file is absent. An unselected folder doesn't apply."""
        return self.state != "unresolved"


def tier_rows(home: Path | None, root: Path | None, fleet_dir: Path | None, bot_dir: Path | None) -> list[EnvTier]:
    """Least specific first. The caller supplies the selected folders, including a nested or external fleet."""
    rows = []
    for tier, folder in (("host", home), ("root", root), ("fleet", fleet_dir), ("bot", bot_dir)):
        if folder is None:
            rows.append(EnvTier(tier, None, "unresolved"))
        else:
            path = folder / ".env"
            rows.append(EnvTier(tier, path, "present" if path.is_file() else "absent"))
    return rows


_ASSIGNMENT = re.compile(r"(?:export[ \t]+)?([A-Za-z_][A-Za-z_0-9]*)=")
# Each part consumes at least one character. Adjacent quotes include the apostrophe
# spelling shlex.quote writes. Inside double quotes only shell escapes are removed.
_PART = re.compile(r"""'([^']*)'|"((?:[^"$`\\!]|\\["$`\\])*)"|([A-Za-z0-9_./,:@%+=-]+)""")
_END = re.compile(r"[ \t]+(?:#.*)?")
_BAD_BYTE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f\udc80-\udcff]")


def _literal(value: str) -> str | None:
    """The literal value, including an empty assignment. None means a shell could read it differently."""
    parts = []
    at = 0
    while part := _PART.match(value, at):
        single, double, plain = part.groups()
        if plain is not None:
            if (at == 0 and plain.startswith("=")) or ":=" in plain:
                return None  # zsh may substitute the path of a program
            parts.append(plain)
        elif single is not None:
            parts.append(single)
        else:
            parts.append(re.sub(r"\\(.)", r"\1", double))
        at = part.end()
    if at != len(value) and not _END.fullmatch(value, at):
        return None
    return "".join(parts)


def parse(text: str, *, skipped: list[int] | None = None, keep_unresolved: bool = False) -> dict[str, str]:
    """Read independent lines as data. The last assignment wins, even when it is empty.

    A start skips unsupported lines. Existing key diagnostics also need to see
    that a name has an assignment only a shell could resolve, so an upstream
    key is never sent in its place. They request that spelling as inert text.
    """
    out: dict[str, str] = {}
    for row, raw in enumerate(text.split("\n"), 1):
        line = raw.lstrip(" \t")
        if not line or line.startswith("#"):
            continue
        if (match := _ASSIGNMENT.match(line)) and not _BAD_BYTE.search(line):
            value = _literal(line[match.end():])
            if value is not None:
                out[match[1]] = value
                continue
        if skipped is not None:
            skipped.append(row)
        if keep_unresolved and "\x00" not in line:
            name, sign, value = line.partition("=")
            name = name.removeprefix("export ").strip()
            if sign and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
                value = value.strip()
                if len(value) >= 2 and value[0] in "'\"" and value[0] == value[-1]:
                    value = value[1:-1]
                out[name] = value
    return out


def read(path: Path, *, skipped: list[int] | None = None) -> dict[str, str]:
    """Leave even a non-UTF-8 row out by number alone. A failed file read still raises."""
    if not path.is_file():
        return {}
    return parse(path.read_bytes().decode("utf-8", "surrogateescape"), skipped=skipped)
