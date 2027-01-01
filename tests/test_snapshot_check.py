"""The check of a committed configuration: what it refuses, and what one process does not work out twice (#3347).

One small snapshot holds every kind of native unit and of owned output. Each case damages
one thing in it, seals it again, and names the refusal, so a condition that is dropped or
weakened turns its case red. The reads at the end share one process.
"""

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

from claudlobby import active_config
from claudlobby.config import telegram_channel_rel
from claudlobby.config_plan import PlanError
from claudlobby.standalone.installation import Installation
from claudlobby.runtime_admission import wrap_unit_argv

REVISION = "a" * 40
BOTS = {"manager": {"expertise": ["orchestration"]},
        "worker": {"expertise": ["engineering"], "telegram": {"handle": "example_worker_bot"},
                   "projects": [{"name": "app", "origin": {"local": "~/code/app"}}]}}


def _file(name, mode=0o644):
    return {"mode": mode, "sha256": hashlib.sha256(name.encode()).hexdigest()}


def _unit(folder, name, env, *, scope, working, fleet=None, bot=None):
    stem, _, suffix = name.rpartition(".")
    plain = suffix == "timer" or stem.endswith("@")
    phase, mode = ("bots", "exec") if scope == "bot" else ("producers", "oneshot")
    argv = [] if plain else list(wrap_unit_argv(env, unit=stem, phase=phase, mode=mode, argv=["/bin/true", stem]))
    return {"source": str(folder / name), "scope": scope, "phase": phase, "working_directory": str(working),
            "environment": dict(env), "fleet": fleet, "bot": bot, "enroll": True,
            "admission": None if plain else {"kind": "git-native-v1", "unit": stem, "mode": mode, "argv": argv,
                                             "command": ["/bin/true", stem]},
            "service": stem + ".service" if suffix == "timer" else None,
            "platform": "Darwin" if suffix == "plist" else "Linux", **_file(name)}


