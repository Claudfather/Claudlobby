"""When an update puts the one list ``connectors:`` into a team's settings file, and when it asks first (#2156).

An ordinary update does it by itself where nothing changes for a bot. Every team of the computer is rendered twice in
memory by the same code, once from the file as it is and once as it would be, and whatever the two would write must be
equal. Where something differs, the person sees all of it at the terminal and is asked once. Without a yes the update
closes itself before it stops a bot, so this computer stays on its version.

An update that carries a change a person approved rewrites nothing: they approved that change alone. Neither does the one
that brings this file, because until the new version is in place the old one reads the settings, and it passes over
``connectors:``.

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
from .config_plan import ConfigInputChanged, ConfigPlanBuilder, LevelUnopened, PlanError
from .config_staging import _render_configuration
from .connector_lists import CannotRewrite, rewritten
from .git_update import UpdateError, _named
from .plain_words import visible


def rewritten_files(store, record, package, fleet_paths) -> dict:
    """Each settings file that this update rewrites, with its bytes now and then. ``record`` keeps why another one stays."""
    record.pop("lists_kept", None)
    record.pop("needs_yes", None)
    if (any(record.get(own) for own in ("mission_edit", "addition_scope", "initialization_scope", "conversion_scope"))
            or not (store.installation.source / "claudlobby/connector_conversion.py").is_file()):
        return {}
    files, changed, kept = {}, [], {}
    for paths in fleet_paths:
        path = paths.fleet_yaml
        try:
            old = path.read_bytes()
            new = rewritten(old, lambda name: connectors.find_server(paths, name) is not None)
            if new is None:
                continue
            if why := _stays(path, store.root):
                raise CannotRewrite(why)
        except FileNotFoundError:
            continue  # The render says so.
        except CannotRewrite as exc:
            kept[str(path)] = str(exc)
            continue
        try:
            was, now = _both(fleet_paths, path, (old, new), store.root, package)
        except _Before:
            return {}  # The update's own render refuses the file as it is, and says why.
        except (ConfigInputChanged, LevelUnopened):
            raise
        except PlanError as exc:
            raise UpdateError(f"it puts one list, `connectors:`, into {os.path.relpath(path, store.root)}, and whether that "
                              f"changes something for a bot can't be told: {exc}") from exc
        files[path] = (old, new)
        if was != now:
            changed.append((path, (old, new), was, now))
    if kept:
        record["lists_kept"] = kept
    if changed:
        _ask(store, record, changed)
    return files


def _stays(path, root) -> str | None:
    if path.is_symlink():
        return "it is a link to another file"
    if not path.is_relative_to(root):
        return "it lies outside this installation, where another computer may read it too"
    try:  # What the writing needs: a folder beside it, and a second name for the file itself.
        with tempfile.TemporaryDirectory(prefix=".claudlobby-config-", dir=path.parent) as beside:
            os.link(path, Path(beside) / path.name, follow_symlinks=False)
    except OSError as exc:
        return f"nothing can be put beside it ({exc.strerror})"
    return None


class _Before(PlanError):
    """The teams can't be rendered as they are."""


def _both(fleet_paths, path, edit, root, package) -> tuple[dict, dict]:
    """What an update would write with the file at ``path`` as it is, and with it rewritten, out of the same other files."""
    def render(as_it_was):
        return _render_configuration(fleet_paths, ConfigPlanBuilder(root, effects={}), root=root, package=package,
                                     log=lambda _message: None, validation_warning=lambda _row: None,
                                     declaration_edit=None, rewritten={path: edit}, as_it_was=as_it_was)

    while True:
        try:
            was = render(True)
        except (ConfigInputChanged, LevelUnopened):
            raise
        except PlanError as exc:
            raise _Before(str(exc)) from exc
        now = render(False)
        if was.inputs == now.inputs and was.effects["switches"] == now.effects["switches"]:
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


def _ask(store, record, changed) -> None:
    """Show every change and ask once. What was answered with yes isn't asked again while this update prepares."""
    from .commands.connector_keys import NoTerminal, open_terminal

    shown = []
    for path, (old, new), was, now in changed:
        shown += ["", str(path), *_lines(old, new)]
        for target in sorted(was.keys() | now.keys()):
            (kind, mode, content), (kind_now, mode_now, content_now) = (
                made.get(target, ("absent", None, b"")) for made in (was, now))
            if (kind, mode, content) != (kind_now, mode_now, content_now):
                shown += ["", os.path.relpath(target, store.root), *_lines(content, content_now)]
                if (kind, mode) != (kind_now, mode_now):
                    shown.append(f"  {_kind(kind, mode)} becomes {_kind(kind_now, mode_now)}")
    asked = hashlib.sha256("\n".join(shown).encode()).hexdigest()
    if record.get("settings_yes") == asked:
        return
    names = _named([os.path.relpath(path, store.root) for path, *_ in changed])
    stays = "this computer stays on its version and gets no later updates, security fixes included"
    try:
        with open_terminal() as terminal:
            terminal.say("", "This update puts one list, `connectors:`, in place of `mcp:` and `integrations:`. Here that "
                         "changes something for a bot. - is as it is now, + as it would be:", *map(visible, shown), "",
                         "With yes, the update writes this, keeps the old settings file beside the new one, and goes on.",
                         f"Without it, {stays}, until you say yes.", "")
            yes = terminal.ask("Type yes to go on: ") == "yes"
    except NoTerminal:
        why = (f"it puts one list, `connectors:`, into {names}, and that changes something for a bot. "
               "To see every change and answer, run claudlobby host update apply in a terminal on this computer. "
               f"Until you say yes there, {stays}.")
    else:
        if yes:
            record["settings_yes"] = asked
            store.save(record)
            return
        why = (f"you didn't say yes to what it changes in {names}. Until you do, {stays}. "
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
