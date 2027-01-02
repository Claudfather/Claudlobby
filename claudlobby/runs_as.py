"""Which account a computer's bots run in, as a card says it.

A bot's service runs in the account that the installation lives in, and so does the guide that makes a card. So what
this process sees of its own account is what the bots have: its name, whether it is in a group that may act as
administrator, and then whether it does so without a password. None of that needs root.

That an account has no administrator rule at all can't be seen without root, so nothing here says it, and no note
proves it either. The root step of the website's setup looked once, for the account that it makes for bots: it made
sure it is in no group but its own, and found no line in `/etc/sudoers` or `/etc/sudoers.d` that names it. A rule
that reaches the account another
way (for everybody, by its number, through an alias), or one written later, doesn't show in that look. The step notes
what it prepared in a file of its own that everybody can read. ``team_account`` is true only by that note: the name
alone proves nothing, since anybody can call an account so.
"""
from __future__ import annotations

import grp
import json
import os
from pathlib import Path
import pwd
import re
import stat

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
_SAYS = {"free": ", which has administrator rights without a password",
         "password": ", which has administrator rights behind its password", "not_seen": ""}
#: A name that a card shows as it is. Any other (a directory service's, with ``@``, a backslash or a space, or a longer
#: one) is never cut or rewritten: the card names that account by its number.
_NAME = re.compile(r"[A-Za-z0-9._-]{1,32}")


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
    from .owner_address import looks_for_no_password
    return looks_for_no_password()


def _administrator(name: str, gid: int) -> str:
    """``not_seen`` unless this account is in a group that may act as administrator; then ``free`` when ``sudo`` runs a
    command for it without a password, else ``password``.

    ``sudo`` is asked only for such an account. A try by any other is refused, and stands in the computer's security log
    (on some computers in a mail to root) as that account's attempt to become administrator: one for every card. So
    rights that a rule gives an account by its name alone read ``not_seen``, which claims nothing."""
    try:
        numbers = os.getgrouplist(name, gid)
    except (KeyError, OSError):
        return "not_seen"
    groups = set()
    for number in numbers:
        try:
            groups.add(grp.getgrgid(number).gr_name)
        except KeyError:  # a group without a name hides none of the others
            continue
    if not groups & ADMINISTRATOR_GROUPS:
        return "not_seen"
    return "free" if _without_password() else "password"


def facts() -> dict:
    """What a card says of the account the bots run in, always these three: ``account``, its name, or None where a card
    doesn't show the name as it is (``_NAME``) or the computer has none for it; ``team_account``, whether the root step
    of the website's setup notes it as the bots' own, and then the name is ``TEAM_ACCOUNT``; ``administrator``, ``free``,
    ``password`` or ``not_seen``."""
    uid = os.getuid()
    try:
        account = pwd.getpwuid(uid)
    except KeyError:  # an account without a name, as some containers run: the computer can name no group of it either
        return {"account": None, "team_account": False, "administrator": "not_seen"}
    name = account.pw_name
    return {"account": name if _NAME.fullmatch(name) else None, "team_account": _noted(uid, name, account.pw_dir),
            "administrator": _administrator(name, account.pw_gid)}


def sentence(known: dict) -> str:
    """The first thing a card says a team can do, true on every computer. An account whose name a card doesn't show is
    named by its number."""
    who = known["account"] or f"account number {os.getuid()}"
    return f"Run commands on this computer as {who}{_SAYS[known['administrator']]}."
