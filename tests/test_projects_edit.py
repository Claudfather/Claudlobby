"""Adding or removing a team's git project through the reviewed updater (claudlobby/projects_edit.py)."""

from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import projects_edit as edit
from claudlobby.config import GitProject
from claudlobby.config_plan import ConfigChange
from claudlobby.mission_edit import MissionReceiptMissing, mission_status, replace_mission

REPO = Path(__file__).resolve().parents[1]
#: The approval's label: the computer run passes its card's; no grant stands behind it.
LABEL = "workspace-card:" + "0" * 64


def _origin(name):
    return str(Path.home().resolve() / "claudfather-projects" / f"{name}.git")


def _add(name):
    return {"op": "add", "name": name, "origin": {"local": _origin(name)}}


def _remove(name):
    return {"op": "remove", "name": name, "origin": {"local": _origin(name)}}


def _started(*names):
    """The team file a project-team start writes (commands/setup.py _template_content)."""
    document = yaml.safe_load((REPO / "examples/teams/project-team/fleet.yaml").read_bytes())
    document["fleet"]["defaults"]["projects"] = [
        {"name": name, "origin": {"local": _origin(name)}, "merge": "ask"} for name in names]
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode()


def _listed(content):
    return yaml.safe_load(content)["fleet"]["defaults"]["projects"]


def _refused(code, call, *args, **kwargs):
    with pytest.raises(edit.ProjectsRefused) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code, caught.value.code
    return caught.value


# The splice.

@pytest.mark.parametrize("variant", ["started", "after a mission edit", "crlf"])
def test_add_then_remove_changes_only_the_list(variant):
    source = _started("first-project")
    if variant == "after a mission edit":
        source = replace_mission(source, "Keep the sample shop working", "team")
    elif variant == "crlf":
        source = source.replace(b"\n", b"\r\n")
    added = edit.splice_projects(source, _add("second-project"))
    item = {"name": "second-project", "origin": {"local": _origin("second-project")}, "merge": "ask"}
    assert _listed(added) == [*_listed(source), item]
    newline = b"\r\n" if variant == "crlf" else b"\n"
    line = b'    - {"name": "second-project", "origin": {"local": "' + _origin("second-project").encode() + b'"}, "merge": "ask"}'
    # The item goes at the dash column, just before the next key, and nothing else moves.
    assert line + newline + b"    tool_permissions:" in added
    assert added.replace(line + newline, b"") == source
    assert added.count(b"\r\n") == (source.count(b"\r\n") + 1 if variant == "crlf" else 0)
    # Removing it again gives the original bytes back.
    assert edit.splice_projects(added, _remove("second-project")) == source
    first = edit.splice_projects(added, _remove("first-project"))
    assert _listed(first) == [item]
    expected = yaml.safe_load(source)
    expected["fleet"]["defaults"]["projects"] = [item]
    assert yaml.safe_load(first) == expected


_COMMENTED = """\
fleet:
  defaults:
    projects:
    - name: one
      origin:
        local: /home/example/one.git
      merge: ask  # one
    # about two
    - name: two
      origin: {local: /home/example/two.git}
    # trailing
    tool_permissions:
      deny: []
  bots: {}
"""


def test_comments_and_the_next_key_stay_where_they_are():
    text = _COMMENTED.encode()
    added = edit.splice_projects(text, {"op": "add", "name": "three", "origin": {"local": "/home/example/three.git"}})
    assert added == text.replace(b"    # trailing\n", b'    - {"name": "three", "origin": {"local": "/home/example/three.git"}, '
                                                       b'"merge": "ask"}\n    # trailing\n')
    removed = edit.splice_projects(text, {"op": "remove", "name": "two", "origin": {"local": "/home/example/two.git"}})
    assert removed == text.replace(b"    - name: two\n      origin: {local: /home/example/two.git}\n", b"")
    first = edit.splice_projects(text, {"op": "remove", "name": "one", "origin": {"local": "/home/example/one.git"}})
    assert first.startswith(b"fleet:\n  defaults:\n    projects:\n    # about two\n    - name: two\n")
    # A file without a final newline still ends its added item on its own line.
    tail = edit.splice_projects(b"fleet:\n  defaults:\n    projects:\n    - {name: one, origin: {local: /a.git}}",
                                {"op": "add", "name": "two", "origin": {"local": "/b.git"}})
    assert [item["name"] for item in _listed(tail)] == ["one", "two"]


_ITEM = "{name: one, origin: {local: /home/example/one.git}}"


