"""An update names the file of the computer's own that changed, and there is one way on for each."""

from __future__ import annotations

import fcntl
import json
import os
import select
import shutil
import subprocess
import sys
import termios
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import config_evidence, config_staging, git_update as updater, local_files
from claudlobby.commands import connector_keys
from claudlobby.config import DEFAULT_MARKETPLACES, DEFAULT_PLUGINS, HOST_OVERRIDE_ENV
from claudlobby.config_evidence import refused_inputs
from claudlobby.git_update import ACCOUNT_CHANGED, FILES_CHANGED, UpdateError
from tests.conftest import constructed_env
from tests.test_config_apply_open_settings import _Team
from tests.test_config_staging import _write, staging_case  # noqa: F401 (fixture)
from tests.test_update_addition import _computer, _start, _team
from tests.test_update_later_version import _a_bot_starts, _update
from tests.test_update_operation import _reads_the_levels, _recorded_source

FILE, BOT = "/home/user/.claude/settings.json", "shop/lena"
CLAUDNA, MARKET = "claudna@Claudfather", {"Claudfather": DEFAULT_MARKETPLACES["Claudfather"]}


def _file(text):
    return {"kind": "file", "mode": 0o644, "sha256": local_files._digest(text.encode())}


def _folder(**entries):
    return {"kind": "directory", "mode": 0o755, "entries": entries}


def _kept(settings=None, files=None, *, plugins=(), marketplaces=None, path=FILE, leads=None, mounts=None):
    """The record of a computer with one bot, whose account's file says ``settings``."""
    text = json.dumps(settings or {})
    nodes = {path: _file(text), **(files or {})}
    return json.loads(json.dumps(local_files.kept(
        {name: [True, {"resolved": leads or name, "node": node}] for name, node in nodes.items()}, mounts or {},
        {path: local_files.account(text.encode(), plugins, marketplaces or {})}, {BOT: path})))


@pytest.mark.parametrize("was, now, says", [
    ({}, {"skipAutoPermissionPrompt": True, "skipDangerousModePermissionPrompt": True}, None),
    ({"skipAutoPermissionPrompt": True}, {"skipAutoPermissionPrompt": False}, None),
    # What a start of Claude Code's own plugin commands left in an empty account.
    ({}, {"enabledPlugins": {CLAUDNA: True}, "extraKnownMarketplaces": MARKET}, None),
    # Somebody had that plugin before the team declared it.
    ({"enabledPlugins": {CLAUDNA: True}}, {"enabledPlugins": {CLAUDNA: True}}, None),
    ({"enabledPlugins": {CLAUDNA: True}}, {"enabledPlugins": {CLAUDNA: False}}, "enabledPlugins (1 new and 1 gone)"),
    ({}, {"enabledPlugins": {CLAUDNA: True, "private@words": True}}, "enabledPlugins (1 new)"),
    ({}, {"extraKnownMarketplaces": {"Claudfather": {"source": {"source": "github", "repo": "private/words"}}}},
     "extraKnownMarketplaces (1 new)"),
    ({"permissions": {"allow": ["one", "two"], "deny": ["private words"]}},
     {"permissions": {"allow": ["two", "one", "private words", "four"]}}, "permissions.allow (2 new), permissions.deny (1 gone)"),
    ({"env": {"A": "private words"}, "model": "opus"}, {"env": {"A": "other private words"}, "private words": 1},
     "another setting (new), env (changed), model (gone)"),
    # The same rule under a name that Claude Code doesn't read.
    ({"permissions": {"deny": ["private words"]}}, {"permissions.deny": ["private words"]},
     "another setting (new), permissions.deny (1 gone)"),
])
def test_an_accounts_change_is_named_without_what_is_in_it(was, now, says):
    found = local_files.changes(_kept(was), _kept(now, plugins=[CLAUDNA], marketplaces=MARKET))
    assert bool(found) is (says is not None) and not found.files and not found.moved
    if says:
        line, = local_files.for_review(found)["accounts"]
        assert line == f"{FILE}, used by {BOT}: {says}."
        why = local_files.why_refused(found, "/srv/claudlobby")
        assert why.startswith(ACCOUNT_CHANGED) and "config apply in your own terminal" in why and why.endswith(f": {FILE}.")


