"""What a publication keeps of the computer's own files, so that a later update can name the one that changed.

A render reads files that belong to no version: a team's library and templates, `~/.gitconfig`, the host settings, and
the account settings that each bot uses. Updates compare Claude settings individually, allowing only the declared
first-start changes. They compare the entire private Codex file, including its mode. The record contains only
fingerprints of settings and their values.

A file that only one of two versions reads is no change: a later version may read more than the one before it. So one that a
render looks for and doesn't find belongs in the record too. What our own starts write counts as given, by what either of the
two versions declares: the installed one's first start comes after its publication. So the record says what is in the file.
"""

import json
import os
from dataclasses import dataclass

from .config_plan import _digest, _json, _the_finders
from .git_update import ACCOUNT_CHANGED, FILES_CHANGED
from .plain_words import visible

#: What an ordinary start of a bot enters in its Claude account's settings: `seed_permission_consent` in lib-common.sh.
ANSWERS = {"skipAutoPermissionPrompt": True, "skipDangerousModePermissionPrompt": True}


def _key(*names):
    """The fingerprint of a setting's name, given as the names that lead to it: a rule under ``permissions`` is never the
    same as a setting that somebody called "permissions.deny"."""
    return _digest(_json(names))


_ANSWERED = {_key(name) for name in ANSWERS}
_EXACT_FILE = _key("account", "config.toml")
#: The settings that are named to a person. Any other name could be anything that somebody typed there.
_NAMES = {_EXACT_FILE: "config.toml"} | {_key("permissions", name): f"permissions.{name}" for name in (
    "allow", "ask", "deny", "additionalDirectories", "defaultMode", "disableBypassPermissionsMode")} | {
    _key(name): name for name in (
    "apiKeyHelper", "attribution", "autoMemoryDirectory", "autoMemoryEnabled", "autoUpdatesChannel", "availableModels",
    "awsAuthRefresh", "awsCredentialExport", "cleanupPeriodDays", "disableAllHooks", "disabledMcpjsonServers", "effortLevel",
    "enableAllProjectMcpServers", "enabledMcpjsonServers", "enabledPlugins", "env", "extraKnownMarketplaces",
    "forceLoginMethod", "forceLoginOrgUUID", "hooks", "includeCoAuthoredBy", "language", "model", "otelHeadersHelper",
    "outputStyle", "permissions", "sandbox", "statusLine", "theme")}
_NAMED, _LONG, _LISTED = 3, 160, 20
#: Of the fingerprints and of what they are made from. With another number, two records can't be compared, and the person is
#: asked once. With the same one, a changed way to make them would name files that nobody changed.
_SCHEMA = 1


def _own(path, node):
    """Each file and folder at ``path`` with a fingerprint of its own, and None for one that isn't there. A folder's leaves
    out what is in it."""
    links, inner = [], node
    while inner["kind"] == "symlink":
        links.append(inner["target"])
        inner = inner["content"]
    yield path, None if node["kind"] == "absent" else _digest(_json(
        [links, {key: value for key, value in inner.items() if key != "entries"}]))
    for name, child in inner.get("entries", {}).items():
        if not _the_finders(name, child):
            yield from _own(os.path.join(path, name), child)


def exact_account(node):
    """A native account has no automatic plugin or permission-consent exceptions."""
    return {"settings": {_EXACT_FILE: _digest(_json(node))}, "ours": {}}


def account(content, plugins, marketplaces):
    """Each setting of a Claude account with its fingerprint, and a list, such as one of permission rules, with one for each
    entry. ``ours``: the entries that a start of ours makes there by itself, for the plugins and marketplaces that the teams
    declare for the bots of this account. A file that can't be read as settings has no render to be kept in."""
    ours = {_key("enabledPlugins"): _entries({name: True for name in plugins}),
            _key("extraKnownMarketplaces"): _entries(marketplaces)}
    held = json.loads(content) if content else {}
    rules = held.pop("permissions") if isinstance(held.get("permissions"), dict) else {}
    return {"settings": {
        **{_key(name): _entries(value) if isinstance(value, dict) and _key(name) in ours else _digest(_json(value))
           for name, value in held.items()},
        **{_key("permissions", name): _entries(value) if isinstance(value, list) else _digest(_json(value))
           for name, value in rules.items()}}, "ours": ours}