@pytest.mark.parametrize("text,code", [
    (f"fleet:\n  defaults:\n    projects: [{_ITEM}]\n", "team_file_edited"),
    (f"fleet:\n  defaults:\n    projects: &listed\n    - {_ITEM}\n", "team_file_edited"),
    (f"fleet:\n  shared: &item {_ITEM}\n  defaults:\n    projects:\n    - *item\n", "team_file_edited"),
    (f"fleet:\n  defaults:\n    projects:\n    - &item {_ITEM}\n  copy: *item\n", "team_file_edited"),
    (f"fleet:\n  defaults:\n    projects:\n    - {_ITEM}\n  bots:\n    lead:\n      projects: []\n", "bot_projects"),
    (f"fleet:\n  defaults:\n    projects:\n    - {_ITEM}\n  bots: {{lead: {{projects: [{_ITEM}]}}}}\n", "bot_projects"),
    ("fleet:\n  defaults:\n    projects: []\n", "not_a_project_team"),
    ("fleet:\n  defaults:\n    projects:\n", "not_a_project_team"),
    ("fleet:\n  defaults: {}\n", "not_a_project_team"),
    ("fleet:\n  name: sample\n", "not_a_project_team"),
    ("fleet:\n  defaults:\n    projects: one\n", "team_file_edited"),
    ("fleet:\n  defaults:\n    projects:\n    - one\n", "team_file_edited"),
    (f"fleet:\n  defaults:\n    projects:\n    - {_ITEM}\n  defaults: {{}}\n", "team_file_edited"),
    (f"fleet:\n  defaults:\n    projects:\n    - {_ITEM}\n    projects:\n    - {_ITEM}\n", "team_file_edited"),
    ("fleet:\n  defaults:\n    projects:\n    - {name: one, name: two, origin: {local: /a.git}}\n", "team_file_edited"),
    (f"fleet:\n  defaults:\n    projects:\n    - {_ITEM}\nfleet: {{}}\n", "team_file_edited"),
])
def test_the_splice_refuses_a_list_it_cannot_prove(text, code):
    for change in ({"op": "add", "name": "two", "origin": {"local": "/home/example/two.git"}},
                   {"op": "remove", "name": "one", "origin": {"local": "/home/example/one.git"}}):
        _refused(code, edit.splice_projects, text.encode(), change)


def test_the_change_checks():
    first = GitProject("first-project", local=_origin("first-project"))
    site = GitProject("site", github="example-org/site")
    team = SimpleNamespace(projects={}, projects_derived=True)
    _refused("already_added", edit._change, "add", "first-project", {"local": _origin("first-project")}, [first], team)
    _refused("name_taken", edit._change, "add", "first-project", {"local": _origin("other")}, [first], team)
    for origin in ({"local": "/etc/first.git"}, {"local": "~/x.git"}, {"github": "example-org/site"}, None):
        _refused("not_a_project", edit._change, "add", "second", origin, [first], team)
    many = [GitProject(f"p{index}", local=_origin(f"p{index}")) for index in range(edit.TEAM_LIMIT)]
    _refused("too_many_projects", edit._change, "add", "second", {"local": _origin("second")}, many, team)
    assert edit._change("add", "second", {"local": _origin("second")}, many[1:], team) == _add("second")
    _refused("not_added", edit._change, "remove", "second", None, [first, site], team)
    _refused("github_project", edit._change, "remove", "site", None, [first, site], team)
    _refused("last_project", edit._change, "remove", "first-project", None, [first], team)
    barred = SimpleNamespace(projects={"first-project": SimpleNamespace(declared=True)}, projects_derived=False)
    _refused("project_has_bar", edit._change, "remove", "first-project", None, [first, site], barred)
    assert edit._change("remove", "first-project", None, [first, site], team) == _remove("first-project")
    for args in (("rename", "first-project", None), ("add", "Bad Name", {"local": _origin("x")}),
                 ("remove", "first-project", {"local": _origin("first-project")})):
        with pytest.raises(edit.MissionError):
            edit._change(*args, [first, site], team)


# The candidate check, with a stand-in render.

_TEAM = """\
fleet:
  name: sample
  manager: lead
  service_prefix: com.sample
  defaults:
    projects:
    - name: first-project
      origin:
        local: {first}
      merge: ask
    - name: notes
      origin:
        local: {notes}
      merge: ask
  bots:
    lead: {{expertise: [project-team]}}
    engineer: {{expertise: [project-team]}}
"""


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _conf(*names):
    return ("export FLEET_NAME=sample\nexport CLAUDLOBBY_PROJECTS='"
            + " ".join(f"{name}={_origin(name)}" for name in names) + "'\n").encode()


class _Rendered:
    def __init__(self, contents, previous, effects, inputs):
        self.blobs = {_sha(data): data for data in contents.values() if data is not None}
        self.changes = [ConfigChange(target, {"resolved": target, "node": previous[target]},
                                     {**previous[target], "sha256": _sha(data)} if data is not None else previous[target])
                        for target, data in contents.items()]
        self.effects, self.inputs = effects, inputs

    def content(self, change):
        return self.blobs[change.after["sha256"]]


def _stamped(name, digest, at):
    return json.dumps({"composed_at": at, "fleet": name, "files": {
        "fleet.yaml": {"path": f"/data/local/{name}/fleet.yaml", "sha256": digest, "present": True}}}).encode()


def _input(path, data, mode=0o644):
    return {"follow_links": True, "state": {"resolved": str(path), "node": {"kind": "file", "mode": mode,
                                                                              "sha256": _sha(data)}}}