@pytest.fixture
def built(tmp_path, monkeypatch):
    """The snapshot, not sealed yet, and its installation."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    monkeypatch.setattr(active_config, "_passed", None, raising=False)
    root = tmp_path / "data"
    installation = Installation(tmp_path / "installation", root)
    (root / "state").mkdir(parents=True)
    (root / "state/host-uid").write_text("host_" + "1" * 32 + "\n")
    (root / "state/host-uid").chmod(0o600)
    home = root / "local/example"
    env = {"CLAUDLOBBY_ROOT": str(root), "CLAUDLOBBY_INSTALLATION": str(installation.directory),
           "CLAUDLOBBY_CLI": str(installation.cli), "CLAUDLOBBY_NATIVE_DIR": str(installation.native),
           "CLAUDLOBBY_LIBRARY_DIR": str(installation.source / "library")}
    own = {**env, "FLEET_ROOT": str(home)}
    host, timers, worker = root / "runtime/_host", home / "runtime/fleet/timers", home / "runtime/bots/worker"
    job, pulse, unit = "com.example.host.disk", "com.example.pulse", "com.example.worker"
    units = [_unit(host / "timers", f"{job}.{end}", env, scope="host", working=root) for end in ("plist", "service", "timer")]
    units += [_unit(timers, name, own, scope="fleet", working=root, fleet="example")
              for name in (f"{pulse}.plist", f"{pulse}.service", f"{pulse}.timer", "com.example.job-failed@.service")]
    units += [_unit(worker, f"{unit}.{end}", own, scope="bot", working=worker, fleet="example", bot="worker")
              for end in ("plist", "service")]

    def tree(folder, *names):
        return {"target": str(folder), "state": {"kind": "tree", "mode": 0o755, "files": {name: _file(name) for name in names}}}

    def one(path, kind="file", **state):
        return {"target": str(path), "state": {"kind": kind, **(_file(Path(path).name) if kind == "file" else state)}}

    outputs = [
        tree(host / "timers", *(f"{job}.{end}" for end in ("plist", "service", "timer"))),
        tree(timers, f"{pulse}.plist", f"{pulse}.service", f"{pulse}.timer", "com.example.job-failed@.service"),
        tree(worker / ".claude/skills", "example/SKILL.md"), one(worker / f"{unit}.plist"), one(worker / f"{unit}.service"),
        one(host / "bot-handles"), one(host / "mention-allowlist"), one(home / "runtime/composed.json"),
        one(worker / "CLAUDE.md"), one(worker / "tools/example/run"), one(worker / "data/events", "directory", mode=0o700),
        one(worker / ".cli/bin/claudlobby", "symlink", target=str(installation.cli)), one(worker / ".gitconfig", "absent"),
        one(home / "shared/decisions", "directory", mode=0o755),
        one(tmp_path / "home" / telegram_channel_rel("example_worker_bot") / "access.json"),
    ]
    actor = {"manager": "actor_" + "3" * 32, "worker": "actor_" + "4" * 32}
    return {"schema": 1, "data_root": str(root), "installation": str(installation.directory),
            "source": str(installation.source), "revision": REVISION,
            "supervision": {"manager": "Linux", "domain": "", "directory": str(tmp_path / "units")},
            "fleets": {"example": {"manifest": str(home / "fleet.yaml"), "projects": None, "fleet": json.dumps({"fleet": {
                "name": "example", "manager": "manager", "service_prefix": "com.example", "system_defaults": False, "bots": BOTS}})}},
            "identities": {"schema": 1, "host_uid": "host_" + "1" * 32, "fleets": {"example": {
                "fleet_uid": "fleet_" + "2" * 32, "manager": "manager", "manager_uid": actor["manager"], "bots": actor}}},
            "owned_outputs": outputs, "units": units}, installation


def _seal(snapshot):
    snapshot["fingerprint"] = active_config._fingerprint(snapshot)
    return snapshot


def _named(rows, key, end):
    row, = (row for row in rows if row[key].endswith(end))
    return row


def _own(s, end):
    return _named(s["owned_outputs"], "target", end)


def _row(s, end):
    return _named(s["units"], "source", end)


def _put(end, **fields):
    """These fields of one unit's row."""
    return lambda s: _row(s, end).update(fields)


def _entry(**fields):
    """These fields of the worker's Git entry."""
    return lambda s: _row(s, "worker.service")["admission"].update(fields)


def _argv(at, value):
    return lambda s: _row(s, "worker.service")["admission"]["argv"].__setitem__(at, value)


def _env(end, key, value):
    return lambda s: _row(s, end)["environment"].__setitem__(key, value)


def _drop(rows, key, end):
    return lambda s: s[rows].remove(_named(s[rows], key, end))


def _place(**fields):
    return lambda s: s["supervision"].update(fields)


def _add(where, kind="file"):
    """One more output, at a path below the data folder."""
    state = {"file": {"kind": "file", **_file("x")}, "directory": {"kind": "directory", "mode": 0o755}}[kind]
    return lambda s: s["owned_outputs"].append({"target": os.path.join(s["data_root"], where), "state": dict(state)})


def _beside(s, *parts):
    """A path beside the data folder; the home folder is there too."""
    return os.path.join(os.path.dirname(s["data_root"]), *parts)


def _state(value):
    return lambda s: _own(s, "/CLAUDE.md").update(state=value)


def _tree(files):
    return lambda s: _own(s, "/skills")["state"].update(files=files)


def _manifest(where):
    return lambda s: s["fleets"]["example"].update(manifest=os.path.join(s["data_root"], where))


def _link(s, link, target):
    """Where the disk leads one folder elsewhere."""
    link, target = Path(s["data_root"], link), Path(s["data_root"], target)
    target.mkdir(parents=True, exist_ok=True)
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target, target_is_directory=True)


def _home_in_the_installation(s):
    """The one owned output outside the data then lies in the installation."""
    os.environ["HOME"] = s["installation"]  # the fixture puts the old value back
    _own(s, "/access.json").update(target=os.path.join(s["installation"], telegram_channel_rel("example_worker_bot"), "access.json"))