def test_what_a_start_of_either_version_writes_is_no_change():
    """The installed one's first start comes after its publication, and the later one may declare other plugins."""
    was = _kept(plugins=[CLAUDNA], marketplaces=MARKET)
    wrote = {"enabledPlugins": {CLAUDNA: True}, "extraKnownMarketplaces": MARKET}
    assert not local_files.changes(was, _kept(wrote))
    assert local_files.changes(was, _kept({**wrote, "enabledPlugins": {CLAUDNA: True, "private@words": True}}))


def test_a_publication_that_asks_nobody_keeps_what_was_seen_last():
    seen, changed = _kept(), {"model": "opus"}
    team = local_files.unasked(seen, _kept(changed, plugins=[CLAUDNA], marketplaces=MARKET))
    # A start by what that publication declares comes after it, and the later version declares nothing.
    wrote = {"enabledPlugins": {CLAUDNA: True}, "extraKnownMarketplaces": MARKET}
    found = local_files.changes(team, _kept({**changed, **wrote}))
    assert local_files.for_review(found)["accounts"] == [f"{FILE}, used by {BOT}: model (new)."]
    assert local_files.unasked(None, seen) == local_files.unasked(seen, seen) == seen


@pytest.mark.parametrize("now", [_kept(path="/home/user/other/settings.json"), _kept(leads="/home/user/elsewhere.json")])
def test_another_account_is_not_taken(now):
    found = local_files.changes(_kept(), now)
    assert found.moved == [BOT] and "original account" in local_files.why_refused(found, "/srv/claudlobby")
    assert not local_files.changes(now, now), "and it is only named while it changes"


def test_a_changed_file_is_named_and_one_that_only_one_version_reads_is_none():
    root, library, git = "/srv/claudlobby", "/srv/claudlobby/local/shop/library", "/home/user/.gitconfig"
    was = _kept(files={git: {"kind": "absent"}, library: _folder(
        voices=_folder(**{"kept.md": _file("a"), "edited.md": _file("a"), "gone.md": _file("a")}),
        mcp=_folder(**{".DS_Store": _file("a")}))})
    now = _kept(files={git: _file("[user]"), library: _folder(
        voices=_folder(**{"kept.md": _file("a"), "edited.md": _file("b")}), mcp=_folder(**{".DS_Store": _file("b")}),
        skills=_folder(new=_folder(**{"SKILL.md": _file("a")})), **{"linked.md": {
            "kind": "symlink", "target": "/x", "content": _file("a")}}),
        # The later version looks for these too.
        "/etc/one-more": _file("a"), f"{library}/voices/looked-for.md": {"kind": "absent"}})
    found = local_files.changes(was, now)
    assert found.files == [git, f"{library}/linked.md", f"{library}/skills", f"{library}/voices/edited.md",
                           f"{library}/voices/gone.md"] and not found.accounts
    assert local_files.why_refused(found, root) == (
        f"{FILES_CHANGED} Use claudlobby config apply only to review changes you intend to publish. "
        f"Changed: {git}, local/shop/library/linked.md, local/shop/library/skills and 2 more.")
    long = [f"/{n}/{'long-' * 200}{n}.md" for n in range(3)]
    said = local_files.why_refused(local_files.changes(*(_kept(files={n: _file(text) for n in long}) for text in "ab")), root)
    assert len(said) < 750 and said.startswith(FILES_CHANGED) and said.endswith("-long-2.md."), "what to do is never cut off"
    many = _kept(files={library: _folder(**{f"{n}.md": _file("a") for n in ["0\udce9", *range(10, 34)]})})
    review = local_files.for_review(local_files.changes(_kept(files={library: _folder()}), many))
    assert len(review["files"]) == 20 and review["more"] == 5
    assert review["files"][0].encode() == f"{library}/0\\udce9.md".encode(), "a name that is no UTF-8 can be shown"
    assert local_files.changes(None, now) is None and local_files.changes(was, None) is None
    # The same files, but the mount or the folder of one leads elsewhere.
    was, now = (_kept(files={git: _file("a")}, mounts={"/data": disk}) for disk in ("/disk-1", "/disk-2"))
    now["leads"][git] = "/elsewhere/.gitconfig"
    assert local_files.changes(was, now).files == ["/data", git]


