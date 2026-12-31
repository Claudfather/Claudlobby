"""`claudlobby config apply` with a setting that nothing here can compare: named before the yes, and part of it."""

from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import git_update as updater, mcp_direct
from claudlobby.standalone import resources
from claudlobby.active_config import read_current_config
from claudlobby.commands import host_env_cache
from claudlobby.git_update import UpdateError, read_update
from tests.conftest import write_npm_package
from tests.test_package_resources import _run
from tests.test_update_addition import _computer, _start, _team
from tests.test_update_operation import _reads_the_levels, _recorded_source
from tests.test_update_promotion import _settings_command

FILE, FLAGS = "local/web-app/fleet.yaml", ["--append-system-prompt", "private words"]
COPY = "@notionhq/notion-mcp-server@2.2.1 as of 2026-05-09"


OWN = "local/web-app/library/mcp/mine.json"
SAYS = {"can_change_start": "It can change how the bot starts, its permissions included. ",
        "own_program": "It starts a program that the team's own file names. ",
        "copy_missing": "Its copy isn't on this computer yet, so the bot fetches it when it starts, and can be without this "
                        "connector the first time. To have it there first, answer no, run claudlobby --fleet web-app host "
                        "cache warm, then claudlobby config apply again. "}


def _row(setting, state, *says, file=FILE):
    return {"fleet": "web-app", "bot": "engineer", "setting": setting, "file": file, "state": state, **dict.fromkeys(says, True)}


def _line(row):
    state = "new or changed" if row["state"] == "new" else "in use already, not changed"
    return (f"Can't be compared, so look at these before you say yes:\n  web-app/engineer  {row['setting']}  {state}. "
            + "".join(words for key, words in SAYS.items() if key in row) + f"Read it in {row['file']}.\n")


def _gone():
    raise EOFError


class _Team:
    """A computer whose one team runs, with ``engineer`` set up as given."""

    def __init__(self, tmp_path, monkeypatch, capsys, folder=None, **engineer):
        self.monkeypatch, self.capsys = monkeypatch, capsys
        self.case = case = _computer(tmp_path, monkeypatch, owner="on")
        _reads_the_levels(monkeypatch)
        raw, = _team(case).values()
        data = yaml.safe_load(raw)
        data["fleet"]["bots"]["engineer"].update(engineer)
        self.file = folder / "fleet.yaml" if folder else case.root / FILE
        if folder:
            folder.mkdir(parents=True)
        _start(case, {str(self.file): yaml.safe_dump(data).encode()})
        assert updater.healthy_done(case.run_job())
        self.later, _ = _recorded_source(case, tmp_path)
        self.runs = list(case.dispatches)
        case.trace.clear()
        stage = updater._application_stage

        def as_its_own_process(store, name, **options):
            """A stage that refuses ends its process, and the updater reads only that and what it printed."""
            try:
                return stage(store, name, **options)
            except (ValueError, RuntimeError) as exc:
                record = store.load()
                if options.get("require_basis") or not updater._stage_owns(record, name):
                    raise
                updater._keep_stage_error(store, record, name, f"{type(exc).__name__}: {exc}\n")
                raise UpdateError(f"application stage {name} refused; continue the retained operation") from (
                    subprocess.CalledProcessError(1, ["python3"], stderr=f"{exc}\n"))
        monkeypatch.setattr(updater, "_application_stage", as_its_own_process)
        # The made-up installation's source has no launcher. Its connectors are asked of this checkout's, for the version
        # that the asked checkout holds: an update asks about the new one before it is installed.
        monkeypatch.setattr(resources, "get_resources", lambda checkout=None, **_: case.package(_run(
            ["git", "-C", checkout or case.installation.source, "rev-parse", "HEAD"], case.root).strip()))

    @property
    def record(self):
        return read_update(self.case.installation)

    def edit(self, **engineer):
        data = yaml.safe_load(self.file.read_bytes())
        data["fleet"]["bots"]["engineer"].update(engineer)
        self.file.write_text(yaml.safe_dump(data))

    def run(self, *args):
        return _settings_command(self.case, self.monkeypatch, self.capsys, *args)

    def apply(self):
        return self.run("config", "apply")

    def answer(self, review, word):
        return self.run("host", "update", "continue", "--expected-request", review["request_id"], word, review["review"])

    def text(self, reply=None):
        """The same command at a terminal: what it printed, and its exit code."""
        with self.monkeypatch.context() as patch:
            patch.setattr(updater, "__file__", str(self.case.installation.bin / "claudlobby-update"))
            patch.setattr(sys.stdout, "isatty", lambda: True)
            patch.setattr(sys.stdin, "isatty", lambda: True)
            patch.setattr("builtins.input", lambda _prompt: reply or _gone())
            code = updater._entry(["--root", str(self.case.root), "config", "apply"])
        return code, self.capsys.readouterr().out

    def approved(self, review):
        """The yes, and the update it starts, to its end."""
        def leaves(_installation, args, **_kwargs):
            raise KeyboardInterrupt
        with self.monkeypatch.context() as patch:
            patch.setattr(updater, "_follow_progress", leaves)
            code, answer = self.answer(review, "--approve")
        assert code == 130 and self.case.dispatches == [*self.runs, review["request_id"]], answer
        assert updater.healthy_done(self.case.run_job())
        self.runs = list(self.case.dispatches)
        current = read_current_config(self.case.root, installation=self.case.installation)
        assert current["fleets"]["web-app"]["fleet"] == self.file.read_text()
        code, answer = self.apply()
        assert code == 0 and answer["outcome"] == "unchanged"