def _candidate_case(tmp_path, monkeypatch):
    """Two teams' snapshot, its publication, the unspliced render, and the render of adding `second-project`."""
    root = tmp_path / "data"
    manifest = str(root / "local/sample/fleet.yaml")
    theirs = str(root / "local/other/fleet.yaml")
    text = _TEAM.format(first=_origin("first-project"), notes=_origin("notes"))
    change = _add("second-project")
    proposed = edit.splice_projects(text.encode(), change)
    bots = {name: root / "local/sample/runtime/bots" / name for name in ("lead", "engineer")}
    files = {str(path / name): f"{bot} {name}\n".encode() for bot, path in bots.items() for name in edit.TEAM_FILES}
    for path in bots.values():
        files[str(path / "bot.conf")] = _conf("first-project", "notes")
    stamp = str(root / "local/sample/runtime/composed.json")
    other_stamp = str(root / "local/other/runtime/composed.json")
    other = str(bots["engineer"] / ".mcp.json")
    files.update({stamp: _stamped("sample", _sha(text.encode()), "published"),
                  other_stamp: _stamped("other", "o" * 64, "published"), other: b"{}\n"})
    previous = {target: {"kind": "file", "mode": 0o644, "sha256": _sha(data)} for target, data in files.items()}
    other_team = {"fleet": "fleet: {}\n", "manifest": theirs, "projects": None}
    current = {"fingerprint": "f" * 64, "units": [], "fleets": {
                   "sample": {"fleet": text, "manifest": manifest, "projects": None}, "other": other_team},
               "owned_outputs": [{"target": target, "state": state} for target, state in previous.items()]}
    candidate = {"units": [], "fleets": {"sample": {"fleet": proposed.decode(), "manifest": manifest, "projects": None},
                                         "other": other_team}}
    edit_record = {"kind": "projects", "fleet": "sample", "snapshot": "f" * 64, "source": _sha(text.encode()),
                   "proposed": _sha(proposed), "change": change, "authority": LABEL, "review": "r" * 64}
    effects = {"authored_edit": manifest, "fleet_manifests": {"sample": manifest, "other": theirs},
               "bot_paths": {f"sample/{bot}": [str(path)] for bot, path in bots.items()}}
    rendered = {target: None for target in files}
    for path in bots.values():
        rendered[str(path / "bot.conf")] = _conf("first-project", "notes", "second-project")
    rendered[str(bots["lead"] / "CLAUDE.md")] = b"lead CLAUDE.md with second-project\n"
    # Every stamp is composed again, at its own time; this team's names its new declaration.
    rendered[stamp] = _stamped("sample", _sha(proposed), "candidate")
    rendered[other_stamp] = _stamped("other", "o" * 64, "candidate")
    unspliced = {stamp: _stamped("sample", _sha(text.encode()), "unspliced"),
                 other_stamp: _stamped("other", "o" * 64, "unspliced")}
    package_file = tmp_path / "source/library/role.md"
    inputs = {str(root / "local/sample/library/role.md"): _input(root / "local/sample/library/role.md", b"role"),
              str(package_file): _input(package_file, b"package")}
    prior = SimpleNamespace(inputs=inputs, effects=effects, contents={_sha(data): data for data in unspliced.values()},
                            changes={target: SimpleNamespace(after={**state, "sha256": _sha(unspliced[target])}
                                                             if target in unspliced else state)
                                     for target, state in previous.items()})
    # The same teams with the reviewed splice, as this stage renders them itself.
    ours = {_sha(data): data for data in rendered.values() if data is not None}
    spliced = SimpleNamespace(inputs=inputs, effects=effects, contents=ours,
                              changes={target: SimpleNamespace(after={**previous[target], "sha256": _sha(data)}
                                                               if data is not None else previous[target])
                                       for target, data in rendered.items()})
    monkeypatch.setattr(edit, "_render", lambda package, snapshot, path, content, updated=None:
                        prior if updated is None else spliced)

    def check(contents=rendered, extra=None, inputs=inputs, package=None, candidate_source=None, **overrides):
        stand_in = _Rendered(contents, {**previous, **(extra or {})}, effects, inputs)
        edit.check_candidate({**current, **overrides}, candidate, stand_in, edit_record, package=package,
                             candidate_source=candidate_source)

    return SimpleNamespace(check=check, rendered=rendered, prior=prior, spliced=spliced, previous=previous, bots=bots, other=other,
                           stamp=stamp, other_stamp=other_stamp, inputs=inputs, package_file=package_file,
                           current=current, candidate=candidate, record=edit_record, effects=effects)


def test_the_candidate_check_allows_the_splice_and_nothing_else(tmp_path, monkeypatch):
    from claudlobby.git_update import MissionConflict

    case = _candidate_case(tmp_path, monkeypatch)
    case.check()
    lead_conf = str(case.bots["lead"] / "bot.conf")
    # A team file other than the reviewed change gives.
    with pytest.raises(MissionConflict, match="reviewed change"):
        case.check({**case.rendered, lead_conf: _conf("first-project", "second-project")})
    # An output outside the team's files.
    with pytest.raises(MissionConflict, match="other generated"):
        case.check({**case.rendered, case.other: b'{"mcpServers": {}}\n'})
    # A new output.
    new = str(case.bots["lead"] / ".gitconfig")
    with pytest.raises(MissionConflict, match="ownership"):
        case.check({**case.rendered, new: b"[user]\n"}, extra={new: {"kind": "absent"}})
    # Another team's stamp, or this team's beyond its declaration's digest.
    with pytest.raises(MissionConflict, match="stamp"):
        case.check({**case.rendered, case.other_stamp: _stamped("other", "e" * 64, "candidate")})
    with pytest.raises(MissionConflict, match="stamp"):
        case.check({**case.rendered, case.stamp: _stamped("sample", "e" * 64, "candidate")})
    # A stamp whose mode is not the one this stage renders.
    ours = case.spliced.changes[case.other_stamp]
    case.spliced.changes[case.other_stamp] = SimpleNamespace(after={**ours.after, "mode": 0o600})
    with pytest.raises(MissionConflict, match="stamp"):
        case.check()
    case.spliced.changes[case.other_stamp] = ours
    # An output unchanged since publication that this stage doesn't render so.
    case.spliced.changes[case.other] = SimpleNamespace(after={**case.previous[case.other], "sha256": "0" * 64})
    with pytest.raises(MissionConflict, match="other generated"):
        case.check()
    case.spliced.changes[case.other] = SimpleNamespace(after=case.previous[case.other])
    # A team file the unspliced declaration no longer renders as published: only the splice may explain a change.
    case.prior.changes[str(case.bots["engineer"] / "CLAUDE.md")] = SimpleNamespace(after={"sha256": "0" * 64})
    with pytest.raises(MissionConflict, match="published files differ"):
        case.check()


