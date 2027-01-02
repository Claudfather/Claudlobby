"""What an update writes into a team's settings file by itself, and when it asks first: the one list ``connectors:`` (#2156),
and in it the GitHub login that a bot has by its older settings (#3402, ``github_lines`` has the rule).

An ordinary update does it by itself where nothing changes for a bot. Every team of the computer is rendered twice in
memory by the same code, once from the file as it is and once as it would be, and whatever the two would write must be
equal. Where something differs with the one list, the person sees all of it at the terminal and is asked once. Without a yes
the update closes itself before it stops a bot, so this computer stays on its version.

A login is never asked about. A bot for which its line would change something gets none, and the end of the update says why
and which line a person can write. The files that hold the App's login have another form with a line, so in their place it is
compared where ``git`` goes from the bot's checkouts (``_git_differs``). That both forms name the same App and the same author
of a commit is shown by ``test_github_login`` and ``test_github_lines``.

``claudlobby update`` writes no settings file (#3440), so it only makes the comparison of the lists, from the published text:
an edit that waits neither counts nor is lost. Where nothing changes for a bot, the file stays as it is and the version is
taken. Where something would, the update closes itself in the same way and names ``claudlobby host update apply``, which asks.

An update that carries a change a person approved, that of ``config apply`` included, rewrites nothing: they approved that
change alone. Neither does the one that brings this file, because until the new version is in place the old one reads the
settings, and it passes over ``connectors:``. In the same way the one that brings ``github_lines`` writes no login.

A file that can't be rewritten in its own text, or that something else keeps from it, stays as it is. That holds nothing
up, because both forms are read. The end of the update says so (``git_update._settings_files``).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import subprocess
import tempfile
from itertools import zip_longest
from pathlib import Path
from typing import NamedTuple

import yaml

from . import connectors
from .active_config import read_current_config
from .composer import other_logins_unset
from .config import decode_fleet_snapshot
from .config_plan import ConfigInputChanged, ConfigPlanBuilder, LevelUnopened, PlanError
from .config_staging import _render_configuration
from .connector_lists import CannotRewrite, rewritten, with_logins
from .context import Context
from .git_update import _STAGE_TIMEOUT, LISTS_UNTOLD, UpdateError, _named, _pending_files
from .github_lines import lines_for, to_choose
from .github_login import COMPUTER, Logins
from .plain_words import visible

_STAYS = "this computer stays on its version and gets no later updates, security fixes included"

#: That command refuses while edits wait, and would send whoever has some back to ``claudlobby update``.
_EDITS_FIRST = " Edits that are not published yet go in before it, with claudlobby config apply."


def rewritten_files(store, record, package, fleet_paths, as_it_was=lambda _was: None) -> dict:
    """Each settings file that this update rewrites, with its bytes now and then. ``record`` keeps why another one stays.
    ``as_it_was`` gets the teams as they are, and raises where the update refuses them anyway, before anybody is asked here."""
    for of_a_run_that_was_cut_off in "lists_kept", "logins", "logins_left":
        record.pop(of_a_run_that_was_cut_off, None)
    if record.pop("needs_yes", None):  # of a run that was cut off; what refuses this one can be something else
        store.save(record)
    if (any(record.get(own) for own in ("mission_edit", "addition_scope", "initialization_scope", "conversion_scope"))
            or record.get("update_intent") == "settings"
            or not (store.installation.source / "claudlobby/connector_conversion.py").is_file()):
        return {}
    files = _one_list(store, record, package, fleet_paths, as_it_was)
    if (record.get("update_intent") == "software"
            or not (store.installation.source / "claudlobby/github_lines.py").is_file()):
        return files
    return _with_logins(store, record, package, fleet_paths, files, as_it_was)


def _one_list(store, record, package, fleet_paths, as_it_was) -> dict:
    """The files that get one list. Where that changes something for a bot, the person has said yes to it."""
    files, kept, teams, basis = {}, {}, {}, None
    if record.get("update_intent") == "software":
        current, basis = read_current_config(store.root, installation=store.installation), record["publication_basis"]
        teams = current["fleets"]
    published = {team["manifest"]: team["fleet"].encode() for team in teams.values()}
    for paths in fleet_paths:
        path = paths.fleet_yaml
        try:
            old = published[str(path)] if basis else path.read_bytes()
            new = rewritten(old, lambda name: connectors.find_server(paths, name) is not None)
            if new is None:
                continue
            if why := _stays(path, store.root):
                raise CannotRewrite(why)
        except FileNotFoundError:
            continue  # The render says so.
        except CannotRewrite as exc:
            kept[str(path)] = str(exc)
        else:
            files[path] = (old, new)
    if kept:
        record["lists_kept"] = kept
    if not files:
        return {}
    names = _named([os.path.relpath(path, store.root) for path in files])
    while True:
        try:
            was, now = _both(fleet_paths, files, store.root, package, basis, as_it_was)
        except _Before:
            return {}  # The update's own render refuses the teams as they are, and says why.
        except (ConfigInputChanged, LevelUnopened):
            raise
        except PlanError as exc:
            raise UpdateError(f"{LISTS_UNTOLD}, in {names} changes something for a bot. "
                              f"Until that can be told, {_STAYS}. The reason: " + " ".join(str(exc).split())) from None
        if basis:
            if was != now:
                record["needs_yes"] = True
                store.save(record)
                raise UpdateError(f"one list, `connectors:`, in {names} would change {_for_whom(store, teams, was, now)}. "
                                  "To see it and answer, run claudlobby host update apply in a terminal on this computer."
                                  + (_EDITS_FIRST if _pending_files(current) != 0 else "")
                                  + f" Until you say yes there, {_STAYS}.")
            # A file with an edit that waits can have other lists by now, and the update names it as waiting.
            kept.update((str(path), None) for path, (old, _new) in files.items() if _still(path, old))
            if kept:
                record["lists_kept"] = kept
            return {}
        if was == now:
            record.pop("settings_yes", None)  # What an earlier yes was for is gone by now.
            return files
        if _agreed(store, record, files, names, was, now):
            return files


class _Team(NamedTuple):
    """A team with its settings file as it is and with one list, its projects, and the line for each bot that gets one."""

    name: str
    paths: object
    old: bytes
    text: bytes
    projects: bytes | None
    lines: dict[str, dict]


def _with_logins(store, record, package, fleet_paths, files, as_it_was) -> dict:
    """``files`` with a ``github`` line for each bot that has the same with it as without. The record keeps which bots get
    one, and why another doesn't. A bot whose line would change something is left out, and the rest are compared again."""
    teams, left, stay = [], [], {}
    for paths in fleet_paths:
        path = paths.fleet_yaml
        if str(path) in record.get("lists_kept", ()):
            continue
        try:
            old, text = files.get(path) or (path.read_bytes(),) * 2
            projects = paths.projects_yaml.read_bytes() if paths.projects_yaml.is_file() else None
            context = _context(paths, text, projects)
        except (ValueError, OSError):
            continue  # The render says what is wrong with the file.
        try:
            lines, others = lines_for(context)
            if lines and path not in files and (why := _stays(path, store.root)):
                raise CannotRewrite(why)
        except Exception as exc:  # whatever it is, no login holds an update up
            left.append(_no_line(path, exc))
            continue
        teams.append(_Team(context.fleet.name, paths, old, text, projects, lines))
        for bot, why in others.items():
            stay.setdefault(why, []).append(f"{context.fleet.name}/{bot}")
    while any(team.lines for team in teams):
        new = dict(files)
        for _name, paths, old, text, projects, lines in teams:
            if lines:
                try:
                    with_lines = with_logins(text, lines)
                    _context(paths, with_lines, projects)
                    new[paths.fleet_yaml] = old, with_lines
                except Exception as exc:  # as above
                    left.append(_no_line(paths.fleet_yaml, exc))
                    lines.clear()
        if new == files:
            break
        try:
            was, now = _both(fleet_paths, new, store.root, package, check=(lambda _was: None) if files else as_it_was,
                             before={path: listed for path, (_old, listed) in files.items()})
            folders = {team.paths.bot_runtime(bot): (team, bot) for team in teams for bot in team.lines}
            changed = _changed({folder: team.lines[bot] for folder, (team, bot) in folders.items()}, was, now)
        except _Before:
            break  # The update's own render refuses the teams as they are, and says why.
        except (ConfigInputChanged, LevelUnopened, UpdateError):
            raise  # The last is from ``as_it_was``, which is about the update and no login.
        except Exception as exc:  # as above
            left += [_no_line(team.paths.fleet_yaml, exc) for team in teams if team.lines]
            break
        if not changed:
            record["logins"] = {str(team.paths.fleet_yaml): {"lists": team.paths.fleet_yaml in files, "bots": sorted(team.lines)}
                                for team in teams if team.lines}
            files = new
            break
        for folder, why in changed.items():
            team, bot = folders[folder]
            stay.setdefault(why + to_choose(team.lines.pop(bot)), []).append(f"{team.name}/{bot}")
    left += [f"{bot} keeps its older GitHub settings, because {why}." + (f" The same goes for {_named(more)}." if more else "")
             for why, (bot, *more) in stay.items()]
    if left:
        record["logins_left"] = left
    return files