def _entries(value):
    return sorted({_digest(_json(entry)) for entry in (value.items() if isinstance(value, dict) else value)})


def kept(external, leads, accounts, bots, places=()):
    """What goes into a render, and from there into the record of a publication. ``external`` has the state of each file
    outside the package as settings are compared by it, ``leads`` where a mount or another choice of the computer leads (None:
    a mount that is left out or can't be followed), ``bots`` the account's file of each bot, and ``places`` where a file is
    looked for that is read only if it is there."""
    files, leads = {}, dict(leads)
    for path, (_, state) in external.items():
        if path not in accounts:
            files.update(_own(path, state["node"]))
            leads[path] = state["resolved"]
    for path in places:
        files.setdefault(path, None)
    return {"schema": _SCHEMA, "files": files, "leads": leads, "bots": bots, "accounts": {
        path: {"leads": external[path][1]["resolved"], **found} for path, found in accounts.items()}}


@dataclass(frozen=True)
class Changes:
    files: list[str]
    accounts: list[dict]
    #: Bots whose account is another one than before.
    moved: list[str]

    def __bool__(self):
        return bool(self.files or self.accounts or self.moved)


def changes(was, now) -> Changes | None:
    """What changed between two of these, or None when they can't be compared: an earlier version kept none."""
    if not was or not now or was.get("schema") != now["schema"]:
        return None
    old, new = was["files"], now["files"]
    files = {path for path in old.keys() & new.keys() if old[path] != new[path]}
    files |= {path for path in was["leads"].keys() & now["leads"].keys() if was["leads"][path] != now["leads"][path]}
    # Only in one of them: it came or went when both read the folder it is in.
    both = (old.keys() & new.keys()) - files
    files |= {path for path in old.keys() ^ new.keys() if (old.get(path) or new.get(path)) and os.path.dirname(path) in both}
    accounts, moved = [], [bot for bot, path in now["bots"].items() if bot in was["bots"] and (
        was["bots"][bot] != path or was["accounts"][path]["leads"] != now["accounts"][path]["leads"])]
    for path, found in sorted(now["accounts"].items()):
        before = was["accounts"].get(path)
        if not before or before["leads"] != found["leads"]:
            continue
        if rows := _settings(before["settings"], found["settings"], _ours(before, found)):
            bots = sorted(bot for bot, own in now["bots"].items() if own == path)
            accounts.append({"file": path, "bots": bots, "settings": rows})
    return Changes(sorted(files), accounts, sorted(moved))


def unasked(was, now):
    """``now`` with each account that changed as it was in ``was``, for a publication that asked nobody about it, such as that
    of a new team. So the next update still names what changed."""
    found, accounts = changes(was, now), dict(now["accounts"])
    for path in [row["file"] for row in found.accounts] if found else ():
        accounts[path] = {**was["accounts"][path], "ours": _ours(was["accounts"][path], accounts[path])}
    return {**now, "accounts": accounts}


def _ours(before, after):
    """What a start makes in an account's file by what either of two versions or publications declares."""
    return {key: sorted({*own, *before["ours"].get(key, ())}) for key, own in after["ours"].items()}


def _settings(was, now, ours):
    rows = []
    for key in (was.keys() | now.keys()) - _ANSWERED:
        before, after = was.get(key), now.get(key)
        lists = all(isinstance(side, list | None) for side in (before, after))
        if lists:
            came, went = set(after or ()) - set(before or ()) - set(ours.get(key, ())), set(before or ()) - set(after or ())
        if before == after or lists and not came and not went:
            continue
        rows.append({"setting": _NAMES.get(key, "another setting"),
                     "state": "new" if before is None else "gone" if after is None else "changed",
                     **({"came": len(came), "went": len(went)} if lists else {})})
    return sorted(rows, key=lambda row: [str(value) for value in row.values()])


def _written(text):
    """As it can be shown: a file's name that is no UTF-8 has halves of a character, and no terminal can be written one."""
    return visible(text.encode("utf-8", "backslashreplace").decode())