def _timer_of_another_bot(s):
    row = deepcopy(_row(s, "worker.service"))
    s["units"].append({**row, "source": row["source"].replace(".service", ".timer"), "bot": "manager",
                       "admission": None, "service": "com.example.worker.service"})


def _second_spelling(s):
    row = deepcopy(_own(s, "/com.example.worker.service"))
    row["target"] = row["target"].replace("/com.example.worker.service", "//com.example.worker.service")
    s["owned_outputs"].append(row)


BOT, TIMERS = "local/example/runtime/bots/worker", "local/example/runtime/fleet/timers"
REFUSALS = {
    "provenance differs": {
        "a field too many": lambda s: s.update(more=1), "a field missing": lambda s: s.pop("units"),
        "schema as a flag": lambda s: s.update(schema=True), "another schema": lambda s: s.update(schema=2),
        "another data root": lambda s: s.update(data_root="/x"), "another installation": lambda s: s.update(installation="/x"),
        "another source": lambda s: s.update(source="/x"), "no revision": lambda s: s.update(revision=None),
        "a short revision": lambda s: s.update(revision="abc")},
    "native placement is invalid": {
        "no table": lambda s: s.update(supervision=None), "a field too many": _place(more=1), "another manager": _place(manager="BSD"),
        "no path": _place(directory=7), "a domain on Linux": _place(domain="gui/1"), "a foreign domain": _place(manager="Darwin", domain="gui/x")},
    "native placement is redirected or overlaps": {
        "relative": _place(directory="units"),
        "redirected": lambda s: (_link(s, "../linked", "../real"), s["supervision"].update(directory=os.path.join(os.path.dirname(s["data_root"]), "linked"))),
        "in the installation": lambda s: s["supervision"].update(directory=s["installation"] + "/units"),
        "in the data": lambda s: s["supervision"].update(directory=s["data_root"] + "/units")},
    "no frozen fleet table": {"a list": lambda s: s.update(fleets=[])},
    "invalid fleet name": {"empty": lambda s: s["fleets"].update({"": s["fleets"]["example"]}),
                           "a number": lambda s: s.update(fleets={1: s["fleets"]["example"]})},
    "invalid frozen inputs": {
        "a field too many": lambda s: s["fleets"]["example"].update(more=1), "no table": lambda s: s["fleets"].update(example=None),
        "a project's folder through a link": lambda s: _link(s, "../home/code", "elsewhere"),
        "no manifest": lambda s: s["fleets"]["example"].update(manifest=None), "no text": lambda s: s["fleets"]["example"].update(fleet=None),
        "projects as a table": lambda s: s["fleets"]["example"].update(projects={}),
        "text that does not parse": lambda s: s["fleets"]["example"].update(fleet="fleet: [")},
    "active fleet directory is redirected": {
        "relative": lambda s: s["fleets"]["example"].update(manifest="local/example/fleet.yaml"),
        "another file name": _manifest("local/example/team.yaml"), "with ..": _manifest("local/x/../example/fleet.yaml"),
        "through a link": lambda s: (_link(s, "local/alias", "local/example"), _manifest("local/alias/fleet.yaml")(s)),
        "in the state store": _manifest("state/example/fleet.yaml"), "in a runtime folder": _manifest("local/runtime/example/fleet.yaml"),
        "in the installation": lambda s: s["fleets"]["example"].update(manifest=s["installation"] + "/example/fleet.yaml")},
    "declares another fleet": {"renamed": lambda s: s.update(fleets={"other": s["fleets"]["example"]})},
    "ownership is invalid": {
        "a table": lambda s: s.update(owned_outputs={}), "an entry that is no table": lambda s: s["owned_outputs"].append(None),
        "a field too many": lambda s: s["owned_outputs"][0].update(more=1), "a target that is no path": lambda s: s["owned_outputs"][0].update(target=7),
        "a relative target": lambda s: s["owned_outputs"][0].update(target="x"),
        "a target twice": lambda s: s["owned_outputs"].append(deepcopy(s["owned_outputs"][0])),
        "a state that is no table": _state([]), "an unknown kind": _state({"kind": "pipe"}), "a state without its hash": _state({"kind": "file", "mode": 0o644}),
        "a mode as text": _state({"kind": "directory", "mode": "755"}), "a mode beyond 777": _state({"kind": "directory", "mode": 0o4755}),
        "a link to nothing": _state({"kind": "symlink", "target": ""}), "a link that is no text": _state({"kind": "symlink", "target": 7}),
        "a hash that is no text": _state({"kind": "file", "mode": 0o644, "sha256": 7}), "a short hash": _state({"kind": "file", "mode": 0o644, "sha256": "ab"}),
        "a tree without a table": _tree([]), "a tree file without a name": _tree({"": _file("x")}), "a tree file .": _tree({".": _file("x")}),
        "a tree file with a number for a name": _tree({7: _file("x")}),
        "an absolute tree file": _tree({"/x": _file("x")}), "a tree file with ..": _tree({"a/../x": _file("x")}),
        "a tree file spelled otherwise": _tree({"a//x": _file("x")}), "a tree file with a backslash": _tree({"a\\x": _file("x")}),
        "a tree file that is no table": _tree({"x": 7}), "a tree file with a field too many": _tree({"x": {**_file("x"), "more": 1}}),
        "a tree file with a short hash": _tree({"x": {"mode": 0o644, "sha256": "ab"}})},
    "ownership escapes generated destinations": {
        "with ..": _add(f"{TIMERS}/../timers/x"), "ending in ..": _add(f"{TIMERS}/.."), "in the installation": _home_in_the_installation,
        "through a link": lambda s: (_link(s, f"{BOT}/tools/linked", "elsewhere"), _add(f"{BOT}/tools/linked/x")(s)),
        "the state store": _add("state/owner/grants.json"), "outside the data": lambda s: _add(_beside(s, "elsewhere/x"))(s),
        "below a generated file": _add("local/example/runtime/composed.json/x"), "below the bot handles": _add("runtime/_host/bot-handles/x"),
        "below the mention list": _add("runtime/_host/mention-allowlist/x"), "beside the host timers": _add("runtime/_host/other"),
        "shared docs as a file": _add("local/example/shared/knowledge"), "below shared docs": _add("local/example/shared/knowledge/x", "directory"),
        "channel access as a folder": lambda s: _own(s, "/access.json").update(state={"kind": "directory", "mode": 0o755}),
        "channel access of a bot without a channel": lambda s: _add(_beside(s, "home", telegram_channel_rel("None"), "access.json"))(s),
        "a bot's folder as a file": _add(BOT), "a bot's other folder": _add(f"{BOT}/elsewhere", "directory"),
        "a bot's memory": _add(f"{BOT}/memory/x"), "a bot's data as a file": _add(f"{BOT}/data"), "a bot's other settings": _add(f"{BOT}/.claude/x"),
        "below a bot's own file": _add(f"{BOT}/bot.conf/x"), "a bot nobody declared": _add("local/example/runtime/bots/nobody/CLAUDE.md")},
    "native units are invalid": {"a table": lambda s: s.update(units={})},
    "native unit fields are invalid": {"no table": lambda s: s["units"].append(None), "a field too many": _put("worker.service", more=1)},
    "native unit identity is invalid": {
        "no path": _put("worker.service", source=7), "relative": _put("worker.service", source="x/com.example.worker.service"),
        "with ..": lambda s: _row(s, "worker.service").update(source=_row(s, "worker.service")["source"].replace("/com.", "/../worker/com.")),
        "twice": lambda s: s["units"].append(deepcopy(_row(s, "worker.service"))),
        "no working folder": _put("worker.service", working_directory=None), "a relative working folder": _put("worker.service", working_directory="x"),
        "a working folder with ..": lambda s: _row(s, "worker.service").update(working_directory=_row(s, "worker.service")["working_directory"] + "/../worker"),
        "another platform": _put("worker.service", platform="BSD"), "another scope": _put("pulse.service", scope="house"),
        "another phase": _put("pulse.service", phase="later"), "a bot outside its phase": _put("worker.service", phase="producers"),
        "enrolled as a number": _put("pulse.service", enroll=1), "a mode as text": _put("pulse.service", mode="644"),
        "a mode beyond 777": _put("pulse.service", mode=0o4644), "a hash that is no text": _put("pulse.service", sha256=7),
        "a short hash": _put("pulse.service", sha256="ab"), "no environment": _put("pulse.service", environment=None),
        "an environment value that is no text": _env("pulse.service", "X", 1), "a release": _env("pulse.service", "CLAUDLOBBY_RELEASE_ID", "x"),
        "an artifact": _env("pulse.service", "CLAUDLOBBY_ARTIFACT_ID", "x")},
    "belongs to another installation": {name.lower(): _env("pulse.service", "CLAUDLOBBY_" + name, "/x")
                                        for name in ("ROOT", "INSTALLATION", "CLI", "NATIVE_DIR", "LIBRARY_DIR")},
    "fleet/bot binding is invalid": {
        "a fleet's without a fleet": _put("pulse.service", fleet=None), "a host's with a fleet": _put("disk.service", fleet="example"),
        "a fleet's with a bot": _put("pulse.service", bot="worker"), "a bot's without a bot": _put("worker.service", bot=None)},
    "timer has an invalid service binding": {
        "on Darwin": _put("pulse.timer", platform="Darwin"), "with an entry": _put("pulse.timer", admission={}),
        "for another service": _put("pulse.timer", service="com.example.other.service")},
    "native template is invalid": {
        "on Darwin": _put("failed@.service", platform="Darwin"), "with an entry": _put("failed@.service", admission={}),
        "with a service": _put("failed@.service", service="com.example.pulse.service")},
    "has no Git entry": {
        "a service on Darwin": _put("worker.service", platform="Darwin"), "a service that names one": _put("worker.service", service="x"),
        "none": _put("worker.service", admission=None), "a field too many": _entry(more=1), "another kind": _entry(kind="x")},
    "has an invalid Git entry": {"cut short": lambda s: _row(s, "worker.service")["admission"]["argv"].pop(0)},
    "command differs from its Git entry": {
        "another command line": _argv(0, "/x"), "another root": _argv(2, "/x"), "another unit": _argv(5, "x"), "another unit on both sides": lambda s: (_argv(5, "x")(s), _entry(unit="x")(s)),
        "another phase": _argv(7, "ingest"), "another unit beside it": _entry(unit="x"), "another mode beside it": _entry(mode="x"),
        "another command beside it": _entry(command=["/x"])},
    "timer has no matching native service": {
        "its service is gone": _drop("units", "source", "pulse.service"),
        "enrolled unlike its service": _put("pulse.timer", enroll=False), "another environment": _env("pulse.timer", "X", "1"),
        "another phase": _put("pulse.timer", phase="ingest"), "another fleet": _put("pulse.timer", fleet="nobody"),
        "another working folder": _put("pulse.timer", working_directory="/x"), "another scope": _put("pulse.timer", scope="host", fleet=None),
        "another bot": _timer_of_another_bot},
    "identity bindings are invalid": {
        "another host": lambda s: s["identities"].update(host_uid="host_" + "9" * 32),
        "a bot too few": lambda s: s["identities"]["fleets"]["example"].update(bots={"manager": "actor_" + "3" * 32})},
    "no declared fleet/bot": {
        "another fleet": _put("failed@.service", fleet="nobody"), "another bot": _put("worker.service", bot="nobody")},
    "another fleet root": {"another folder": _env("failed@.service", "FLEET_ROOT", "/x")},
    "escapes its declared owner": {
        "a fleet's in another folder": lambda s: _row(s, "failed@.service").update(source=s["data_root"] + "/" + BOT + "/com.example.job-failed@.service"),
        "a host's in a fleet's folder": lambda s: [_row(s, f"disk.{end}").update(source=f"{s['data_root']}/{TIMERS}/com.example.host.disk.{end}")
                                                   for end in ("plist", "service", "timer")],
        "a bot's in another bot's folder": _put("worker.service", bot="manager"),
        "another working folder": _put("failed@.service", working_directory="/x")},
    "differs from its owned generated bytes": {
        "another hash": _put("worker.service", sha256="0" * 64), "another mode": _put("worker.service", mode=0o600),
        "a file nobody owns": _drop("owned_outputs", "target", "worker.service"),
        "a folder in its place": lambda s: _own(s, "worker.service").update(state={"kind": "absent"}),
        "another hash inside a tree": _put("failed@.service", sha256="0" * 64),
        "a file its tree lacks": lambda s: _own(s, "fleet/timers")["state"]["files"].pop("com.example.job-failed@.service"),
        "owned twice, by a tree and alone": lambda s: s["owned_outputs"].append(
            {"target": f"{s['data_root']}/{TIMERS}/com.example.job-failed@.service", "state": {"kind": "file", **_file("com.example.job-failed@.service")}}),
        "owned twice, spelled in two ways": _second_spelling},
}