def _no_line(path, exc) -> str:
    why = str(exc) if isinstance(exc, (ValueError, RuntimeError, OSError)) else repr(exc)  # a KeyError alone says one name
    return f"{path} doesn't say which GitHub login its bots have: {' '.join(why.split())}. The older settings are read."


def _context(paths, content, projects) -> Context:
    (fleet, defaults), _document = decode_fleet_snapshot(paths.fleet_yaml, content, projects)
    return Context(paths, fleet, defaults)


def _changed(lines, was, now) -> dict[Path, str]:
    """Why a bot can't have its line, by its folder: what would be different for its ``git``, or else in its files. A file
    outside these folders that differs counts for each of them."""
    git, files, unset = {}, {}, ("\n".join(other_logins_unset(Logins(COMPUTER))) + "\n").encode()
    for folder, line in lines.items():
        if line["login"] == "app":
            for made in was, now:
                made.pop(f"{folder}/tools/gh", None)
            if differs := _git_differs(folder, *(made.pop(f"{folder}/.gitconfig")[2] for made in (was, now))):
                git[folder] = f"with a line git would reach {_named(differs)} at another address or with another login"
        kind, mode, content = now[f"{folder}/bot.conf"]  # Nothing that the line takes out of the session is there.
        now[f"{folder}/bot.conf"] = kind, mode, content.replace(unset, b"", 1)
    for target in sorted(path for path in was.keys() | now.keys() if was.get(path) != now.get(path)):
        its = [folder for folder in lines if Path(target).is_relative_to(folder)]
        for folder in its or lines:
            files.setdefault(folder, []).append(os.path.relpath(target, folder) if its else target)
    return {folder: f"a line would also change {_named(those)}" for folder, those in files.items()} | git


