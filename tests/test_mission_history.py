"""The way back from a mission change: what is kept, what is listed, and going back to it."""

import json
import stat
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from claudlobby import mission_edit as edit, mission_texts
from claudlobby.standalone import resources
from tests.no_team_start import REPO, Case

FAMILY = "Plan trips for a family 👨‍👩‍👧 with no\u00a0rush"
#: Longer than a person may type, and with characters YAML cannot carry as they are.
STARTER = "Check samples. Then say so.\u2028\u0085\x7f " + "Keep each note short and plain. " * 70
#: A member's own mission may have several paragraphs; instructions show at most two blank lines in a row.
PARAGRAPHS = "Lead the sample.\n\n\n\nThen say so.\n"


@pytest.fixture
def team(tmp_path, monkeypatch, scratch_plane_env, capsys):
    """One launched team whose shared mission is STARTER, and `config mission` as a person types it."""
    from claudlobby.__main__ import main
    from tests.test_config_staging import _fleet

    monkeypatch.setenv("HOME", str(tmp_path))
    host = Case(tmp_path, monkeypatch)
    package = host.package(host.target)
    paths = _fleet(host.root, host.root / "local/sample", "sample", package)
    paths.fleet_yaml.write_bytes(paths.fleet_yaml.read_bytes().replace(
        b"fleet:\n", f"fleet:\n  mission: {json.dumps(STARTER)}\n".encode()).replace(
        b"    sample-worker:\n", f"    sample-worker:\n      mission: {json.dumps(PARAGRAPHS)}\n".encode()))
    host.scope["manifests"] = [str(paths.fleet_yaml)]
    for key, value in scratch_plane_env(host.root).items():
        monkeypatch.setenv(key, str(value))
    host.start()
    get_resources = resources.get_resources
    monkeypatch.setattr(resources, "get_resources", lambda **kw: get_resources(**kw) if kw else package)

    def cli(action, *flags, success=True):
        capsys.readouterr()
        team = [] if action == "status" else ["--team"]
        rc = main(["--fleet", "sample", "config", "mission", action, *team, *flags, "--json"])
        result = json.loads(capsys.readouterr().out)
        assert (rc == 0) == result["ok"] == success, result
        assert result["command"] == "config.mission." + action
        return result["data"] if success else result["error"]

    def change(*text):
        """Preview, accept and finish one change; its request id."""
        preview = cli("preview", *text)
        cli("recompose", *text, "--request-id", preview["request_id"], "--review", preview["review"])
        host.run_job()
        assert cli("read")["mission"] == preview["new"]
        return preview["request_id"]

    def instructions():
        return {path.name: (path / "CLAUDE.md").read_bytes()
                for path in (paths.bot_runtime(name) for name in ("sample-manager", "sample-worker"))}

    return SimpleNamespace(host=host, paths=paths, cli=cli, change=change, instructions=instructions,
                           kept=host.root / "state/mission-texts")


def _own_template(team):
    folder = team.paths.overlay_templates
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "claude.md.j2").write_bytes((REPO / "templates/claude.md.j2").read_bytes())


def test_every_earlier_mission_can_be_put_back(team):
    declared, composed = yaml.safe_load(team.paths.fleet_yaml.read_text()), team.instructions()
    assert team.cli("history")["texts"] == []

    first = team.change("--mission", FAMILY)
    second = team.change("--mission", "Review the sample results")
    history = team.cli("history")
    assert history["mission"] == "Review the sample results" and not history["changed_in_file"]
    assert [(row["id"], row["mission"], row["by"]) for row in history["texts"]] == [
        (second, "Review the sample results", "operator"), (first, FAMILY, "operator"),
        (first + mission_texts.BEFORE, STARTER, None)]
    assert all(row["at"] for row in history["texts"][:2])

    # The mission the team started with comes back whole, and that change can itself be taken back.
    back = team.change("--earlier", first + mission_texts.BEFORE)
    assert yaml.safe_load(team.paths.fleet_yaml.read_text()) == declared
    assert team.instructions() == composed
    assert team.cli("history")["texts"][0]["id"] == back
    team.change("--earlier", first)
    assert team.cli("read")["mission"] == FAMILY
    assert len(team.cli("history")["texts"]) == 5

    assert stat.S_IMODE(team.kept.stat().st_mode) == 0o700
    assert {stat.S_IMODE(path.stat().st_mode) for path in team.kept.iterdir()} == {0o600}


@pytest.mark.parametrize("target,started", [("bot:sample-manager", ""), ("bot:sample-worker", PARAGRAPHS)])
@pytest.mark.parametrize("own_template", [False, True])
def test_a_member_can_go_back_to_none_or_to_several_paragraphs(team, target, started, own_template):
    if own_template:
        _own_template(team)
    source = team.paths.fleet_yaml
    package, preview = resources.get_resources(), edit.preview_mission
    composed = team.instructions()
    shown = preview(package, "sample", "Lead the sample", target=target)
    assert shown["old"] == started
    edit.recompose_mission(package, "sample", "Lead the sample", shown["request_id"], shown["review"],
                           target=target)
    team.host.run_job()
    earlier = shown["request_id"] + mission_texts.BEFORE
    shown = preview(package, "sample", earlier=earlier, target=target)
    assert (shown["old"], shown["new"], shown["changed"]) == ("Lead the sample", started, True)
    edit.recompose_mission(package, "sample", None, shown["request_id"], shown["review"], earlier=earlier,
                           target=target)
    team.host.run_job()
    assert team.instructions() == composed
    assert yaml.safe_load(source.read_text())["fleet"]["bots"][target[4:]]["mission"] == started
    # The team's own list never shows a member's.
    assert "Lead the sample" not in json.dumps(team.cli("history"))