@pytest.mark.parametrize("place", [None, ("Linux", ""), ("Darwin", f"gui/{os.getuid()}"), ("Darwin", f"user/{os.getuid()}")])
def test_the_whole_snapshot_passes(built, place):
    """Units with a file of their own and units inside a tree, every kind of output, and each native placement."""
    snapshot, installation = built
    if place is None:
        del snapshot["supervision"]
    else:
        snapshot["supervision"].update(manager=place[0], domain=place[1])
    contexts = active_config._validate_snapshot(_seal(snapshot), installation, REVISION)
    assert set(contexts) == {"example"} and set(contexts["example"].fleet.bots) == set(BOTS)


@pytest.mark.parametrize("said, change", [pytest.param(said, change, id=f"{said}: {name}")
                                          for said, cases in REFUSALS.items() for name, change in cases.items()])
def test_each_damage_is_refused(built, said, change):
    snapshot, installation = built
    change(snapshot)
    with pytest.raises(PlanError) as refused:
        active_config._validate_snapshot(_seal(snapshot), installation)
    assert said in str(refused.value)


def test_a_change_after_the_seal_and_another_revision_are_refused(built):
    snapshot, installation = built
    with pytest.raises(PlanError, match="provenance differs"):
        active_config._validate_snapshot(_seal(snapshot), installation, "b" * 40)
    snapshot["units"].pop()
    with pytest.raises(PlanError, match="fingerprint differs"):
        active_config._validate_snapshot(snapshot, installation)
    with pytest.raises(PlanError, match="provenance differs"):
        active_config._validate_snapshot(None, installation)


