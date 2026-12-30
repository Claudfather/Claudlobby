"""Whether an update to the installed version would change anything on this computer.

``host update apply`` without a commit asks this before it prepares an update, because an update stops every bot. The
files come first, then the bots, and the first difference ends the look.

A bot reads its ``.env`` files, its keys and its settings only when it starts. One that started before such a file last
changed still works with the old one. The times of the files tell that, so no key is compared here. A file that was
deleted leaves no time, so that alone is not seen, nor is a Telegram channel's token file put there with an old time.

What cannot be seen or read counts as a difference, and so does a start later than now, after a clock ran backwards. The
update then goes on, as one with a commit always does.
"""

from __future__ import annotations

import errno
import os
import stat
import subprocess
from functools import cache
from pathlib import Path
from time import monotonic, time

from . import dotenv, env_tiers
from .composer import account_settings_path
from .config import load_all_host_jobs, telegram_handle
from .config_install import change_effect
from .connector_changes import _LOOK_S, _channel_file, _settings_files
from .directory import published_directory
from .directory_observations import observe_sessions
from .git_update import read_update
from .paths import managed_settings_path
from .published_state import _ALWAYS_DIFFER, ChangesNotLive, require_live
from .standalone.update_job import RESTART_NOTICE_JOB, restart_notice_on

#: What `start-bot.sh` writes into the bot's folder just before the session begins, which then reads its files anew.
#: Only a start writes it, and only after the session before is gone. A stop removes it.
_STAMP = ".tmux-env"

#: Seconds before that stamp that still count as after it. The script itself read the `.env` files a moment earlier,
#: and a line that was removed in between can live on in the session. Chosen, not measured.
_START_S = 60


def something_to_do(root) -> str | None:
    """What an update to the installed version would take in, as a sentence, or None when that is nothing."""
    directory = published_directory(root)
    return _files(directory) or _restart_notice(directory) or next((why for _bot, why in behind(directory)), None)


def _files(directory) -> str | None:
    """The first difference between the files here and those an update would write. Every team is rendered in memory."""
    try:
        live = require_live(directory.package, directory.snapshot)
    except ChangesNotLive as exc:
        if exc.names:
            one = len(exc.names) == 1
            return f"The team{'' if one else 's'} {', '.join(exc.names)} changed since the last update."
        return f"An update would write {exc.targets[0]} anew." if exc.targets else (
            "The files on this computer changed since the last update.")
    if live is None:
        return "No team is set up here, so there is nothing to compare."
    # That compared with what was published. A file changed by hand differs only from the disk.
    for target, change in sorted(live.render.changes.items()):
        if (target != live.render.effects["authored_edit"] and Path(target).name not in _ALWAYS_DIFFER
                and not change.after["kind"] == change.before["node"]["kind"] == "directory"
                and change_effect(change) != "unchanged"):
            return f"An update would write {target} anew."
    return None


def _restart_notice(directory) -> str | None:
    """Whether the end of an update would put the notice of a restart in or take it away. Its unit is in no file that
    an update renders, so the last update's record says what the setting was then, and whether that was done. A change
    that was refused did nothing about it, and doesn't say how the update before it left the job."""
    record = read_update(directory.package.installation) or {}
    acted = record.get("restart_notice")
    if acted is None:
        return None
    if acted["on"] != restart_notice_on(load_all_host_jobs()):
        return f"The setting of {RESTART_NOTICE_JOB} changed since the last update."
    if acted.get("job") in ("in place", "off") or record.get("mission_refused"):
        return None
    left_undone = f"put {RESTART_NOTICE_JOB} in" if acted["on"] else f"take {RESTART_NOTICE_JOB} away"
    return f"The last update could not {left_undone}."


def behind(directory):
    """Each running bot ("team/bot") that started before something it reads only at its start last changed, with a
    sentence that says so. One that can't be looked at counts as such a bot."""
    sessions = observe_sessions(directory, monotonic() + _LOOK_S)
    for context in directory.contexts:
        for name in sorted(context.fleet.bots):
            who, session = f"{context.fleet.name}/{name}", sessions[context.fleet.name, name][0]
            unseen = f"{who} could not be looked at."
            if session == "absent":
                continue
            folder = context.paths.bot_runtime(name)
            try:
                written = (folder / _STAMP).stat()
                began = min(written.st_mtime, written.st_ctime)
                read, token = _read_at_start(directory, context, name), _token_file(context, name)
                # The Telegram plugin sets the mode of its token file at every start, after the stamp, also when that
                # stays the same, and the system keeps that as a change. So only the time it carries counts.
                changes = [(path, _last_change(path, only_carried=path == token), _START_S)
                           for path in read if path is not None]
                # Only the session reads the settings, and an update writes its files before it starts a bot, so these
                # need no seconds in between.
                changes += [(path, _last_change(path), 0)
                            for path in [*_settings(context, name), *_written_for(directory.snapshot, folder)]]
            except (OSError, ValueError):
                yield who, unseen
                continue
            if session != "ready" or began > time() or None in read:
                yield who, unseen
                continue
            for path, changed, seconds in changes:
                if changed is not None and changed >= began - seconds:
                    yield who, f"{who} started before {path} last changed."
                    break