def test_the_candidate_read_every_input_the_unspliced_render_read(tmp_path, monkeypatch):
    from claudlobby.git_update import MissionConflict

    case = _candidate_case(tmp_path, monkeypatch)
    overlay, package_file = list(case.inputs)
    # An input this stage read that the candidate did not, or read in another state.
    with pytest.raises(MissionConflict, match="inputs changed"):
        case.check(inputs={overlay: case.inputs[overlay]})
    with pytest.raises(MissionConflict, match="inputs changed"):
        case.check(inputs={**case.inputs, overlay: _input(Path(overlay), b"edited role")})
    # The one expected difference: the package's own files, read from the candidate's checkout of the same revision.
    package = SimpleNamespace(seeds=tmp_path / "source")
    checkout = tmp_path / "candidate"
    moved = str(checkout / "library/role.md")
    case.check(inputs={overlay: case.inputs[overlay], moved: _input(Path(moved), b"package")},
               package=package, candidate_source=str(checkout))
    with pytest.raises(MissionConflict, match="inputs changed"):
        case.check(inputs={overlay: case.inputs[overlay], moved: _input(Path(moved), b"another package")},
                   package=package, candidate_source=str(checkout))
    with pytest.raises(MissionConflict, match="inputs changed"):
        case.check(inputs={overlay: case.inputs[overlay]}, package=package, candidate_source=str(checkout))
    # The candidate's checkout was made under another umask: Git keeps a file's executable bit, not the rest.
    case.check(inputs={overlay: case.inputs[overlay], moved: _input(Path(moved), b"package", 0o664)},
               package=package, candidate_source=str(checkout))
    with pytest.raises(MissionConflict, match="inputs changed"):
        case.check(inputs={overlay: case.inputs[overlay], moved: _input(Path(moved), b"package", 0o755)},
                   package=package, candidate_source=str(checkout))
    with pytest.raises(MissionConflict, match="inputs changed"):  # Git never sets setuid, setgid or sticky
        case.check(inputs={overlay: case.inputs[overlay], moved: _input(Path(moved), b"package", 0o4644)},
                   package=package, candidate_source=str(checkout))
    # Any other input keeps its whole mode.
    with pytest.raises(MissionConflict, match="inputs changed"):
        case.check(inputs={overlay: _input(Path(overlay), b"role", 0o664), moved: _input(Path(moved), b"package")},
                   package=package, candidate_source=str(checkout))
    # An input the candidate read that this stage did not.
    extra = str(tmp_path / "data/local/sample/library/extra.md")
    with pytest.raises(MissionConflict, match="inputs changed"):
        case.check(inputs={**case.inputs, extra: _input(Path(extra), b"extra")})


def test_the_candidate_check_refuses_a_changed_snapshot_or_mode(tmp_path, monkeypatch):
    from claudlobby.git_update import MissionConflict

    case = _candidate_case(tmp_path, monkeypatch)
    with pytest.raises(MissionConflict, match="other team configuration"):
        case.check(fingerprint="e" * 64)
    with pytest.raises(MissionConflict, match="other team configuration"):
        case.check(units=[{"fleet": "sample"}])
    lead_md = str(case.bots["lead"] / "CLAUDE.md")
    stand_in = _Rendered(case.rendered, case.previous, case.effects, case.inputs)
    stand_in.changes = [ConfigChange(change.target, change.before, {**change.after, "mode": 0o600})
                        if change.target == lead_md else change for change in stand_in.changes]
    with pytest.raises(MissionConflict, match="metadata"):
        edit.check_candidate(case.current, case.candidate, stand_in, case.record, package=None)
    # Another change than the reviewed one.
    with pytest.raises(MissionConflict, match="other team configuration"):
        edit.check_candidate(case.current, case.candidate, _Rendered(case.rendered, case.previous, case.effects,
                                                                     case.inputs),
                             {**case.record, "change": _add("third-project")}, package=None)


# Through the updater, on a started computer.

_PROJECTS = """\
    projects:
    - name: first-project
      origin:
        local: {first}
      merge: ask
    - name: site
      origin:
        github: example-org/site
      merge: ask
    - name: notes
      origin:
        local: {notes}
      merge: ask
"""


def _host(tmp_path, monkeypatch, scratch_plane_env):
    from tests.no_team_start import Case
    from tests.test_config_staging import _fleet

    monkeypatch.setenv("HOME", str(tmp_path))
    host = Case(tmp_path, monkeypatch)
    package = host.package(host.target)
    paths = _fleet(host.root, host.root / "local/sample", "sample", package)
    text = paths.fleet_yaml.read_text()
    assert text.count("    channels: []\n") == 1
    paths.fleet_yaml.write_text(text.replace("    channels: []\n", "    channels: []\n" + _PROJECTS.format(
        first=_origin("first-project"), notes=_origin("notes"))))
    # projects.yaml gives `notes` its own done bar.
    paths.projects_yaml.write_text("projects:\n  notes:\n    title: Notes\n    validation:\n      tier: preview\n")
    host.scope["manifests"] = [str(paths.fleet_yaml)]
    for key, value in scratch_plane_env(host.root).items():
        monkeypatch.setenv(key, str(value))
    host.start()
    # The stages' own package is the started computer's, at the revision it now runs.
    host.native.package = package
    return host, paths, package


