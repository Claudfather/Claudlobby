"""A later version changes what ships with it: a skill, the main template, a job's time, a new job."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import composer, config, git_update as updater, supervision
from claudlobby.active_config import read_current_config
from claudlobby.git_update import read_update
from claudlobby.update_operation import _require_published_declarations
from tests import no_team_start
from tests.package_fixtures import source_package
from tests.test_update_addition import _boots_again, _computer
from tests.test_update_operation import _reads_the_levels, _recorded_source

LINE = "A line that the later version brings."
SKILL, TEMPLATE, DEFAULTS = "library/skills/_decision-fork-examples.md", "templates/claude.md.j2", "claudlobby/system.yaml"
CHECK = """    creds-check:
      script: "$CLAUDLOBBY_CLI --root $CLAUDLOBBY_ROOT _creds-check-tick"
      interval: 3600
      startup_delay: 1530
      type: oneshot
"""


def _defaults_read_anew(monkeypatch):
    monkeypatch.setattr(config._load_system_defaults, "__defaults__", ({},))


@pytest.fixture
def case(tmp_path, monkeypatch):
    """A computer whose one team runs, with its version's own files in a folder that a test may change."""
    package = source_package()
    tree, root = tmp_path / "package", package.library.parent
    for name in ("library", "templates", "examples/teams", "claudlobby/_runtime_scripts"):
        shutil.copytree(root / name, tree / name, symlinks=True)
    shutil.copy2(root / DEFAULTS, tree / DEFAULTS)
    own = replace(package, library=tree / "library", voices=tree / "library/voices", templates=tree / "templates",
                  seeds=tree, native=tree / "claudlobby/_runtime_scripts", system_yaml=tree / DEFAULTS)
    monkeypatch.setattr(no_team_start, "source_package", lambda: own)
    monkeypatch.setattr(config, "__file__", str(tree / "claudlobby/config.py"))
    _defaults_read_anew(monkeypatch)
    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    case.later, _ = _recorded_source(case, tmp_path)
    assert updater._fetch_prepared_target(case.installation, case.later) == case.later
    case.tree = tree
    stage = updater._application_stage

    def as_its_own_process(store, name, **options):
        """A stage that refuses ends its process, and the updater reads only that and what it printed."""
        try:
            return stage(store, name, **options)
        except (ValueError, RuntimeError) as exc:
            record = store.load()
            if not updater._stage_owns(record, name):
                raise
            updater._keep_stage_error(store, record, name, f"{type(exc).__name__}: {exc}\n")
            raise updater.UpdateError(f"application stage {name} refused; continue the retained operation") from (
                subprocess.CalledProcessError(1, ["python3"], stderr=f"{exc}\n"))
    monkeypatch.setattr(updater, "_application_stage", as_its_own_process)
    return case


def _file(text):
    return {"kind": "file", "sha256": hashlib.sha256(text.encode()).hexdigest()}


def _later(case, monkeypatch, *whats):
    """What the later version ships, changed; each version's own files are read from the one folder."""
    for what in whats:
        if what == "unit":
            render = supervision.render_systemd_unit
            monkeypatch.setattr(composer, "render_systemd_unit", lambda *a, **k: render(*a, **k) + f"# {LINE}\n")
            continue
        path = case.tree / {"skill": SKILL, "template": TEMPLATE}.get(what, DEFAULTS)
        text = path.read_text()
        if what in ("time", "job"):
            assert text.count(CHECK) == 1
            text = text.replace(CHECK, CHECK.replace("3600", "7200") if what == "time"
                                else CHECK.replace("creds-check", "later-check", 1) + CHECK)
        else:
            text += f"\n{LINE}\n"
        path.write_text(text)
    _defaults_read_anew(monkeypatch)


def _apply(case, **named):
    return updater.apply_or_continue(case.installation, from_prepared_remote=True, **named)


def _update(case, monkeypatch, capsys, *words):
    """`claudlobby update`, whose job runs while the command follows it: its exit status and what it said."""
    follow = updater._follow_progress

    def finish(installation, args, **options):
        case.run_job()
        return follow(installation, args, **options)
    with monkeypatch.context() as patch:
        patch.setattr(updater, "_fetch_prepared_target", lambda *a, **k: case.later)
        patch.setattr(updater, "_follow_progress", finish)
        capsys.readouterr()
        code = updater._software_cli(case.installation, ["--root", str(case.root), "update", *words])
    return code, capsys.readouterr().out


def _has_the_texts(case):
    bots = list((case.root / "local/web-app/runtime/bots").iterdir())
    return bool(bots) and all(LINE in (bot / name).read_text() for bot in bots
                              for name in ("CLAUDE.md", ".claude/skills/_decision-fork-examples.md"))


def _new_job(case):
    return [unit for unit in read_current_config(case.root, installation=case.installation)["units"]
            if "later-check" in json.dumps(unit)]


def test_apply_takes_a_version_with_its_texts_defaults_and_jobs(case, monkeypatch):
    bots = read_update(case.installation)["consumers"]
    _later(case, monkeypatch, "skill", "template", "unit", "job", "time")
    assert not _has_the_texts(case) and not _new_job(case)
    _apply(case, target=case.later)
    record = read_update(case.installation)
    assert "update_intent" not in record and record["require_clean"] is True
    done = case.run_job()
    assert updater.healthy_done(done) and done["target"] == updater._head(case.installation) == case.later
    assert _has_the_texts(case) and _new_job(case)
    assert {key for key, row in done["consumers"].items() if row["intent"]["bot_binding"]} == {
        key for key, row in bots.items() if row["intent"]["bot_binding"]}


