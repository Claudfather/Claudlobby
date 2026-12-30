"""Whether anything on this computer waits to be published, besides what a person is approving now."""

from __future__ import annotations

import json
from pathlib import Path
from typing import NamedTuple

from .git_update import UpdateError, _say

#: Generated files that differ without an edit: a stamp carries its compose time, and a Telegram
#: access file is also written by its running bot.
_ALWAYS_DIFFER = frozenset({"composed.json", "access.json"})


class ChangesNotLive(UpdateError):
    """Something here is not live yet; ``names`` lists the teams whose own files show it, when any do,
    and ``targets`` the published files that would change."""

    def __init__(self, names=(), targets=()):
        self.names, self.targets = tuple(names), tuple(targets)
        what = ("This computer has changes that aren't live yet." if not self.names
                else f"The team {self.names[0]} changed and isn't live yet." if len(self.names) == 1
                else f"These teams changed and aren't live yet: {', '.join(self.names)}.")
        super().__init__(what + " Update this computer first, then try again.")


class Live(NamedTuple):
    """What ``require_live`` rendered the committed teams from: the state of each file it read, and the render,
    which keeps the switches it took from the ``.env`` levels."""
    inputs: dict
    render: object
    package: object


def _read(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def changed_teams(snapshot):
    """The committed teams whose own file, or projects file, is no longer the committed one."""
    changed = []
    for name, item in snapshot["fleets"].items():
        manifest, projects = Path(item["manifest"]), item["projects"]
        if (_read(manifest) != item["fleet"].encode()
                or _read(manifest.with_name("projects.yaml")) != (None if projects is None else projects.encode())):
            changed.append(name)
    return sorted(changed)


def _contents(target, state):
    """An output's state without permission bits, which follow the umask of whoever composed it. A
    skill's are compared: the package's keep their published ones, so any other is an edit."""
    if state["kind"] == "tree":
        skills = target.endswith("/.claude/skills")
        return {name: [item["sha256"], item["mode"] if skills else None] for name, item in state["files"].items()}
    return {key: value for key, value in state.items() if key != "mode"}


def require_live(package, snapshot):
    """Refuse unless the committed teams, rendered now from this computer's own files, are exactly what
    was last published. Reads only. Returns what that render read, for ``require_same_inputs``.

    A new team's update renders every team again. Without this, an edit that waits for its own update
    (a team file, a setting, a skill) would go live with it, unseen. Run it before the new team's file
    exists: then nothing may differ, and no list of allowed differences is needed. An ``.env`` value
    counts only where it reaches a rendered file: a bot reads the rest at every start anyway.
    """
    from .config_plan import LevelUnopened, PlanError
    from .projects_edit import _render

    changed = changed_teams(snapshot)
    if changed:
        raise ChangesNotLive(changed)
    if not snapshot["fleets"]:
        return None
    item = next(iter(snapshot["fleets"].values()))
    try:
        builder = _render(package, snapshot, Path(item["manifest"]), item["fleet"].encode())
    except LevelUnopened:
        raise  # not a change: no bot could start with that `.env` file
    except PlanError as exc:
        # A team file nobody added, or an input that no longer composes.
        raise ChangesNotLive() from exc

    def outputs(rows):
        return {target: json.loads(json.dumps(_contents(target, state))) for target, state in rows
                if state["kind"] != "directory" and Path(target).name not in _ALWAYS_DIFFER}
    # The render keeps one team file as its unchanged "edit"; a publication never owns one.
    now = outputs((target, change.after) for target, change in builder.changes.items()
                  if target != builder.effects["authored_edit"])
    # A removal that was published has nothing left to render.
    published = outputs((row["target"], row["state"]) for row in snapshot["owned_outputs"]
                        if row["state"]["kind"] != "absent" or row["target"] in now)
    if published != now:
        raise ChangesNotLive(targets=sorted(target for target in published.keys() | now.keys()
                                            if published.get(target) != now.get(target)))
    return Live(_own_inputs(package, builder.inputs), builder, package)


def _own_inputs(package, inputs):
    """What a render read from this computer, not from the installed package (the updater's candidate
    has its own checkout of the same revision), nor what a running bot writes."""
    source = package.installation.source
    return {path: json.loads(json.dumps(state)) for path, state in inputs.items()
            if not Path(path).is_relative_to(source) and Path(path).name not in _ALWAYS_DIFFER}


def _moved_switches(live):
    """The ``.env`` file of each switch that says something else since ``live``, or the switch no file sets now.
    Levels that cannot be compared hold nothing up, as in any update, except a file that cannot be opened."""
    from .config_plan import LevelUnopened
    from .config_staging import changed_switches
    try:
        return {row["file"] or row["switch"] for row in changed_switches(live.render, live.package)}
    except LevelUnopened:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        _say("update: the switches in the .env files could not be compared with the ones in use, so the start goes "
             f"on: {exc}")
        return set()


def require_same_inputs(before, rendered, manifests):
    """Refuse a render that read any of ``before`` (``require_live``'s answer) in another state: someone
    edited it since. Connector downloads can come in between, so that can be many minutes.
    A switch in an ``.env`` file counts as such a file does, and a key there never does.
    ``manifests`` maps each committed team to its file, to name the team an edit belongs to."""
    from .config_plan import same_input
    if not before:
        return
    changed = sorted({path for path, state in before.inputs.items()
                      if not same_input(json.loads(json.dumps(rendered.inputs.get(path))), state)} | _moved_switches(before))
    if changed:
        raise ChangesNotLive(sorted(name for name, manifest in manifests.items()
                                    if any(Path(path).is_relative_to(Path(manifest).parent) for path in changed)),
                             changed)