def _grants(root):
    with sqlite3.connect(f"{(root / 'state/plane/owner-access.db').as_uri()}?mode=ro", uri=True) as conn:
        return list(conn.iterdump())


def _team_files(paths):
    return {(bot, name): (paths.bot_runtime(bot) / name).read_bytes()
            for bot in ("sample-manager", "sample-worker") for name in edit.TEAM_FILES}


def _projects_line(paths, bot):
    (line,) = [line for line in (paths.bot_runtime(bot) / "bot.conf").read_text().splitlines()
               if line.startswith("export CLAUDLOBBY_PROJECTS=")]
    return shlex.split(line.removeprefix("export CLAUDLOBBY_PROJECTS="))[0]


def test_preview_refusals_on_a_started_computer(tmp_path, monkeypatch, scratch_plane_env):
    from claudlobby.git_update import read_update

    host, paths, package = _host(tmp_path, monkeypatch, scratch_plane_env)
    first = read_update(host.installation)
    original = paths.fleet_yaml.read_bytes()

    def preview(op, name, **kwargs):
        return edit.preview_projects(package, kwargs.pop("fleet", "sample"), op, name, authority=LABEL, **kwargs)

    _refused("no_team", preview, "remove", "notes", fleet="missing")
    # A declaration whose recorded path is redirected is not a team here.
    from claudlobby import mission_edit
    alias = host.root / "local/alias"
    alias.symlink_to(paths.fleet_dir)
    current = mission_edit.read_current_config

    def redirected(*args, **kwargs):
        snapshot = current(*args, **kwargs)
        moved = {**snapshot["fleets"]["sample"], "manifest": str(alias / "fleet.yaml")}
        return {**snapshot, "fleets": {**snapshot["fleets"], "sample": moved}}

    with monkeypatch.context() as patch:
        patch.setattr(mission_edit, "read_current_config", redirected)
        _refused("no_team", preview, "remove", "first-project")
    alias.unlink()
    _refused("github_project", preview, "remove", "site")
    _refused("project_has_bar", preview, "remove", "notes")
    _refused("not_added", preview, "remove", "second-project")
    _refused("already_added", preview, "add", "first-project", origin={"local": _origin("first-project")})
    _refused("name_taken", preview, "add", "notes", origin={"local": _origin("other")})
    _refused("not_a_project", preview, "add", "second-project", origin={"local": "/etc/second-project.git"})
    with monkeypatch.context() as patch:
        patch.setattr(edit, "TEAM_LIMIT", 3)
        _refused("too_many_projects", preview, "add", "second-project", origin={"local": _origin("second-project")})
    # An unpublished edit of the team file.
    paths.fleet_yaml.write_bytes(original + b"# a later edit\n")
    _refused("team_file_edited", preview, "remove", "first-project")
    paths.fleet_yaml.write_bytes(original)
    # Published files the current declaration no longer renders: an input changed since publication.
    expertise = paths.fleet_dir / "library/expertise/stage-role.md"
    role = expertise.read_bytes()
    expertise.write_bytes(role + b"Also read the brief.\n")
    _refused("team_file_edited", preview, "remove", "first-project")
    expertise.write_bytes(role)
    for pending in ({"phase": "quiesce"}, {"health_errors": {"sample": "unknown"}}):
        with monkeypatch.context() as patch:
            patch.setattr(edit, "read_update", lambda installation, pending=pending: {**first, **pending})
            _refused("busy", preview, "remove", "first-project")
    # Nothing was written by any refusal.
    assert read_update(host.installation) == first and paths.fleet_yaml.read_bytes() == original