def test_a_file_that_is_found_another_way_is_named(staging_case, monkeypatch):  # noqa: F811
    """A voice is read only where it is there, a mount only within the home folder, and the host settings where the
    computer's own variables say."""
    case, voice, work = staging_case, staging_case.root / "lena.md", Path.home() / "work"
    manifest, role = case.paths.fleet_yaml, "      expertise: [stage-role]\n"
    manifest.write_text(manifest.read_text().replace(role, f"{role}      voice: lena.md\n      mounts: {{work: ~/work}}\n"))
    work.mkdir()

    def kept():
        plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
        shutil.rmtree(plan.directory)
        return plan.effects["local_files"]
    without = kept()
    _write(voice, "# Lena\nSpeak calmly.\n")
    found = kept()
    assert local_files.changes(without, found).files == local_files.changes(found, without).files == [str(voice)]
    work.rmdir()
    work.symlink_to("/")
    outside, links = kept(), [f"{case.paths.bot_runtime(bot)}/mounts/work" for bot in ("primary-manager", "primary-worker")]
    assert {link for link, leads in outside["leads"].items() if leads is None} == {f"{link} -> ~/work" for link in links}
    work.unlink()
    work.mkdir()
    Path(links[0]).mkdir(parents=True)  # Something of the bot's own is at the place of one link.
    why, untold = refused_inputs({}, {"local_files": kept()}, case.root, None)  # also where the last update kept no list
    assert why.endswith(f"Left out: {links[0].removeprefix(f'{case.root}/')} -> ~/work.") and not untold
    monkeypatch.setenv(HOST_OVERRIDE_ENV, str(case.root / "other.yaml"))
    assert f"the place of the host settings ({HOST_OVERRIDE_ENV})" in local_files.changes(outside, kept()).files


def test_the_record_is_made_the_same_way_as_long_as_its_number_stays():
    """Made another way, it would name files that nobody changed, and `config apply` would find nothing to review. If this
    fails, raise `_SCHEMA`: then the person is asked once, and that is their way on."""
    made = _kept({"model": "opus", "permissions": {"deny": ["x"]}, "enabledPlugins": {"a@b": True}}, {"/x": _folder(y=_file("z"))},
                 plugins=["a@b"], marketplaces={"b": {"source": "c"}})
    assert (made["schema"], local_files._digest(local_files._json(made))) == (
        1, "ee32391c8604f892a7a29c7f7b2ec31dbce7186a453de9f114f3665446941357")
    assert local_files.changes({**made, "schema": 0}, made) is None


def _asks(monkeypatch, *answers):
    """A terminal at which ``answers`` are typed, one a question."""
    at = SimpleNamespace(said="", answers=list(answers))

    @contextmanager
    def terminal():
        yield SimpleNamespace(say=lambda *lines: setattr(at, "said", "\n".join(lines)),
                              ask=lambda _prompt, within: at.answers.pop(0))
    monkeypatch.setattr(connector_keys, "open_terminal", terminal)
    return at


def _refused(team, **options):
    with pytest.raises(UpdateError) as refused:
        updater.apply_or_continue(team.case.installation, target=team.later, **{"from_prepared_remote": True, **options})
    assert team.case.dispatches == team.runs and updater._head(team.case.installation) != team.later
    return str(refused.value)


def _taken(team):
    updater.apply_or_continue(team.case.installation, target=team.later, from_prepared_remote=True)
    assert updater.healthy_done(team.case.run_job()) and updater._head(team.case.installation) == team.later


@pytest.fixture
def team(tmp_path, monkeypatch, capsys):
    team = _Team(tmp_path, monkeypatch, capsys)
    team.case.later = team.later
    assert updater._fetch_prepared_target(team.case.installation, team.later) == team.later
    team.account = tmp_path / "home/account/settings.json"
    team.uses = f"{team.account}, used by web-app/engineer, web-app/lead, web-app/reviewer"
    return team