@pytest.fixture
def team(tmp_path, monkeypatch, capsys):
    return lambda **options: _Team(tmp_path, monkeypatch, capsys, **options)


def test_a_flag_in_use_already_does_not_hold_back_another_edit(team):
    at = team(extra_flags=FLAGS)
    at.edit(model="haiku", permission_mode="plan", env={"OWN_NAME": "private words"})
    code, review = at.apply()
    assert code == 6 and review["outcome"] == "review_needed" and review["gaps"] == [_row("extra_flags", "published", "can_change_start")]
    assert [row["setting"] for row in review["changes"]] == ["model", "permission_mode", "private", "declarations"]
    assert "private words" not in json.dumps(review)
    code, said = at.text()
    assert code == 6 and "private words" not in said and _line(*review["gaps"]) in said
    at.approved(review)

    # An ordinary software update still keeps only what it can compare, and touches nothing before it says so.
    before = at.record
    assert updater._fetch_prepared_target(at.case.installation, at.later) == at.later
    with pytest.raises(UpdateError, match="published settings unknown"):
        updater.apply_or_continue(at.case.installation, target=at.later, update_intent="software")
    assert at.record == before and at.case.dispatches == at.runs


@pytest.mark.parametrize("engineer, row", [
    ({"extra_flags": FLAGS}, _row("extra_flags", "new", "can_change_start")),
    ({"model": "claude-private-words"}, _row("model", "new")),
    ({"model": "haiku --append-system-prompt words"}, _row("model", "new", "can_change_start")),
    ({"connectors": ["mine"]}, _row("connector mine", "new", "own_program", file=OWN)),
])
def test_an_edit_that_brings_one_names_it_and_goes_through_on_a_yes(team, engineer, row):
    at = team()
    own = at.case.root / OWN
    own.parent.mkdir(parents=True)
    own.write_text(json.dumps({"mine": {"command": "python3", "args": ["${FLEET_ROOT}/private-words.py"]}}))
    at.edit(**engineer)
    code, review = at.apply()
    assert code == 6 and review["outcome"] == "review_needed", review.get("why")
    assert review["gaps"] == [row] and "words" not in json.dumps(review)
    code, said = at.text()
    assert _line(row) in said and "words" not in said
    at.approved(review)


def test_a_team_kept_elsewhere_is_named_by_its_whole_path(team, tmp_path):
    """No command starts a team outside the data folder. A computer that was converted can have one."""
    at = team(folder=tmp_path / "vault/web-app")
    own = at.file.parent / "library/mcp/mine.json"
    own.parent.mkdir(parents=True)
    own.write_text(json.dumps({"mine": {"command": "python3", "args": ["${FLEET_ROOT}/own.py"]}}))
    at.edit(connectors=["mine"], extra_flags=FLAGS)
    code, review = at.apply()
    assert code == 6 and review["outcome"] == "review_needed", review.get("why")
    assert review["gaps"] == [_row("connector mine", "new", "own_program", file=str(own)),
                              _row("extra_flags", "new", "can_change_start", file=str(at.file))]
    at.approved(review)