@pytest.mark.parametrize("target", ["team", "bot:sample-worker"])
@pytest.mark.parametrize("own_template", [False, True])
def test_a_mission_may_have_any_signs(team, target, own_template):
    if own_template:
        _own_template(team)
    for text in ("Meet people at Tea@Home", "^ Tea first", "``` tea"):
        shown = edit.preview_mission(resources.get_resources(), "sample", text, target=target)
        assert (shown["new"], shown["changed"]) == (text, True)


def test_a_text_written_in_the_team_file_is_kept_and_shown_as_such(team):
    first = team.change("--mission", "Review the sample results")
    source = team.paths.fleet_yaml
    source.write_bytes(source.read_bytes().replace(b"Review the sample results", b"Written by hand"))
    history = team.cli("history")
    assert history["changed_in_file"] and history["mission"] == "Written by hand"
    assert history["texts"][0]["id"] == first
    # Going back waits for that edit to be published, as every mission change does.
    assert "unpublished" in team.cli("preview", "--earlier", first, success=False)["message"]


def test_a_change_that_was_not_made_is_not_listed(team, monkeypatch):
    source = team.paths.fleet_yaml
    declared = source.read_bytes()
    text = ("--mission", "Review the sample results")
    preview = team.cli("preview", *text)
    fields = (*text, "--request-id", preview["request_id"], "--review", preview["review"])
    from claudlobby.git_update import read_update
    before = read_update(team.host.installation)

    with monkeypatch.context() as patch:
        patch.setattr(mission_texts, "_write", lambda *_a, **_k: (_ for _ in ()).throw(OSError("full")))
        assert "nothing was changed" in team.cli("recompose", *fields, success=False)["message"]
    assert read_update(team.host.installation) == before and source.read_bytes() == declared

    # Kept, and then the team file changes before the update reads it: refused, and not in the list.
    keep = mission_texts.keep

    def then_edited(*args, **kwargs):
        keep(*args, **kwargs)
        source.write_bytes(declared + b"# a later edit\n")

    monkeypatch.setattr(mission_texts, "keep", then_edited)
    team.cli("recompose", *fields, success=False)
    assert team.cli("status", "--request-id", preview["request_id"])["phase"] == "refused"
    source.write_bytes(declared)
    assert list(team.kept.iterdir()) and team.cli("history")["texts"] == []
    assert "no earlier mission" in team.cli("preview", "--earlier", preview["request_id"], success=False)["message"]


def _kept(root, number, fleet, target, before, after, committed=True):
    request = str(uuid4())
    for folder, value in (
        ("mission-texts", {"number": number, "request_id": request, "fleet": fleet, "target": target, "before": before,
                           "after": after, "by": "operator", "at": "2026-01-01T00:00:00+00:00"}),
        ("mission-operations", {"fleet": fleet, "request_id": request, "config_committed": committed}),
    ):
        (root / "state" / folder).mkdir(parents=True, exist_ok=True)
        (root / "state" / folder / f"{request}.json").write_text(json.dumps(value))
    return request


def test_order_comes_from_the_running_number_and_each_team_sees_its_own(tmp_path):
    installation = SimpleNamespace(data_root=tmp_path.resolve())
    later = _kept(installation.data_root, 3, "sample", "team", "By hand", "Two")
    first = _kept(installation.data_root, 1, "sample", "team", "", "One")
    _kept(installation.data_root, 2, "other", "team", "Theirs", "Theirs too")
    _kept(installation.data_root, 4, "sample", "team", "Two", "Refused", committed=False)
    assert [(row["id"], row["mission"]) for row in mission_texts.texts(installation, "sample", "team")] == [
        (later, "Two"), (later + "/before", "By hand"), (first, "One"), (first + "/before", "")]
    assert mission_texts.texts(installation, "sample", "bot:sample-lead") == []


@pytest.mark.parametrize("content", ["{", "[]", "{}"])
def test_a_damaged_kept_file_is_named_not_skipped(tmp_path, content):
    root = tmp_path.resolve()
    path = root / "state/mission-texts" / f"{_kept(root, 1, 'other', 'team', '', 'One')}.json"
    path.write_text(content)
    with pytest.raises(mission_texts.DamagedText, match=path.stem + r".json\. Move that file somewhere else"):
        mission_texts.texts(SimpleNamespace(data_root=root), "sample", "team")


@pytest.mark.parametrize("mission", ["", "   ", "Two\nlines", "Two\u2028lines", "Hidden \u202e turn", "x" * 2001, None,
                                     "Text\n", "\tText", "Text\u2028", "\x85Text"])
def test_a_typed_mission_keeps_the_goal_rule(mission):
    with pytest.raises(edit.MissionError, match="single paragraph"):
        edit._typed(mission)


@pytest.mark.parametrize("mission", [FAMILY, "x" * 2000, " Check samples "])
def test_a_typed_mission_takes_what_a_goal_takes(mission):
    assert edit._typed(mission) == mission


@pytest.mark.parametrize("mission", ["", STARTER, "\ufeff\x80\x9f\u2029", "Tab\tand \"quotes\" \\ 👩‍👧"])
@pytest.mark.parametrize("source", [b"fleet: {mission: Old, name: sample}\n", b"fleet:\n  name: sample\n"])
def test_any_kept_text_is_written_on_one_line_and_reads_back(source, mission):
    result = edit.replace_mission(source, mission, "team")
    assert yaml.safe_load(result) == {"fleet": {"mission": mission, "name": "sample"}}
    assert len(result.decode().splitlines()) <= len(source.splitlines()) + 1