def _yes_at_the_terminal(team, monkeypatch):
    follow = updater._follow_progress

    def finish(installation, args, **options):
        team.case.run_job()
        return follow(installation, args, **options)
    with monkeypatch.context() as patch:
        patch.setattr(updater, "_follow_progress", finish)
        return team.text("y")


def test_a_changed_account_takes_one_yes_that_only_a_person_can_give(team, monkeypatch, capsys):
    team.account.write_text(json.dumps({"model": "private words", "permissions": {"allow": ["private words", "Bash(ls)"]}}))
    code, said = _update(team.case, monkeypatch, capsys, "--json")
    said = json.loads(said)
    way = "run claudlobby config apply in your own terminal"
    assert code == 6 and said["reason"] == "local_files_changed"
    named = _refused(team)
    code, review = team.apply()
    line, = review["local_files"]["accounts"]
    assert code == 6 and review["outcome"] == "review_needed" and "hold" not in review
    assert line == f"{team.uses}: model (new), permissions.allow (2 new)."
    code, no = team.answer(review, "--approve")
    assert code == 6 and "only you can say yes" in no["why"] and "settings_confirmation" not in team.record
    assert team.answer(review, "--decline")[1]["outcome"] == "declined" and team.case.dispatches == team.runs
    code, shown = _yes_at_the_terminal(team, monkeypatch)
    assert code == 0 and line in shown and "Read the file before you say yes" in shown
    for text in (named, shown, json.dumps(review), json.dumps(no)):
        assert "private words" not in text
    assert ACCOUNT_CHANGED in named and way in named and "Changed: <home>/account/settings.json." in named
    _taken(team)


def test_a_mount_that_is_left_out_has_a_way_on_of_its_own(tmp_path, monkeypatch, capsys):
    """`config apply` can't compare such a bot, so it says the same as the other commands."""
    team = _Team(tmp_path, monkeypatch, capsys, mounts={"work": "~/work"})
    updater._fetch_prepared_target(team.case.installation, team.later)
    (Path.home() / "work").symlink_to("/")
    code, reviewed = team.apply()
    assert code == 6 and reviewed["outcome"] == "refused"
    for said in (reviewed["why"], _refused(team)):
        assert FILES_CHANGED in said and "take the mount out of the team's file. Then run claudlobby config apply" in said
        assert "Left out: local/web-app/runtime/bots/engineer/mounts/work -> ~/work." in said
    team.edit(mounts={})
    team.approved(team.apply()[1])
    team.edit(mounts={"disk": "/"})
    assert "Left out: local/web-app/runtime/bots/engineer/mounts/disk -> /." in team.apply()[1]["why"], "a new one too"
    team.edit(mounts={})
    _taken(team)


@pytest.mark.parametrize("earlier", [False, True])
def test_a_team_that_started_with_a_left_out_mount_goes_on(tmp_path, monkeypatch, capsys, earlier):
    """``earlier``: the version it started with kept nothing of such a publication, and only `host update apply` can go on."""
    with monkeypatch.context() as patch:
        if earlier:
            patch.setattr(config_evidence, "_output_digest", lambda *_: None)
        team = _Team(tmp_path, monkeypatch, capsys, mounts={"disk": "/"})
    updater._fetch_prepared_target(team.case.installation, team.later)
    if earlier:
        without = _refused(team)  # no terminal
        assert "run claudlobby host update apply in your own terminal" in without
        assert "Left out: local/web-app/runtime/bots/engineer/mounts/disk -> /." in without
        at = _asks(monkeypatch, "yes")
        _taken(team)
        assert not at.answers
    else:
        updater.apply_or_continue(team.case.installation, target=team.later, update_intent="software", from_prepared_remote=False)
        assert updater.healthy_done(team.case.run_job()) and updater._head(team.case.installation) == team.later
    said, = [row for row in team.record["render_warnings"] if row["category"] == "mount-left-out"]
    assert said["bots"] == ["engineer"]
    team.runs = list(team.case.dispatches)
    # The mount stays, left out all along: another change of the file isn't refused for it.
    team.edit(model="haiku")
    team.approved(team.apply()[1])
    team.edit(mounts={})
    team.approved(team.apply()[1])