def _git_differs(folder, was, now) -> list[str]:
    """The addresses that git would reach in another way from the bot's checkouts with its settings ``now``. What stands before
    the @ of one can be a key, so nothing shows it."""
    # A mount is a link in the bot's folder ``mounts``, to a checkout or to a folder of them, as a project can be too.
    checkouts = [one for deep in ("*", "*/*", "projects/*/*", "mounts/*/*") for one in sorted(folder.glob(deep))
                 if os.path.exists(one / ".git")]

    def goes(config):
        """For each checkout its addresses, each with whether the bot's own login counts there, which for gists only a line can
        say."""
        gists = b'[credential "https://gist.github.com"]' in config
        with tempfile.NamedTemporaryFile(prefix="claudlobby-gitconfig-") as file:
            file.write(config)
            file.flush()
            env = {**{name: value for name, value in os.environ.items() if not name.startswith("GIT_")},
                   "GIT_CONFIG_GLOBAL": file.name}
            said = [subprocess.run(["git", "-C", str(one), "remote", "-v"], env=env, capture_output=True, text=True,
                                   errors="replace").stdout.splitlines() for one in checkouts]
        addresses = [[line.partition("\t")[2].partition(" (")[0] for line in lines] for lines in said]
        return [[(one, gists and one.startswith("https://gist.github.com/")) for one in its] for its in addresses]

    # A push address can go away: with ``pushInsteadOf`` git pushes to none that it doesn't write anew.
    return list(dict.fromkeys(re.sub("://[^/]*@", "://…@", (one or then)[0]) for its, others in zip(goes(was), goes(now))
                              for one, then in zip_longest(its, others) if one != then))