def test_add_and_remove_through_the_updater(tmp_path, monkeypatch, scratch_plane_env):
    from claudlobby.active_config import resolve_active_context
    from claudlobby.git_update import read_update
    from claudlobby.task_operations import _scope_links
    from claudlobby.task_queries import TaskQueryError

    host, paths, package = _host(tmp_path, monkeypatch, scratch_plane_env)
    first = read_update(host.installation)
    original, files, grants = paths.fleet_yaml.read_bytes(), _team_files(paths), _grants(host.root)
    bots = {f"sample/{bot}" for bot in ("sample-manager", "sample-worker")}

    def admit(project):
        ctx = resolve_active_context(root=host.root, fleet="sample", package=package)
        _scope_links(SimpleNamespace(context=ctx), None, project, None, None)
        return ctx.fleet.projects

    def change(op, name, **kwargs):
        preview = edit.preview_projects(package, "sample", op, name, authority=LABEL, **kwargs)
        assert set(preview) == {"fleet", "change", "projects", "restart", "other_teams", "request_id", "review"}
        assert set(preview["restart"]) == bots and preview["other_teams"] is False
        # The preview reads only.
        assert read_update(host.installation)["request_id"] == host_record["request_id"]
        result = edit.apply_projects(package, "sample", preview["change"], preview["request_id"], preview["review"],
                                     authorize=lambda: LABEL)
        # The kind's own status reads the dispatched operation.
        assert result["kind"] == "projects" and result["change"] == preview["change"]
        assert result["phase"] == "quiesce" and result["request_id"] == preview["request_id"]
        with pytest.raises(MissionReceiptMissing):
            mission_status(package, "sample", preview["request_id"])
        # A request id is never replayed.
        _refused("preview_lapsed", edit.apply_projects, package, "sample", preview["change"], preview["request_id"],
                 preview["review"], authorize=lambda: LABEL)
        record = read_update(host.installation)
        assert "connectors" not in record  # a reviewed edit changes no server: nothing is downloaded
        record = record["mission_edit"]
        assert record["authority"] == LABEL and set(record) == {
            "kind", "fleet", "snapshot", "source", "proposed", "change", "authority", "review"}
        host.run_job()
        done = edit.projects_status(package, "sample", preview["request_id"])
        assert done["phase"] == "done" and done["config_committed"] and not done["failed_stage"]
        assert not done["health_errors"]
        return preview

    checked = []
    check = edit.check_candidate
    monkeypatch.setattr(edit, "check_candidate", lambda *args, **kwargs: checked.append(check(*args, **kwargs)))
    host_record = first
    added = change("add", "second-project", origin={"local": _origin("second-project")})
    assert checked == [None]
    assert added["projects"] == ["first-project", "notes", "second-project", "site"]
    assert added["change"] == _add("second-project")
    assert paths.fleet_yaml.read_bytes() == edit.splice_projects(original, _add("second-project"))
    for bot in ("sample-manager", "sample-worker"):
        assert _projects_line(paths, bot).split() == [
            f"first-project={_origin('first-project')}", "site=https://github.com/example-org/site.git",
            f"notes={_origin('notes')}", f"second-project={_origin('second-project')}"]
        assert "export PROJECT_TIER_SECOND_PROJECT=review" in (paths.bot_runtime(bot) / "bot.conf").read_text()
    registry = admit("second-project")
    assert registry["second-project"].validation.tier == "review" and registry["notes"].validation.tier == "preview"
    assert "second-project" in (paths.bot_runtime("sample-manager") / "CLAUDE.md").read_text()

    host_record = read_update(host.installation)
    removed = change("remove", "second-project")
    assert removed["projects"] == ["first-project", "notes", "site"]
    assert paths.fleet_yaml.read_bytes() == original
    # The team's files are their first publication again, byte for byte.
    assert _team_files(paths) == files
    with pytest.raises(TaskQueryError, match="not declared"):
        admit("second-project")
    assert _grants(host.root) == grants and checked == [None, None]


def test_a_review_that_no_longer_matches_is_refused(tmp_path, monkeypatch, scratch_plane_env):
    from claudlobby.git_update import read_update

    host, paths, package = _host(tmp_path, monkeypatch, scratch_plane_env)
    first = read_update(host.installation)
    preview = edit.preview_projects(package, "sample", "remove", "first-project", authority=LABEL)
    args = (package, "sample", preview["change"], preview["request_id"])
    _refused("preview_lapsed", edit.apply_projects, *args, "0" * 64, authorize=lambda: LABEL)
    # Another approval's label.
    _refused("preview_lapsed", edit.apply_projects, *args, preview["review"], authorize=lambda: LABEL + "1")
    labels = iter([LABEL, LABEL + "1"])
    _refused("preview_lapsed", edit.apply_projects, *args, preview["review"], authorize=lambda: next(labels))
    with pytest.raises(edit.MissionError):
        edit.apply_projects(package, "sample", {**preview["change"], "op": "rename"}, preview["request_id"],
                            preview["review"], authorize=lambda: LABEL)
    assert read_update(host.installation) == first and not host.dispatches[1:]


def test_a_stage_time_conflict_retires_the_render_and_is_refused(tmp_path, monkeypatch, scratch_plane_env):
    """The input changes after the approval: the unspliced render no longer matches its publication."""
    from contextlib import contextmanager
    from claudlobby.git_update import read_update

    host, paths, package = _host(tmp_path, monkeypatch, scratch_plane_env)
    original, files, dispatches = paths.fleet_yaml.read_bytes(), _team_files(paths), list(host.dispatches)
    preview = edit.preview_projects(package, "sample", "add", "second-project",
                                    origin={"local": _origin("second-project")}, authority=LABEL)
    expertise = paths.fleet_dir / "library/expertise/stage-role.md"

    @contextmanager
    def guard():
        expertise.write_bytes(expertise.read_bytes() + b"Also read the brief.\n")
        yield

    refusals = []
    check = edit.check_candidate

    def spy(*args, **kwargs):
        try:
            return check(*args, **kwargs)
        except Exception as exc:
            refusals.append(str(exc))
            raise

    monkeypatch.setattr(edit, "check_candidate", spy)
    _refused("preview_lapsed", edit.apply_projects, package, "sample", preview["change"], preview["request_id"],
             preview["review"], authorize=lambda: LABEL, guard=guard)
    assert refusals == ["the team's published files differ from its declaration; recompose refused"]
    record = read_update(host.installation)
    assert record["mission_refused"] and record["phase"] == "done" and not record.get("config_committed")
    assert record.get("candidate_render") is None
    assert edit.projects_status(package, "sample", preview["request_id"])["phase"] == "refused"
    assert paths.fleet_yaml.read_bytes() == original and _team_files(paths) == files
    assert host.dispatches == dispatches