@pytest.fixture
def committed(built, monkeypatch):
    """The snapshot as the committed file, and how often this process ran the whole check."""
    snapshot, installation = built
    path = installation.data_root / "state/config.json"
    path.write_text(json.dumps(_seal(snapshot)))
    checks, check = [], active_config._validate_snapshot
    monkeypatch.setattr(active_config, "_validate_snapshot", lambda *a: checks.append(1) or check(*a))
    return path, installation, checks


def test_the_check_does_not_load_the_composer(committed, monkeypatch):
    """The check needs nothing of it, and a command that only reads should not pay for loading it."""
    _, installation, checks = committed
    monkeypatch.setitem(sys.modules, "claudlobby.composer", None)  # importing it fails now
    active_config.read_current_config(installation.data_root, installation=installation)
    assert len(checks) == 1


def test_a_second_read_in_one_process_is_not_checked_again(committed):
    path, installation, checks = committed

    def read(**kwargs):
        return active_config.read_current_config(installation.data_root, **{"installation": installation, **kwargs})

    first = read(revision=REVISION)
    first["units"].clear()
    first["fleets"]["example"]["fleet"] = "changed by its reader"
    second = read(max_bytes=10**6)
    assert second == json.loads(path.read_text()) and len(checks) == 1
    with pytest.raises(PlanError, match="provenance differs"):
        read(revision="b" * 40)
    with pytest.raises(PlanError, match="provenance differs"):
        read(installation=Installation(installation.directory.parent / "other", installation.data_root))
    (_, one), (_, two) = (active_config.read_current_snapshot(installation.data_root, installation=installation) for _ in range(2))
    assert one["example"].fleet == two["example"].fleet and one["example"].fleet is not two["example"].fleet
    assert len(checks) == 5  # contexts belong to their reader, so each of these two reads parsed its own


