"""When an update puts the one list ``connectors:`` into a team's settings file, and when it asks first (#2156).

An ordinary update does it by itself where nothing changes for a bot. Every team of the computer is rendered twice in
memory by the same code, once from the file as it is and once as it would be, and whatever the two would write must be
equal. Where something differs, the person sees all of it at the terminal and is asked once. Without a yes the update
closes itself before it stops a bot, so this computer stays on its version.

``claudlobby update`` writes no settings file (#3440), so it only makes the comparison, from the published text: an edit that
waits neither counts nor is lost. Where nothing changes for a bot, the file stays as it is and the version is taken. Where
something would, the update closes itself in the same way and names ``claudlobby host update apply``, which asks.

An update that carries a change a person approved, that of ``config apply`` included, rewrites nothing: they approved that
change alone. Neither does the one that brings this file, because until the new version is in place the old one reads the
settings, and it passes over ``connectors:``.

A file that can't be rewritten in its own text, or that something else keeps from it, stays as it is. That holds nothing
up, because both forms are read. The end of the update says so (``git_update._settings_files``).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import tempfile
from pathlib import Path

from . import connectors
from .active_config import read_current_config
from .config_plan import ConfigInputChanged, ConfigPlanBuilder, LevelUnopened, PlanError
from .config_staging import _render_configuration
from .connector_lists import CannotRewrite, rewritten
from .git_update import UpdateError, _named, _pending_files
from .plain_words import visible

#: How the reason begins when the comparison can't be made. ``claudlobby update`` tells its closing from others by it.
UNTOLD = "nobody can tell whether one list, `connectors:`"
_STAYS = "this computer stays on its version and gets no later updates, security fixes included"

#: That command refuses while edits wait, and would send whoever has some back to ``claudlobby update``.
_EDITS_FIRST = " Edits that are not published yet go in before it, with claudlobby config apply."


def rewritten_files(store, record, package, fleet_paths, refused=lambda _was: False) -> dict:
    """Each settings file that this update rewrites, with its bytes now and then. ``record`` keeps why another one stays.
    ``refused``: whether the update refuses the teams as they are anyway. Then nobody is asked anything first."""
    record.pop("lists_kept", None)
    if record.pop("needs_yes", None):  # of a run that was cut off; what refuses this one can be something else
        store.save(record)
    if (any(record.get(own) for own in ("mission_edit", "addition_scope", "initialization_scope", "conversion_scope"))
            or record.get("update_intent") == "settings"
            or not (store.installation.source / "claudlobby/connector_conversion.py").is_file()):
        return {}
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
            was, now = _both(fleet_paths, files, store.root, package, basis, refused)
        except _Before:
            return {}  # The update's own render refuses the teams as they are, and says why.
        except (ConfigInputChanged, LevelUnopened):
            raise
        except PlanError as exc:
            raise UpdateError(f"{UNTOLD}, in {names} changes something for a bot. "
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


def _both(fleet_paths, files, root, package, basis=None, refused=lambda _was: False) -> tuple[dict, dict]:
    """What an update would write with the ``files`` as they are, and with them rewritten, out of the same other files.
    ``basis``: of a software update, which reads what is published."""
    def render(as_it_was):
        return _render_configuration(fleet_paths, ConfigPlanBuilder(root, effects={}), root=root, package=package,
                                     log=lambda _message: None, validation_warning=lambda _row: None,
                                     declaration_edit=None, published_review=basis, rewritten=files, as_it_was=as_it_was)

    while True:
        try:
            was = render(True)
        except (ConfigInputChanged, LevelUnopened):
            raise
        except PlanError as exc:
            raise _Before(str(exc)) from exc
        if refused(was):
            raise _Before("the computer's own files changed")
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
        shown += ["", os.path.relpath(path, store.root), *_lines(*edit)]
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
            yes = terminal.ask("Type yes to go on: ") == "yes"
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


def _lines(old: bytes, new: bytes) -> list[str]:
    before, after = (content.decode(errors="replace").splitlines() for content in (old, new))
    return [f"  {line[0]} {line[1:]}" for line in list(difflib.unified_diff(before, after, lineterm="", n=0))[2:]
            if not line.startswith("@@")]


def _kind(kind, mode) -> str:
    return kind if mode is None else f"{kind}, mode {mode:o}"
