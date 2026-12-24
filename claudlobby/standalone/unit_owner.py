"""Read a bot unit's WorkingDirectory without executing its contents.

Exit 0 for the expected directory, 1 for a different owner, 2 for a valid
service without WorkingDirectory, and 3 when ownership cannot be established.
Only the compositor's directory forms are read;
unsupported syntax must preserve an installed unit, never authorize removal.
"""

from __future__ import annotations

import plistlib
from enum import IntEnum
from pathlib import Path


class Ownership(IntEnum):
    OWNED = 0
    FOREIGN = 1
    NO_DIRECTORY = 2
    UNKNOWN = 3


class _UniqueKeys(dict):
    def __setitem__(self, key, value):
        if key in self:
            raise ValueError("duplicate plist key")
        super().__setitem__(key, value)


class _NoWorkingDirectory(ValueError):
    """A valid systemd service with no directory cannot name a bot owner."""


def _logical_lines(text: str):
    """Yield (line, continued) as systemd joins backslash continuations.

    A comment or blank line inside a continuation is version-dependent in
    systemd, and a file ending mid-continuation is malformed: both refuse.
    """
    pending = None
    for raw in text.splitlines():
        line = raw.strip()
        if pending is not None and (not line or line.startswith(("#", ";"))):
            raise ValueError("comment or blank line inside a continuation")
        if not line or line.startswith(("#", ";")):
            continue
        if line.endswith("\\\\"):
            raise ValueError("escaped trailing backslash")  # not guessed
        if line.endswith("\\"):
            pending = (pending or "") + line[:-1] + " "
            continue
        if pending is not None:
            yield pending + line, True
            pending = None
        else:
            yield line, False
    if pending is not None:
        raise ValueError("unterminated continuation")


def _systemd_directory(text: str) -> str:
    section = ""
    services = 0
    directories = []
    for line, continued in _logical_lines(text):
        if line.startswith("["):
            if not line.endswith("]"):
                raise ValueError("malformed section")
            section = line
            if section == "[Service]":
                services += 1
            continue
        if section == "[Service]" and line.startswith("WorkingDirectory"):
            if continued or not line.startswith("WorkingDirectory="):
                # The renderer never continues this line; do not guess the
                # joined value an ownership decision would depend on.
                raise ValueError("unsupported WorkingDirectory directive")
            directories.append(line.split("=", 1)[1].strip())
    if services == 1 and not directories:
        raise _NoWorkingDirectory
    if services != 1 or len(directories) != 1:
        raise ValueError("missing or ambiguous WorkingDirectory")
    value = directories[0]
    # The renderer emits a raw absolute path. Do not guess at systemd quoting,
    # escapes, specifiers or continuation syntax; those need an operator.
    if any(char in value for char in "\\\"'%"):
        raise ValueError("unsupported WorkingDirectory syntax")
    return value


def _canonical_directory(value: str) -> Path:
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        raise ValueError("invalid working directory")
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("working directory is not absolute")
    return path.resolve()


def read_owner(unit_file: str, expected_bot_dir: str) -> Ownership:
    try:
        unit = Path(unit_file)
        return owner_status(unit, unit.read_bytes(), expected_bot_dir)
    except Exception:
        return Ownership.UNKNOWN


def owner_status(unit: Path, data: bytes, expected_bot_dir: str) -> Ownership:
    """Use the same ownership rules for a bounded inventory snapshot."""
    try:
        if unit.suffix == ".plist":
            content = plistlib.loads(data, dict_type=_UniqueKeys)
            if not isinstance(content, dict):
                return Ownership.UNKNOWN
            directory = content.get("WorkingDirectory")
        elif unit.suffix == ".service":
            directory = _systemd_directory(data.decode("utf-8"))
        else:
            return Ownership.UNKNOWN
        return (Ownership.OWNED if _canonical_directory(directory) == _canonical_directory(expected_bot_dir)
                else Ownership.FOREIGN)
    except _NoWorkingDirectory:
        return Ownership.NO_DIRECTORY
    except Exception:
        # Any failed read/parse is unknown. In particular, plist parsers can
        # raise different exception classes for malformed XML and binary data.
        return Ownership.UNKNOWN