def _read_at_start(directory, context, name) -> list[Path | None]:
    """The files that one bot reads only when it starts, besides those an update writes. None stands for Claude Code
    when it is not found."""
    paths, bot = context.paths, context.fleet.bots[name]
    levels = env_tiers.read_tiers(paths, bot_name=name, fleet_name=context.fleet.name)
    for level in levels:
        if level.exists:
            dotenv.read(level.path)  # `cascade` leaves out one that cannot be read
    given = env_tiers.with_fleet_yaml(env_tiers.cascade(levels), name, bot, paths)

    def value(variable):
        return given[variable].value if variable in given else ""
    settings = paths.bot_runtime(name) / ".mcp.json"
    connectors = settings.read_text() if os.path.lexists(settings) else ""
    copies = directory.root / "state/mcp"
    return [
        *(level.path for level in levels if level.path is not None),
        *(paths.fleet_config_dir / one for one in bot.secret_files.values()),
        *([Path(key)] if (key := value("GITHUB_APP_PRIVATE_KEY_PATH")) else []),
        *([token] if (token := _token_file(context, name)) else []),
        *(copy for kind in ("npm/*@*", "npm/@*/*@*", "uv/*/*@*") for copy in copies.glob(kind)
          if "/".join(copy.relative_to(copies).parts[1 if kind.startswith("npm") else 2:]) in connectors),
        _claude(paths.root, directory.package.installation.directory, paths.lib / "lib-common.sh", value("CLAUDE_BIN")),
    ]


def _token_file(context, name) -> Path | None:
    """The file with the token of a bot's Telegram channel, or None for a bot without one."""
    bot = context.fleet.bots[name]
    return _channel_file(bot) if telegram_handle(bot) is not None else None


def _settings(context, name) -> list[Path]:
    """Claude Code's own settings and standing instructions for a bot: the account's, those in the bot's folder, and
    what an administrator sets for the whole computer."""
    bot, fleet, paths, managed = context.fleet.bots[name], context.fleet, context.paths, managed_settings_path()
    return [*_settings_files(bot, fleet, paths), account_settings_path(bot, fleet, paths).with_name("CLAUDE.md"),
            *([managed.with_name("CLAUDE.md"), managed.with_name("managed-mcp.json"),
               *managed.with_name("managed-settings.d").glob("*.json")] if managed else [])]


def _written_for(snapshot, folder) -> list[Path]:
    """The files of the last publication in a bot's folder, but for those that differ without an edit."""
    return [Path(row["target"]) for row in snapshot["owned_outputs"]
            if row["state"]["kind"] not in ("absent", "directory") and Path(row["target"]).is_relative_to(folder)
            and Path(row["target"]).name not in _ALWAYS_DIFFER]


@cache
def _claude(root, installation, library, given, timeout: float = 30) -> Path | None:
    """The Claude Code that a start takes, by the one rule for it (``fleet_claude_path`` in ``lib-common.sh``)."""
    env = {"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "CLAUDLOBBY_ROOT": str(root),
           "CLAUDLOBBY_INSTALLATION": str(installation), "CLAUDE_BIN": given}
    found = subprocess.run(["/bin/bash", "-c", '. "$1" >/dev/null 2>&1; fleet_claude_path', "-", str(library)],
                           env=env, capture_output=True, text=True, timeout=timeout).stdout.strip()
    return Path(found) if found and os.path.exists(found) else None


def _last_change(path, only_carried=False) -> float | None:
    """When a file, or a link on the way to it, last changed, or None when there is none. The later of its two times
    counts: a copy or a file moved here can keep an old one, but not the one that the system keeps of any change, its
    mode included. With ``only_carried`` that one is left out for the file itself."""
    times, links, here, rest = [], 0, Path("/"), list(Path(path).absolute().parts[1:])
    while rest:
        step = here / rest.pop(0)
        try:
            found = os.lstat(step)
        except (FileNotFoundError, NotADirectoryError):
            break
        link = stat.S_ISLNK(found.st_mode)
        if link or not rest:
            times += [found.st_mtime] if only_carried and not link else [found.st_ctime, found.st_mtime]
        if link:
            links += 1
            if links > 40:
                raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path))
            rest = [*Path(here, os.readlink(step)).parts[1:], *rest]
            here = Path("/")
        else:
            here = step
    return max(times, default=None)