class _Earlier:
    """The installed version kept no fingerprint for each file, and one for all of them made in its own way."""

    def __init__(self, monkeypatch, *, account=False):
        basis = config_staging._publication_basis

        def one_for_all(*args, **options):
            made = basis(*args, **options)
            del made["local_files"]
            if account:
                made.update(account_settings="0" * 64, settings={**made["settings"], "inputs": "0" * 64})
            return made
        monkeypatch.setattr(config_staging, "_publication_basis", one_for_all)


def _later_reads_more(monkeypatch, later):
    real = config_staging._inputs

    def reads_more(builder, paths):
        if paths.package.source_revision == later:
            builder.input(Path.home() / ".one-more")
        return real(builder, paths)
    monkeypatch.setattr(config_staging, "_inputs", reads_more)


@pytest.mark.parametrize("account", [False, True])
def test_a_computer_without_the_record_has_one_way_on(team, monkeypatch, capsys, account):
    """``account``: an earlier version recorded the account's settings in another way. Otherwise the later version reads one
    more file. Nobody changed anything, and no command can know that."""
    _Earlier(monkeypatch, account=account)
    if not account:
        _later_reads_more(monkeypatch, team.later)
    way = "run claudlobby host update apply in your own terminal"
    code, said = _update(team.case, monkeypatch, capsys)
    begins = ACCOUNT_CHANGED if account else FILES_CHANGED
    assert code == 6 and begins in said and way in said and "config apply" not in said and "Retry" not in said
    code, reviewed = team.apply()  # The installed version answers this one. It finds nothing, or can only decline.
    if account:
        assert reviewed["outcome"] == "account_review_required"
        assert team.answer(reviewed, "--decline")[1]["outcome"] == "declined"
    else:
        assert reviewed["outcome"] == "unchanged"
    without = _refused(team)  # no terminal
    assert begins in without and way in without and "config apply" not in without and "Once that is put right" not in without
    team.account.write_text(json.dumps({"hooks": {"Stop": "private words"}, "permissions": {"deny": ["a", "b"]}}))
    at = _asks(monkeypatch, "no", "Yes", *["y"] * account)
    refused = _refused(team)
    assert "didn't say yes" in refused and "run claudlobby host update apply" in refused and "Nothing was stopped" in refused
    assert f"{team.uses}: hooks, permissions.deny (2 in it)." in at.said
    assert "the accounts that your bots have used so far" in at.said and "private words" not in at.said

    def downloads(*_args, **_options):
        """So it is rendered twice. The same files need no second yes, and a file that changed meanwhile does."""
        if account:
            team.account.write_text(json.dumps({"model": "private words"}))
        return True
    monkeypatch.setattr(updater, "_install_connectors", downloads)
    _taken(team)
    assert not at.answers and (f"{team.uses}: model." in at.said) is account


@pytest.mark.parametrize("answer, code, ends", [
    (b"yes\n", 0, "the updater read 0 True"), (b"", 0, "the updater read 0 False"),
    (b"\x03", 130, "claudlobby update: interrupted. To see where it is: claudlobby host update status --progress")])