def _still(path, content) -> bool:
    """A file that is gone or can't be read by now is an edit that waits, like one that says something else."""
    try:
        return path.read_bytes() == content
    except OSError:
        return False


def _stays(path, root) -> str | None:
    if path.is_symlink():
        return "it is a link to another file"
    if not path.resolve().is_relative_to(root.resolve()):
        return "it lies outside this installation, where another computer may read it too"
    try:  # What the writing needs: a folder beside it, and a second name for the file itself.
        with tempfile.TemporaryDirectory(prefix=".claudlobby-config-", dir=path.parent) as beside:
            os.link(path, Path(beside) / path.name, follow_symlinks=False)
    except OSError as exc:
        return f"nothing can be put beside it ({exc.strerror})"
    return None


class _Before(PlanError):
    """The teams can't be rendered as they are."""


def _both(fleet_paths, files, root, package, basis=None, check=lambda _was: None, before=None) -> tuple[dict, dict]:
    """What an update would write with the ``files`` as they are, and with them rewritten, out of the same other files.
    ``basis``: of a software update, which reads what is published. ``before``: the text that some of them are compared from,
    where that isn't the one of now."""
    def render(as_it_was):
        return _render_configuration(fleet_paths, ConfigPlanBuilder(root, effects={}), root=root, package=package,
                                     log=lambda _message: None, validation_warning=lambda _row: None,
                                     declaration_edit=None, published_review=basis, rewritten=files, as_it_was=as_it_was,
                                     before=before)

    while True:
        try:
            was = render(True)
        except (ConfigInputChanged, LevelUnopened):
            raise
        except PlanError as exc:
            raise _Before(str(exc)) from exc
        check(was)
        now = render(False)
        if (all(was.inputs[path] == now.inputs[path] for path in was.inputs.keys() & now.inputs.keys())
                and was.effects["switches"] == now.effects["switches"]):
            return _made(was), _made(now)


def _made(builder) -> dict[str, tuple]:
    """Each path of a render with its kind, its mode and its content."""
    made = {}
    for target, change in builder.changes.items():
        state = change.after
        parts = ({f"{target}/{name}": {"kind": "file", **file} for name, file in state["files"].items()}
                 if state["kind"] == "tree" else {target: state})
        for path, one in parts.items():
            content = builder.contents[one["sha256"]] if one["kind"] == "file" else one.get("target", "").encode()
            if path.endswith("/composed.json"):  # It has the time of its render.
                content = json.dumps({**json.loads(content), "composed_at": None}, sort_keys=True, indent=2).encode()
            made[path] = (one["kind"], one.get("mode"), content)
    return made