def test_a_no_leaves_everything_as_it_was(team):
    at = team(extra_flags=FLAGS)
    at.edit(extra_flags=[*FLAGS, "--debug"], model="haiku")
    edits, config = at.file.read_bytes(), read_current_config(at.case.root, installation=at.case.installation)
    code, said = at.text(reply="n")
    assert code == 6 and "extra_flags  new or changed" in said and "Settings remain pending" in said
    assert at.case.dispatches == at.runs and at.file.read_bytes() == edits
    assert read_current_config(at.case.root, installation=at.case.installation) == config
    code, review = at.apply()  # and it can be asked again
    assert code == 6 and review["gaps"] == [_row("extra_flags", "new", "can_change_start")]


def test_a_yes_does_not_cover_what_was_changed_after_it_was_named(team):
    at = team()
    at.edit(extra_flags=FLAGS)
    _code, review = at.apply()
    at.edit(extra_flags=["--dangerously-skip-permissions"])
    code, answer = at.answer(review, "--approve")
    assert code == 6 and answer["outcome"] != "applied" and at.case.dispatches == at.runs
    code, again = at.apply()
    assert code == 6 and again["gaps"] == review["gaps"] and again["review"] != review["review"]
    assert at.answer({**again, "review": review["review"]}, "--approve")[0] == 7 and at.case.dispatches == at.runs


def test_a_team_file_that_does_not_hold_says_why(team):
    at = team()
    before = at.record
    at.edit(effort="enormous")
    code, answer = at.apply()
    assert code == 6 and answer["outcome"] == "refused" and "effort" in answer["why"] and "enormous" in answer["why"]
    assert answer["why"].startswith("The settings change was refused while it was being prepared: ")
    code, said = at.text()
    assert code == 6 and answer["why"] in said
    assert at.record["request_id"] == before["request_id"] and at.case.dispatches == at.runs


def _installer(monkeypatch, fails=None):
    asked = []

    def install(launch, _runtime, root, spec, bare, version, as_of=""):
        asked.append(launch.copy_label(spec, as_of))
        if fails:
            return "failed", fails
        write_npm_package(launch.package_dir(root, bare, version, as_of), name=bare, version=version)
        return "installed", ""
    monkeypatch.setattr(mcp_direct, "install_copy", install)
    return asked


@pytest.mark.parametrize("fetched", [False, True], ids=["yes-at-once", "fetched-first"])
def test_a_new_connector_without_its_copy_is_named_and_never_fetched_for_the_review(team, monkeypatch, fetched):
    at, asked = team(), _installer(monkeypatch)
    at.edit(connectors=["notion"])
    code, said = at.text(reply="n")
    row = _row("connector notion", "new", "copy_missing")
    assert code == 6 and _line(row) in said and "Settings remain pending" in said
    assert not asked and not (at.case.root / "state/mcp").exists() and at.case.dispatches == at.runs
    if fetched:  # as the review says: after a no, by a command that reads the edit nobody approved yet
        host_env_cache.dispatch(SimpleNamespace(root=str(at.case.root), fleet="web-app", seed=False, dry_run=False,
                                                public_command="host.cache.warm"))
    code, review = at.apply()
    assert code == 6 and review.get("gaps", []) == [row] * (not fetched) and "connectors" in review["categories"]
    at.approved(review)  # and nothing is left to ask, so where the copy is there, this was the only yes
    assert asked == [COPY] * fetched and "connectors" not in at.case.trace


def test_a_connector_in_use_without_its_copy_does_not_hold_back_another_edit(team, monkeypatch):
    asked = _installer(monkeypatch, fails="the registry did not answer")
    at = team(connectors=["notion"])
    del asked[:]
    at.edit(model="haiku")
    code, review = at.apply()
    assert code == 6 and review["gaps"] == [_row("connector notion", "published", "copy_missing")] and not asked
    # The daily job brings the copy between the review and the yes. The review said that it can't tell.
    _installer(monkeypatch)
    launch = mcp_direct.launcher(SimpleNamespace(lib=at.case.package(at.case.target).native))
    mcp_direct.install_copy(launch, "npx", at.case.root, COPY.split(" ")[0], "@notionhq/notion-mcp-server", "2.2.1", "2026-05-09")
    code, _answer = at.answer(review, "--approve")
    assert at.case.dispatches == [*at.runs, review["request_id"]]
    assert updater.healthy_done(at.case.run_job())
    at.runs = list(at.case.dispatches)
    # Now it can be compared, and a yes to that leaves nothing open.
    code, review = at.apply()
    assert code == 6 and review["categories"] == ["connectors"] and "gaps" not in review and not review["changes"], review
    at.approved(review)