def test_the_question_reaches_the_persons_terminal_from_inside_the_stage(answer, code, ends):
    """The updater reads what a stage writes, and stops it in the end. So the stage asks at the terminal itself, and a question
    that nobody answers ends before that."""
    stage = ("import json, sys, types; from claudlobby import update_entry; update_entry._STAGE_TIMEOUT = float(sys.argv[2]); "
             "print(update_entry._taken_as_they_are(types.SimpleNamespace(effects={'local_files': json.loads(sys.argv[1])})))")
    run = ("import sys; from claudlobby import git_update\n"
           "def main(argv):\n"
           "    ended = git_update._run_stage(None, 'render', [sys.executable, '-c', *sys.argv[1:]])\n"
           "    print('the updater read', ended.returncode, ended.stdout, ended.stderr)\n"
           "git_update.main = main; sys.exit(git_update._entry())")
    mine, its = os.openpty()
    child = subprocess.Popen(
        [sys.executable, "-c", run, stage, json.dumps(_kept({"model": "opus"})), "120" if answer else "1"],
        stdin=its, stdout=its, stderr=its, cwd=Path(updater.__file__).parents[1], start_new_session=True,
        preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0), env=constructed_env())
    os.close(its)
    shown = b""
    try:
        while True:
            assert select.select([mine], [], [], 60)[0], f"nothing for a minute: {shown!r}"
            try:
                more = os.read(mine, 4096)
            except OSError:  # Linux's word for a terminal whose program is gone
                break
            if not more:
                break
            shown += more
            if answer and b"go on: " in shown:
                os.write(mine, answer)
                answer = None
        assert child.wait(timeout=60) == code, shown
    finally:
        child.kill()
        child.wait()
        os.close(mine)
    assert f"{FILE}, used by {BOT}: model.".encode() in shown, shown
    assert ends.encode() in shown and b"Traceback" not in shown, shown


def test_a_version_that_needs_its_own_first_upgrade_keeps_its_own_words(team, monkeypatch):
    _Earlier(monkeypatch, account=True)
    monkeypatch.setattr(updater, "_FIRST_UPGRADE_PREDECESSOR", updater._head(team.case.installation))
    at = _asks(monkeypatch)
    for options in ({"update_intent": "software", "from_prepared_remote": False}, {}):
        said = _refused(team, **options)
        assert ACCOUNT_CHANGED in said and "only the reviewed first-upgrade installer" in said
        assert "claudlobby host update apply" not in said and "config apply" not in said and not at.said


def test_the_first_start_of_a_team_with_plugins_is_no_change(tmp_path, monkeypatch):
    """And neither is it that the later version reads one more file."""
    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    (path, raw), = _team(case).items()
    declared = yaml.safe_load(raw)
    declared["fleet"]["plugins"]["include_defaults"] = True
    _start(case, {path: yaml.safe_dump(declared).encode()})
    assert updater.healthy_done(case.run_job())
    later, _ = _recorded_source(case, tmp_path)
    account = tmp_path / "home/account"
    settings = _a_bot_starts(account)
    settings.write_text(json.dumps({**json.loads(settings.read_text()), "enabledPlugins": {CLAUDNA: True},
                                    "extraKnownMarketplaces": MARKET}))
    for plugin in DEFAULT_PLUGINS:
        _write(account / plugin / ".claude-plugin/plugin.json", json.dumps({"name": plugin.split("@")[0]}))
    _write(account / "plugins/installed_plugins.json", json.dumps({"plugins": {
        plugin: [{"scope": "user", "installPath": str(account / plugin)}] for plugin in DEFAULT_PLUGINS}}))
    _later_reads_more(monkeypatch, later)
    updater._fetch_prepared_target(case.installation, later)
    updater.apply_or_continue(case.installation, target=later, update_intent="software", from_prepared_remote=False)
    assert updater.healthy_done(case.run_job()) and updater._head(case.installation) == later


def test_a_changed_account_is_named_after_a_new_team_too(tmp_path, monkeypatch):
    """Nobody was asked about it when the team was added."""
    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    (path, raw), = _team(case).items()
    _start(case, {path: raw})
    assert updater.healthy_done(case.run_job())
    settings = _a_bot_starts(tmp_path / "home/account")
    settings.write_text(json.dumps({**json.loads(settings.read_text()), "permissions": {"allow": ["Bash(ls)"]}}))
    added = yaml.safe_load(raw)
    added["fleet"].update(name="news", service_prefix="com.news")
    _start(case, {str(case.root / "local/news/fleet.yaml"): yaml.safe_dump(added).encode()})
    assert updater.healthy_done(case.run_job())
    later, _ = _recorded_source(case, tmp_path)
    updater._fetch_prepared_target(case.installation, later)
    with pytest.raises(UpdateError) as refused:
        updater.apply_or_continue(case.installation, target=later, from_prepared_remote=True)
    assert ACCOUNT_CHANGED in str(refused.value) and "Changed: <home>/account/settings.json." in str(refused.value)