def test_a_switch_changed_after_the_approval_never_refuses_the_edit(tmp_path, monkeypatch, scratch_plane_env):
    """Its check renders again from the `.env` levels as they are, so a run cut short of its job is not asked twice."""
    from claudlobby.git_update import UpdateStore, apply_or_continue, read_update

    host, paths, package = _host(tmp_path, monkeypatch, scratch_plane_env)
    preview = edit.preview_projects(package, "sample", "remove", "first-project", authority=LABEL)
    finalize = UpdateStore.finalize_prepare

    def cut(*args, **kwargs):
        finalize(*args, **kwargs)
        raise InterruptedError("cut")

    with monkeypatch.context() as patch:
        patch.setattr(UpdateStore, "finalize_prepare", cut)
        with pytest.raises(InterruptedError, match="cut"):
            edit.apply_projects(package, "sample", preview["change"], preview["request_id"], preview["review"],
                                authorize=lambda: LABEL)
    record = read_update(host.installation)
    assert (record["phase"], record["finalized"]) == ("prepare", True)
    with (host.root / ".env").open("a") as level:
        level.write("export SESSION_EXPORT_ENABLED=0\n")
    assert apply_or_continue(host.installation)["job"] == {"dispatch": "started"}
    assert host.run_job()["config_fingerprint"] == record["config_fingerprint"]
    assert edit.projects_status(package, "sample", preview["request_id"])["phase"] == "done"
    assert "first-project" not in _projects_line(paths, "sample-manager")


@pytest.mark.every_push(reason="it guards who may approve")
def test_an_approval_label_meets_the_operator_gate_never_the_owner_process(tmp_path, monkeypatch, scratch_plane_env):
    from claudlobby import git_update as updater
    from claudlobby.git_update import UpdateError, read_update

    host, paths, package = _host(tmp_path, monkeypatch, scratch_plane_env)
    first, dispatches = read_update(host.installation), list(host.dispatches)
    gates = []
    stage = host.stage

    def refusing(store, name, **kwargs):
        if name == "authorize":
            gates.append(kwargs.get("mission_owner", False))
            raise UpdateError("application stage authorize refused: no operator context")
        return stage(store, name, **kwargs)

    monkeypatch.setattr(updater, "_application_stage", refusing)
    preview = edit.preview_projects(package, "sample", "remove", "first-project", authority=LABEL)
    with pytest.raises(UpdateError, match="no operator context"):
        edit.apply_projects(package, "sample", preview["change"], preview["request_id"], preview["review"],
                            authorize=lambda: LABEL)
    # The card's label goes to the operator gate, and a refusal there reserves nothing.
    assert gates == [False]
    assert read_update(host.installation) == first and host.dispatches == dispatches