def _for_whom(store, teams, was, now) -> str:
    """The first files that differ, each with its bot."""
    folders = {Path(team["manifest"]).parent / "runtime/bots": name for name, team in teams.items()}
    said = []
    for target in sorted(path for path in was.keys() | now.keys() if was.get(path) != now.get(path)):
        folder = next((one for one in folders if Path(target).is_relative_to(one)), None)
        if folder is None:
            said.append(os.path.relpath(target, store.root))
        else:
            bot, *file = Path(target).relative_to(folder).parts
            said.append(f"{'/'.join(file)} for {folders[folder]}/{bot}")
    return _named(said)


def _agreed(store, record, files, names, was, now) -> bool:
    """Whether the person has said yes to exactly these changes. If not, all of them are shown and asked about once, and a
    yes is kept in the record. They are compared again after it, since other files can change while a person reads."""
    from .commands.connector_keys import NoTerminal, open_terminal

    shown = []
    for path, edit in files.items():
        shown += ["", os.path.relpath(path, store.root), *_lines(*map(_covered, edit))]
    for target in sorted(was.keys() | now.keys()):
        (kind, mode, content), (kind_now, mode_now, content_now) = (
            made.get(target, ("absent", None, b"")) for made in (was, now))
        if (kind, mode, content) != (kind_now, mode_now, content_now):
            shown += ["", os.path.relpath(target, store.root), *_lines(content, content_now)]
            if (kind, mode) != (kind_now, mode_now):
                shown.append(f"  {_kind(kind, mode)} becomes {_kind(kind_now, mode_now)}")
    asked = hashlib.sha256("\n".join(shown).encode()).hexdigest()
    if record.get("settings_yes") == asked:
        return True
    try:
        with open_terminal() as terminal:
            terminal.say("", "This update puts one list, `connectors:`, in place of `mcp:` and `integrations:`. Here that "
                         "changes something for a bot. - is as it is now, + as it would be:", *map(visible, shown), "",
                         "With yes, the update writes this, keeps the old settings file beside the new one, and goes on.",
                         f"Without it, {_STAYS}, until you say yes.", "")
            # It ends by itself before the updater would stop this stage, also when it is the second question there.
            yes = terminal.ask("Type yes to go on: ", within=_STAGE_TIMEOUT / 3).lower() in ("y", "yes")
    except NoTerminal:
        why = (f"it puts one list, `connectors:`, into {names}, and that changes something for a bot. "
               "To see every change and answer, run claudlobby host update apply in a terminal on this computer. "
               f"Until you say yes there, {_STAYS}.")
    else:
        if yes:
            record["settings_yes"] = asked
            store.save(record)
            return False
        why = (f"you didn't say yes to what it changes in {names}. Until you do, {_STAYS}. "
               "claudlobby host update apply shows the changes again and asks.")
    record["needs_yes"] = True
    store.save(record)
    raise UpdateError(why)


def _covered(content: bytes) -> bytes:
    """A settings file without the values under any ``env:``, which can be keys and can stand on a line that is shown."""
    def values(node, inside=False):
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                yield from values(value, inside or key.value == "env")
        elif isinstance(node, yaml.SequenceNode):
            for one in node.value:
                yield from values(one, inside)
        elif inside:
            yield node.start_mark.index, node.end_mark.index

    text = content.decode()
    for start, end in sorted(set(values(yaml.compose(text, Loader=yaml.SafeLoader))), reverse=True):
        text = f"{text[:start]}…{chr(10) if text[start:end].endswith(chr(10)) else ''}{text[end:]}"
    return text.encode()


def _lines(old: bytes, new: bytes) -> list[str]:
    before, after = (content.decode(errors="replace").splitlines() for content in (old, new))
    return [f"  {line[0]} {line[1:]}" for line in list(difflib.unified_diff(before, after, lineterm="", n=0))[2:]
            if not line.startswith("@@")]


def _kind(kind, mode) -> str:
    return kind if mode is None else f"{kind}, mode {mode:o}"