def test_update_takes_the_texts_and_leaves_the_persons_edits(case, monkeypatch, capsys):
    before = read_current_config(case.root, installation=case.installation)
    manifest = Path(before["fleets"]["web-app"]["manifest"])
    pending = manifest.read_bytes() + b"\n# still pending\n"
    manifest.write_bytes(pending)
    _later(case, monkeypatch, "skill", "template", "unit")
    code, said = _update(case, monkeypatch, capsys, "--json")
    result = json.loads(said)
    assert (code, result["outcome"], result["revision"], result["pending_files"]) == (0, "updated", case.later, 1)
    after = read_current_config(case.root, installation=case.installation)
    assert _has_the_texts(case) and manifest.read_bytes() == pending
    assert all(after[key] == before[key] for key in ("fleets", "identities"))
    assert after["units"] != before["units"] and len(after["units"]) == len(before["units"])


@pytest.mark.parametrize("what", ["time", "job"])
def test_update_stops_at_a_changed_default_and_apply_takes_it(case, monkeypatch, capsys, what):
    stood, runs = read_update(case.installation), list(case.dispatches)
    _later(case, monkeypatch, what)
    code, said = _update(case, monkeypatch, capsys)
    assert code == 6 and said.startswith("Some settings would change with this version")
    assert "run claudlobby host update apply. Edits that are not published yet go in before it" in said
    # Nothing stands in the way of the next one, and the closing says the way on once.
    assert read_update(case.installation)["request_id"] == stood["request_id"] and case.dispatches == runs
    closed = updater._read_closed(case.installation.data_root / "state", said.split()[-1])
    said = updater._closed_words(closed)
    assert "cannot preserve published settings: schedules changed. To take this version" in said
    assert said.count("claudlobby host update apply") == 1 and "Retry the software update" not in said
    _apply(case, target=case.later)
    assert updater.healthy_done(case.run_job()) and updater._head(case.installation) == case.later


def test_an_update_cut_off_before_a_changed_default_does_not_stand_in_the_way(case, monkeypatch):
    _later(case, monkeypatch, "time")
    stage = updater._application_stage

    def cut(store, name, **options):
        if name == "render":
            raise KeyboardInterrupt
        return stage(store, name, **options)
    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(updater, "_application_stage", cut)
        updater.apply_or_continue(case.installation, target=case.later, update_intent="software")
    stuck = read_update(case.installation)
    assert (stuck["phase"], stuck["update_intent"]) == ("prepare", "software")
    with pytest.raises(updater.UpdateError, match="run claudlobby host update apply"):
        updater.apply_or_continue(case.installation, expected_request_id=stuck["request_id"])
    _apply(case, target=case.later)
    assert updater.healthy_done(case.run_job()) and updater._head(case.installation) == case.later


@pytest.mark.parametrize("linked", ["fleet", "projects"])
def test_apply_reads_a_linked_team_file(case, monkeypatch, linked):
    """A team's file may be a link to one that the person keeps elsewhere."""
    team = Path(read_current_config(case.root, installation=case.installation)["fleets"]["web-app"]["manifest"]).parent
    kept, path = case.root.parent / "kept.yaml", team / f"{linked}.yaml"
    if linked == "projects" and not path.exists():
        path.symlink_to(kept)  # to nothing: as good as no file
    else:
        path.rename(kept)
        path.symlink_to(kept)
    _later(case, monkeypatch, "skill")
    _apply(case, target=case.later)
    assert updater.healthy_done(case.run_job()) and path.is_symlink()


@pytest.mark.parametrize("disk, clean", [
    ({}, True),
    ({"one/fleet": _file("another text")}, False),
    ({"one/fleet": {"kind": "symlink", "content": _file("one")}}, True),
    ({"one/fleet": {"kind": "symlink", "content": _file("another text")}}, False),
    ({"one/fleet": {"kind": "absent"}}, False),
    ({"one/projects": _file("projects: {}")}, False),
    ({"two/projects": {"kind": "absent"}}, False),
    ({"one/projects": {"kind": "directory"}}, False),
    ({"three/fleet": _file("three"), "three/projects": {"kind": "absent"}}, False),
])
def test_what_the_preparation_read_must_be_what_is_published(disk, clean):
    published = {"one": {"fleet": "one", "projects": None}, "two": {"fleet": "two", "projects": "two's"}}
    read = {f"{team}/{key}": {"kind": "absent"} if text is None else _file(text)
            for team, files in published.items() for key, text in files.items()} | disk
    sources = {}
    for path in read:
        team, key = path.split("/")
        sources.setdefault(team, {})[key] = {"path": path}
    rendered = SimpleNamespace(effects={"fleet_sources": sources}, inputs={
        path: {"state": {"node": node}} for path, node in read.items()})
    with nullcontext() if clean else pytest.raises(updater.UpdateError, match="config apply"):
        _require_published_declarations(rendered, {"fleets": published})