@pytest.mark.parametrize("change, said", [
    (lambda path, s: _link(s, "local/example/runtime/bots/worker/tools", "elsewhere"), "escapes generated destinations"),
    (lambda path, s: _link(s, "local/example", "elsewhere"), "active fleet directory is redirected"),
    (lambda path, s: _link(s, "../units", "elsewhere"), "native placement is redirected"),
    (lambda path, s: _link(s, "../home/code", "elsewhere"), "invalid frozen inputs"),
    (lambda path, s: os.environ.update(CLAUDE_CONFIG_DIR=_beside(s, "home/code")), "invalid frozen inputs"),
    (lambda path, s: (path.parent / "host-uid").write_text("host_" + "9" * 32 + "\n"), "identity bindings are invalid"),
    (lambda path, s: (path.parent / "host-uid").unlink(), "identity bindings are invalid"),
    (lambda path, s: os.environ.update(HOME="/elsewhere"), "escapes generated destinations"),
    (lambda path, s: path.write_text(json.dumps({**s, "units": []})), "fingerprint differs"),
], ids=["an output's folder", "the fleet's folder", "the units' folder", "a project's folder", "a protected folder", "another host", "no host", "another home", "another file"])
def test_what_changed_since_is_refused(committed, change, said):
    """The computer is asked again on every read; other bytes are another file."""
    path, installation, _ = committed
    snapshot = active_config.read_current_config(installation.data_root, installation=installation)
    change(path, snapshot)
    with pytest.raises(PlanError, match=said):
        active_config.read_current_config(installation.data_root, installation=installation)