def account_line(row):
    """What changed in one account's file, for a person. No value is in it."""
    def says(setting):
        counts = " and ".join(f"{setting[key]} {word}" for key, word in (("came", "new"), ("went", "gone")) if setting.get(key))
        return f"{setting['setting']} ({counts or setting['state']})"

    return _written(f"{row['file']}, used by {', '.join(row['bots'])}: {', '.join(map(says, row['settings']))}.")


def for_review(found: Changes):
    """What the review of a settings change says of these files, as lines for a person."""
    return {"accounts": [account_line(row) for row in found.accounts],
            "files": [_written(path) for path in found.files[:_LISTED]], "more": len(found.files[_LISTED:])}


def _some(names):
    """A few of ``names``, and of a very long one its end: what to do stands before them, and the updater keeps only so much
    of a reason."""
    more = len(names) - _NAMED
    shown = [name if len(name) <= _LONG else f"…{name[-_LONG:]}" for name in map(_written, names[:_NAMED])]
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def as_they_are(now):
    """Each account that a bot uses, with the settings in its file, for a person whose computer kept no fingerprints
    yet."""
    lines = []
    for path, found in sorted(now["accounts"].items()):
        said = sorted(_NAMES.get(key, "another setting") + (f" ({len(value)} in it)" if isinstance(value, list) else "")
                      for key, value in found["settings"].items() if key not in _ANSWERED)
        where = path if found["leads"] == path else f"{path}, which leads to {found['leads']}"
        bots = ", ".join(sorted(bot for bot, own in now["bots"].items() if own == path))
        lines.append(_written(f"{where}, used by {bots}: {', '.join(said) or 'no settings'}."))
    return lines


def begins(*, account):
    return ACCOUNT_CHANGED if account else FILES_CHANGED


_ASKS = "To see what to look at and go on, run claudlobby host update apply in your own terminal."


def untold(*, account):
    """The same, where the last update kept one fingerprint for all of these files together."""
    return (f"{begins(account=account)} The last update here kept no list that this version can compare, "
            f"so nobody can say what changed. {_ASKS}")


#: The same, where a person saw these files as they are and gave no yes.
NOT_TAKEN = ("nobody can say whether one of this computer's own files changed, and you didn't say yes to them as they are now. "
             "To see it again and answer, run claudlobby host update apply")


def _short(paths, root):
    return _some([path.removeprefix(f"{root}/") for path in paths])


def _left_out(kept):
    return sorted(path for path, leads in (kept or {"leads": {}})["leads"].items() if leads is None)


def why_left_out(was, now, root) -> str | None:
    """Why no command takes a mount that this render leaves out, and that the publication had or doesn't know: its bot would
    lose the folder, or never get it. One that was left out there too is no change."""
    before = _left_out(was)
    if left_out := [path for path in _left_out(now) if path not in before]:
        return (f"{FILES_CHANGED} A folder that a team mounts for a bot is left out: it leads out of your home folder, it can't "
                "be followed, or something else stands at its place. Put that right, or take the mount out of the team's file. "
                f"Then run claudlobby config apply. Left out: {_short(left_out, root)}.")


def why_unproven(now, root) -> str | None:
    """The same as `untold`, where a mount is left out: an earlier version then kept nothing at all of a publication."""
    if left_out := _left_out(now):
        return ("A folder that a team mounts for a bot is left out, and the last update here kept nothing of this computer's "
                f"own files then. So nobody can say whether one of them changed. {_ASKS} Left out: {_short(left_out, root)}.")


def named(found: Changes, root):
    """The files that changed, and first the bots whose account is another one."""
    return _short([*found.moved, *(row["file"] for row in found.accounts), *found.files], root)


def why_refused(found: Changes, root) -> str:
    """Which files changed, and the one way on: the same words for every command that takes a version."""
    if found.moved:
        return (f"{ACCOUNT_CHANGED} The account of {_some(found.moved)} is another one than at the last update. "
                "Verify the original account and policy before retrying.")
    if found.accounts:
        return (f"{ACCOUNT_CHANGED} Look at it, then run claudlobby config apply in your own terminal. It shows what changed "
                f"and asks once. Changed: {named(found, root)}.")
    return (f"{FILES_CHANGED} Use claudlobby config apply only to review changes you intend to publish. "
            f"Changed: {named(found, root)}.")
