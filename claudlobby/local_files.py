"""What a publication keeps of the computer's own files, so that a later update can name the one that changed.

A render reads files that belong to no version: a team's library and templates, `~/.gitconfig`, the host settings, and
the `settings.json` of each Claude account that a bot uses. They say how a bot behaves, so no update takes a change of
one in unasked. Kept are the names of files and settings with a fingerprint for each, and never what is in them.

A file that only one of two versions reads is no change: a later version may read more than the one before it. What our own
starts write counts as given, by what the later of the two versions knows of it. So the record says what is in the file.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path

from .config_plan import _digest, _json, _the_finders
from .git_update import ACCOUNT_CHANGED, FILES_CHANGED
from .plain_words import visible

#: What an ordinary start of a bot enters in its Claude account's settings: `seed_permission_consent` in lib-common.sh.
ANSWERS = {"skipAutoPermissionPrompt": True, "skipDangerousModePermissionPrompt": True}

#: The settings that are named to a person. Any other name could be anything that somebody typed there.
_KNOWN = frozenset(f"permissions.{name}" for name in (
    "allow", "ask", "deny", "additionalDirectories", "defaultMode", "disableBypassPermissionsMode")) | {
    "apiKeyHelper", "attribution", "autoMemoryDirectory", "autoMemoryEnabled", "autoUpdatesChannel", "availableModels",
    "awsAuthRefresh", "awsCredentialExport", "cleanupPeriodDays", "disableAllHooks", "disabledMcpjsonServers", "effortLevel",
    "enableAllProjectMcpServers", "enabledMcpjsonServers", "enabledPlugins", "env", "extraKnownMarketplaces",
    "forceLoginMethod", "forceLoginOrgUUID", "hooks", "includeCoAuthoredBy", "language", "model", "otelHeadersHelper",
    "outputStyle", "permissions", "sandbox", "statusLine", "theme"}
_NAMED, _LISTED = 3, 20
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


def account(content, plugins, marketplaces):
    """Each setting of a Claude account by name with its fingerprint, and a list, such as one of permission rules, with one
    for each entry. ``ours``: the entries that a start of ours makes there by itself, for the plugins and marketplaces that the
    teams declare for the bots of this account. A file that can't be read as settings has no render to be kept in."""
    ours = {"enabledPlugins": _entries({name: True for name in plugins}), "extraKnownMarketplaces": _entries(marketplaces)}
    held = json.loads(content) if content else {}
    if isinstance(rules := held.get("permissions"), dict):
        del held["permissions"]
        held.update({f"permissions.{name}": value for name, value in rules.items()})
    return {"settings": {name: _entries(value) if isinstance(value, dict) and name in ours
                         or isinstance(value, list) and name.startswith("permissions.") else _digest(_json(value))
                         for name, value in held.items()}, "ours": ours}


def _entries(value):
    return sorted({_digest(_json(entry)) for entry in (value.items() if isinstance(value, dict) else value)})


def kept(external, mounts, accounts, bots):
    """What goes into a render, and from there into the record of a publication. ``external`` has the state of each file
    outside the package as settings are compared by it, ``bots`` the account's file of each bot."""
    files, leads = {}, dict(mounts)
    for path, (_, state) in external.items():
        if path not in accounts:
            files.update(_own(path, state["node"]))
            leads[path] = state["resolved"]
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
    users, moved = {}, []
    for bot, path in now["bots"].items():
        if bot not in was["bots"]:
            continue
        before, after = was["accounts"].get(was["bots"][bot]), now["accounts"][path]
        if was["bots"][bot] != path or before["leads"] != after["leads"]:
            moved.append(bot)
        elif rows := _settings(before["settings"], after["settings"], after["ours"]):
            users.setdefault(path, (rows, []))[1].append(bot)
    return Changes(sorted(files), [{"file": path, "bots": sorted(bots), "settings": rows}
                                   for path, (rows, bots) in sorted(users.items())], sorted(moved))


def _settings(was, now, ours):
    rows = []
    for name in sorted((was.keys() | now.keys()) - ANSWERS.keys()):
        before, after = was.get(name), now.get(name)
        lists = all(isinstance(side, list | None) for side in (before, after))
        if lists:
            came, went = set(after or ()) - set(before or ()) - set(ours.get(name, ())), set(before or ()) - set(after or ())
        if before == after or lists and not came and not went:
            continue
        rows.append({"setting": name if name in _KNOWN else "another setting",
                     "state": "new" if before is None else "gone" if after is None else "changed",
                     **({"came": len(came), "went": len(went)} if lists else {})})
    return rows


def account_line(row):
    """What changed in one account's file, for a person. No value is in it."""
    def says(setting):
        counts = " and ".join(f"{setting[key]} {word}" for key, word in (("came", "new"), ("went", "gone")) if setting.get(key))
        return f"{setting['setting']} ({counts or setting['state']})"

    return visible(f"{row['file']}, used by {', '.join(row['bots'])}: {', '.join(map(says, row['settings']))}.")


def for_review(found: Changes):
    """What the review of a settings change says of these files, as lines for a person."""
    return {"accounts": [account_line(row) for row in found.accounts],
            "files": [visible(path) for path in found.files[:_LISTED]], "more": len(found.files[_LISTED:])}


def _some(names):
    more = len(names) - _NAMED
    return visible(", ".join(names[:_NAMED]) + (f" and {more} more" if more > 0 else ""))


def as_they_are(now):
    """Each Claude account that a bot uses, with the settings in its file, for a person whose computer kept no fingerprints
    yet."""
    lines = []
    for path, found in sorted(now["accounts"].items()):
        said = [(name if name in _KNOWN else "another setting") + (f" ({len(value)} in it)" if isinstance(value, list) else "")
                for name, value in sorted(found["settings"].items()) if name not in ANSWERS]
        where = path if found["leads"] == path else f"{path}, which leads to {found['leads']}"
        bots = ", ".join(sorted(bot for bot, own in now["bots"].items() if own == path))
        lines.append(visible(f"{where}, used by {bots}: {', '.join(said) or 'no settings'}."))
    return lines


def begins(*, account):
    return ACCOUNT_CHANGED if account else FILES_CHANGED


def untold(*, account):
    """The same, where the last update kept one fingerprint for all of these files together."""
    return (f"{begins(account=account)} The last update here kept no list that this version can compare, "
            "so nobody can say what changed. To see what to look at and go on, run claudlobby host update apply in your own "
            "terminal. It asks once.")


def why_refused(found: Changes, root) -> str:
    """Which files changed, and the one way on: the same words for every command that takes a version."""
    def name(path):
        return str(Path(path).relative_to(root)) if Path(path).is_relative_to(root) else path

    if found.moved:
        return (f"{ACCOUNT_CHANGED} The account of {_some(found.moved)} is another one than at the last update. "
                "Verify the original account and policy before retrying.")
    if found.accounts:
        files = [row["file"] for row in found.accounts] + [name(path) for path in found.files]
        return (f"{ACCOUNT_CHANGED} Changed: {_some(files)}. Look at it, then run claudlobby config apply in your own "
                "terminal. It shows what changed and asks once.")
    return (f"{FILES_CHANGED} Changed: {_some([name(path) for path in found.files])}. "
            "Use claudlobby config apply only to review changes you intend to publish.")
