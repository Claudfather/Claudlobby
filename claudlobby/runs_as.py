"""Which account a computer's bots run in, as a card says it.

A bot's service runs in the account that the installation lives in, and so does the guide that makes a card. So what
this process sees of its own account is what the bots have: its name, whether it acts as administrator without a
password, and whether it is in a group that may with one. None of that needs root.

That an account has no administrator rule at all can't be seen without root, so nothing here says it. The root step
of the website's setup checked it once for the account that it makes for bots, and notes what it prepared in a file
of its own that everybody can read. ``team_account`` is true only by that note: the name alone proves nothing, since
anybody can call an account so.
"""
from __future__ import annotations

import grp
import json
import os
from pathlib import Path
import pwd
import stat
import subprocess

#: The account that the website's setup makes for bots (``TEAM`` in preinstall/linux_system_payload.py).
TEAM_ACCOUNT = "claudlobby"
#: Where the root step notes what it prepared, one file for each account's number (``SETTLED`` there).
SETTLED = Path("/var/lib/claudlobby-browser-system-settled")
#: Who owns that folder, every folder above it and each note in it.
_ROOT = 0
#: The topmost folder that has to be root's own: the computer's.
_TOP = Path("/")
_NOTE_BYTES = 4096
#: The groups whose members may act as administrator with their own password.
ADMINISTRATOR_GROUPS = frozenset(("sudo", "admin", "wheel"))
#: What a card's first line adds about administrator rights. Nothing where none were seen: that proves no absence.
_SAYS = {"free": ", with administrator rights", "password": ", which has administrator rights behind its password",
         "not_seen": ""}


def _noted(uid: int, name: str, home: str) -> bool:
    """Whether the root step's own note says that it prepared this account, by name, number and home, as the bots' own.
    Only a plain file of root's under folders that nobody else can write counts. Anything else is no note."""
    path = SETTLED / f"{uid}.json"
    try:
        for parent in (folder for folder in path.parents if folder == _TOP or _TOP in folder.parents):
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != _ROOT or info.st_mode & 0o022:
                return False
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != _ROOT or info.st_nlink != 1 or info.st_mode & 0o022
                    or info.st_size > _NOTE_BYTES):
                return False
            raw = os.read(fd, _NOTE_BYTES + 1)
        finally:
            os.close(fd)
        note = json.loads(raw)
    except (OSError, ValueError, UnicodeError, RecursionError):
        return False
    return (isinstance(note, dict) and type(note.get("schema_version")) is int and note["schema_version"] == 1
            and note.get("kind") == "system" and note.get("account") == name == TEAM_ACCOUNT
            and type(note.get("uid")) is int and note["uid"] == uid and note.get("home") == home)


def _without_password() -> bool:
    """Whether ``sudo`` runs a command for this account without asking. It never asks here, and waits for nobody."""
    from .owner_address import SUDO, TRUE
    try:
        return subprocess.run((SUDO, "-n", "-k", TRUE), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, cwd="/", env={"PATH": "/usr/bin:/bin"}, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):  # no `sudo` here, or one that doesn't answer: none without a password
        return False


def _administrator(name: str, gid: int, *, ask: bool) -> str:
    """``free`` when this account acts as administrator without a password, ``password`` when it is in a group that may
    with one, else ``not_seen``. ``ask``: whether to try ``sudo``, which writes a refused try into the computer's log."""
    if ask and _without_password():
        return "free"
    try:
        groups = {grp.getgrgid(number).gr_name for number in os.getgrouplist(name, gid)}
    except (KeyError, OSError):
        return "not_seen"
    return "password" if groups & ADMINISTRATOR_GROUPS else "not_seen"


def facts() -> dict:
    """What a card says of the account the bots run in: ``account``, its name; ``team_account``, whether the root step of
    the website's setup notes it as the bots' own; ``administrator``, ``free``, ``password`` or ``not_seen``.

    ``sudo`` is not tried for an account that the root step notes: it found no administrator rule for it, and each
    refused try would stand in the computer's log as an attempt by the bots' account."""
    account = pwd.getpwuid(os.getuid())
    team = _noted(account.pw_uid, account.pw_name, account.pw_dir)
    return {"account": account.pw_name, "team_account": team,
            "administrator": _administrator(account.pw_name, account.pw_gid, ask=not team)}


def sentence(known: dict) -> str:
    """The first thing a card says a team can do, true on every computer."""
    return f"Run commands on this computer as {known['account']}{_SAYS[known['administrator']]}."