def test_another_home_is_refused_for_a_team_without_a_local_project(committed):
    """Its bot's channel file lies in the home folder, and nothing else of the team asks for that folder."""
    path, installation, _ = committed
    snapshot = json.loads(path.read_text())
    team = json.loads(snapshot["fleets"]["example"]["fleet"])
    del team["fleet"]["bots"]["worker"]["projects"]
    snapshot["fleets"]["example"]["fleet"] = json.dumps(team)
    path.write_text(json.dumps(_seal(snapshot)))
    active_config.read_current_config(installation.data_root, installation=installation)
    os.environ["HOME"] = "/elsewhere"  # the fixture puts the old value back
    with pytest.raises(PlanError, match="escapes generated destinations"):
        active_config.read_current_config(installation.data_root, installation=installation)


def test_a_second_read_asks_the_computer_what_the_check_asked(committed, monkeypatch):
    """Every path looked at and every variable read by the whole check is looked at and read again."""
    _, installation, checks = committed
    asked = set()

    def note(owner, name, key):
        inner = getattr(owner, name)

        def outer(*args, **kwargs):
            asked.add((name, key(args)))
            return inner(*args, **kwargs)
        monkeypatch.setattr(owner, name, outer)

    def answers(read):
        asked.clear()
        read(installation.data_root, installation=installation)
        return set(asked)

    active_config.read_current_snapshot(installation.data_root, installation=installation)  # modules are loaded now
    for name in ("stat", "lstat", "readlink", "open"):
        note(os, name, lambda args: os.fspath(args[0]) if not isinstance(args[0], int) else "an open file")
    note(type(os.environ), "__getitem__", lambda args: args[1])
    whole, again = answers(active_config.read_current_snapshot), answers(active_config.read_current_config)
    assert len(checks) == 2 and whole - again == set()
    assert ("__getitem__", "CLAUDE_CONFIG_DIR") in again and any(str(where).endswith("home/code/app") for _, where in again)