def _package_copy(package, checkout):
    """The package's own files copied to ``checkout``, read from there as an update stage reads its checkout."""
    from dataclasses import replace

    for name in ("library", "templates", "claudlobby/_runtime_scripts"):
        shutil.copytree(getattr(package, {"library": "library", "templates": "templates"}.get(name, "native")),
                        checkout / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(package.system_yaml, checkout / "claudlobby/system.yaml")
    for name in ("fleet.yaml.seed", "projects.yaml.seed", ".env.seed.example"):
        shutil.copy2(package.seeds / name, checkout / name)
    return replace(package, library=checkout / "library", voices=checkout / "library/voices",
                   templates=checkout / "templates", seeds=checkout, native=checkout / "claudlobby/_runtime_scripts",
                   system_yaml=checkout / "claudlobby/system.yaml")


def test_the_candidate_may_read_the_package_from_its_own_checkout(tmp_path, monkeypatch, scratch_plane_env):
    """The prepare stage reads the package from its checkout and the render from the candidate's copy of
    the same revision: an identical copy is the same input, and one changed package file is refused."""
    from claudlobby import update_entry
    from claudlobby.git_update import read_update

    host, paths, package = _host(tmp_path, monkeypatch, scratch_plane_env)
    stage, candidate = tmp_path / "stage-checkout", tmp_path / "candidate-checkout"
    host.native.package = _package_copy(package, stage)
    copy = _package_copy(package, candidate)
    render = update_entry._render_candidate
    monkeypatch.setattr(update_entry, "_render_candidate", lambda store, record, _package: render(store, record, copy))
    outcomes, read = [], []
    check = edit.check_candidate

    def spy(current, candidate_snapshot, rendered, record, *, package, candidate_source):
        # The candidate was rendered from the copy, not from the record's own worktree.
        read.extend(key for key in rendered.inputs if Path(key).is_relative_to(candidate))
        try:
            outcomes.append(check(current, candidate_snapshot, rendered, record, package=package,
                                  candidate_source=str(candidate)))
        except Exception as exc:
            outcomes.append(str(exc))
            raise

    monkeypatch.setattr(edit, "check_candidate", spy)
    preview = edit.preview_projects(package, "sample", "add", "second-project",
                                    origin={"local": _origin("second-project")}, authority=LABEL)
    edit.apply_projects(package, "sample", preview["change"], preview["request_id"], preview["review"],
                        authorize=lambda: LABEL)
    host.run_job()
    assert outcomes == [None] and edit.projects_status(package, "sample", preview["request_id"])["phase"] == "done"
    # The team's render reads the package's library (its skills) and system.yaml, not its templates.
    changed = candidate / "library/skills/_telegram-formatting.md"
    assert str(changed) in read
    # One package file the candidate reads differs from this stage's copy.
    changed.write_bytes(changed.read_bytes() + b"\n")
    published, dispatches = _team_files(paths), list(host.dispatches)
    preview = edit.preview_projects(package, "sample", "remove", "second-project", authority=LABEL)
    _refused("preview_lapsed", edit.apply_projects, package, "sample", preview["change"], preview["request_id"],
             preview["review"], authorize=lambda: LABEL)
    assert outcomes == [None, "configuration inputs changed during recompose"]
    assert read_update(host.installation)["mission_refused"] and _team_files(paths) == published
    assert host.dispatches == dispatches


def _git_checkouts(package, tmp_path):
    """The package as a computer holds it: the installed checkout cloned as the installer clones it (umask
    077), and the update's candidate, a worktree of it at the same revision made by the computer run under
    its service manager's umask (002 for an Ubuntu account in a group of its own). A previous update's
    candidate is still beside it."""
    import subprocess

    def git(*args, cwd, umask=0o077):
        subprocess.run(["git", "-c", "maintenance.auto=false", "-c", "user.name=Example",
                        "-c", "user.email=example@example.invalid", *args],
                       cwd=cwd, check=True, capture_output=True, umask=umask)

    origin = _package_copy(package, tmp_path / "origin").seeds
    git("init", "--quiet", ".", cwd=origin)
    git("add", ".", cwd=origin)
    git("commit", "--quiet", "-m", "Package", cwd=origin)
    installed = tmp_path / "installed"
    git("clone", "--quiet", str(origin), str(installed), cwd=tmp_path)
    work = tmp_path / "update-work"
    work.mkdir()
    for name in ("candidate-previous", "candidate-current"):
        git("worktree", "add", "--quiet", "--detach", str(work / name), "HEAD", cwd=installed, umask=0o002)
    return _bound(package, installed), _bound(package, work / "candidate-current")


def _bound(package, checkout):
    from dataclasses import replace

    return replace(package, library=checkout / "library", voices=checkout / "library/voices",
                   templates=checkout / "templates", seeds=checkout, native=checkout / "claudlobby/_runtime_scripts",
                   system_yaml=checkout / "claudlobby/system.yaml")


def from_git_checkouts(host, package, tmp_path, monkeypatch, edit=edit):
    """Run the update stages as a computer does: the prepare stage from the installed checkout, the render
    from the candidate worktree (``_git_checkouts``). Returns the candidate package and each candidate
    check's outcome, None or its refusal; ``edit`` has the check of the change."""
    from claudlobby import update_entry

    installed, candidate = _git_checkouts(package, tmp_path / "package")
    # The same package file, in another mode.
    partial = "skills/_telegram-formatting.md"
    assert (installed.library / partial).stat().st_mode & 0o777 == 0o600
    assert (candidate.library / partial).stat().st_mode & 0o777 == 0o664
    host.native.package = installed
    render = update_entry._render_candidate
    monkeypatch.setattr(update_entry, "_render_candidate", lambda store, record, _package: render(store, record, candidate))
    outcomes = []
    check = edit.check_candidate

    def spy(current, candidate_snapshot, rendered, record, *, package, candidate_source):
        # The candidate read the package from its own worktree.
        assert any(Path(key).is_relative_to(candidate.seeds) for key in rendered.inputs)
        try:
            outcomes.append(check(current, candidate_snapshot, rendered, record, package=package,
                                  candidate_source=str(candidate.seeds)))
        except Exception as exc:
            outcomes.append(str(exc))
            raise

    monkeypatch.setattr(edit, "check_candidate", spy)
    return candidate, outcomes


def test_add_and_remove_from_the_installed_checkout_and_its_candidate_worktree(tmp_path, monkeypatch,
                                                                              scratch_plane_env):
    """The prepare stage reads the installed checkout, the render a fresh worktree of the same revision.
    Their files differ only in the modes Git does not keep, and that is no configuration change; a
    package file changed in the worktree still is."""
    from claudlobby.git_update import read_update

    host, paths, package = _host(tmp_path, monkeypatch, scratch_plane_env)
    original = paths.fleet_yaml.read_bytes()
    candidate, outcomes = from_git_checkouts(host, package, tmp_path, monkeypatch)

    def change(op, name, origin=None):
        preview = edit.preview_projects(package, "sample", op, name, origin=origin, authority=LABEL)
        edit.apply_projects(package, "sample", preview["change"], preview["request_id"], preview["review"],
                            authorize=lambda: LABEL)
        return preview

    for op, name, origin in (("add", "second-project", {"local": _origin("second-project")}),
                             ("remove", "second-project", None)):
        preview = change(op, name, origin)
        host.run_job()
        assert edit.projects_status(package, "sample", preview["request_id"])["phase"] == "done", outcomes
    assert outcomes == [None, None] and paths.fleet_yaml.read_bytes() == original
    # A package file the candidate reads, made executable, or changed.
    published, dispatches = _team_files(paths), list(host.dispatches)
    changed = candidate.library / "skills/_telegram-formatting.md"
    for alter in (lambda: changed.chmod(0o775), lambda: changed.write_bytes(changed.read_bytes() + b"\n")):
        alter()
        _refused("preview_lapsed", change, "add", "second-project", {"local": _origin("second-project")})
        assert outcomes[-1] == "configuration inputs changed during recompose"
        assert read_update(host.installation)["mission_refused"] and _team_files(paths) == published
        changed.chmod(0o664)
    assert len(outcomes) == 4 and host.dispatches == dispatches


def test_a_projects_edit_never_rides_a_newer_revision(tmp_path, monkeypatch, scratch_plane_env):
    """A reviewed edit recomposes the running revision only; code waits for an ordinary update."""
    from dataclasses import replace
    from claudlobby.config_plan import PlanError
    from claudlobby.git_update import read_update

    host, paths, package = _host(tmp_path, monkeypatch, scratch_plane_env)
    first, original = read_update(host.installation), paths.fleet_yaml.read_bytes()
    later = replace(package, source_revision=host.add_target())
    with pytest.raises(PlanError, match="provenance differs"):
        edit.preview_projects(later, "sample", "add", "second-project", origin={"local": _origin("second-project")},
                              authority=LABEL)
    assert read_update(host.installation) == first and paths.fleet_yaml.read_bytes() == original
