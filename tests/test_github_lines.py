"""An update writes each bot's GitHub login down in its ``github`` line where nothing changes for the bot, and leaves any other
as it is and says why (#3402). How the text is written is in ``test_connector_lists``, and what a line does for ``gh`` and
``git`` in ``test_github_login``."""

import json
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import pytest
import yaml

from claudlobby import connector_conversion as conversion, git_update as updater, key_listing
from claudlobby.composer import collect_env_contracts
from claudlobby.config import load_fleet
from claudlobby.connector_lists import rewritten, with_logins
from claudlobby.context import Context
from claudlobby.git_update import UpdateError, read_update
from claudlobby.github_lines import lines_for
from tests.no_team_start import _commit, _run
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_config_install import _file
from tests.test_config_staging import _write, staging_case  # noqa: F401 — a computer whose teams render for real
from tests.test_connector_conversion import (
    _apply_to, _asks, _files, _on_a_computer, _published, _put_in_use, _said, _settings, _store)
from tests.test_github_login import OLDER
from tests.test_update_changed_file import _running
from tests.test_update_later_version import _update

APP = "github_app: {slug: my-app, bot_user_id: 123}"
VALUES = ("export PLANE_EMIT_DISABLED=1\nGITHUB_APP_ID=1\nGITHUB_APP_INSTALLATION_ID=2\n"
          "GITHUB_APP_PRIVATE_KEY_PATH=/home/user/app.pem\n")
NOTHING = "connectors:\n        - github: {login: computer, guide: false}"
CHOOSE = ". To choose that all the same, put `github: {}` into its `connectors:` and run claudlobby config apply"


@pytest.fixture
def case(staging_case, monkeypatch):  # noqa: F811
    """One team, on a version that writes the logins down. No Claude settings of whoever runs the tests count."""
    monkeypatch.setattr("claudlobby.connector_changes.managed_settings_path", lambda: staging_case.root / "managed-settings.json")
    for name in ("connector_conversion", "github_lines"):
        _write(staging_case.package.installation.source / f"claudlobby/{name}.py", "")
    return staging_case


def _team(case, **bots):
    """The team with these bots, each with its own line. Returns the settings file."""
    path = case.paths.fleet_yaml
    head = path.read_text().partition("  bots:\n")[0]
    path.write_text(head + "  bots:\n" + "".join(
        f"    {name.replace('_', '-')}:\n      expertise: [stage-role]\n" + (f"      {line}\n" if line else "")
        for name, line in bots.items()))
    return path


def _checkout(folder, *remotes):
    subprocess.run(["git", "init", "-q", folder], check=True)
    with (folder / ".git/config").open("a") as config:
        config.writelines(f'[remote "{number}"]\n\turl = {remote}\n' for number, remote in enumerate(remotes))


def test_every_bot_that_signs_in_as_before_gets_its_line_and_nobody_is_asked(case, monkeypatch, tmp_path):
    asked, bots = _asks(monkeypatch, "no"), case.paths.runtime_bots
    path = _team(case, primary_manager="", ada="connectors: [{linear: {server: false}}, {github: {server: false}}]  # tasks",
                 bo=APP, cy=APP, dee="connectors: [github]", eli="git_credentials: {OneOrg: ONE_KEY}",
                 fay="connectors: [{github: {login: computer}}]")
    _write(bots / "bo/.env", VALUES)
    _checkout(bots / "bo/projects/site", "git@github.com:OneOrg/site.git", "https://github.com/OneOrg/site")
    (Path.home() / ".gitconfig").write_text("[user]\n\tname = Person\n\temail = person@example.com\n")
    record, old, keys = {}, path.read_text(), collect_env_contracts(load_fleet(path)[0], case.paths)
    files = _files(case, record)
    new = old.replace("    ada:\n", f"      {NOTHING}\n    ada:\n").replace(
        "{github: {server: false}}", "{github: {login: computer}}").replace(
        f"      {APP}\n    cy:\n", f"      {APP}\n      connectors:\n        - github: {{login: app, guide: false}}\n    cy:\n")
    assert files == {path: (old.encode(), new.encode())} and asked.asked == 0
    assert record["logins"] == {str(path): {"lists": False, "bots": ["ada", "bo", "primary-manager"]}}
    assert record["logins_left"] == [
        "primary/cy keeps its older GitHub settings, because it has no GITHUB_APP_ID, GITHUB_APP_INSTALLATION_ID and "
        "GITHUB_APP_PRIVATE_KEY_PATH of its own. claudlobby --fleet primary connector link github --existing saves what is "
        "missing, and the next update looks again."]
    # What the bots get. Only the App's bot has files of another form, and no bot has a guide or a server that it had not.
    was = _published(case)[1]
    (case.root / "state/update-work/render").rename(tmp_path / "before")
    now = _published(case, rewritten=files)[1]
    differs = {str(Path(target).relative_to(bots)) for target in was.keys() | now.keys()
               if Path(target).is_relative_to(bots) and was.get(target) != now.get(target)
               and not target.endswith("/composed.json")}
    assert differs == {f"{bot}/bot.conf" for bot in ("primary-manager", "ada", "bo")} | {"bo/.gitconfig", "bo/tools/gh"}
    before, after = (made[f"{bots}/bo/.gitconfig"][2].decode().partition("\n[user]")[2].partition("\n[")[0].strip()
                     for made in (was, now))
    assert before == after != ""  # the author of a commit
    # With it in the file, there is nothing left to write, and the key of the one bot with the server stays that bot's.
    path.write_bytes(new.encode())
    assert collect_env_contracts(load_fleet(path)[0], case.paths) == keys
    assert next(key for key in keys if key.name == "GITHUB_PAT").bot_attached == {"dee", "ada", "fay"}
    again = {"logins": "of a run that was cut off"}
    assert _files(case, again) == {} and again == {"logins_left": record["logins_left"]}


def test_the_place_for_a_missing_key_stays_with_the_one_bot_that_has_the_server(case):
    """Also where the others have GitHub's guide from the team."""
    path = _team(case, primary_manager="", dee="connectors: [github]")
    text = path.read_text().replace("    channels: []\n", "    channels: []\n    connectors: [{github: {server: false}}]\n")
    for own in "[]", "[{github: {login: computer}}]", "[{github: {login: computer, guide: false}}]":
        path.write_text(text.replace("    dee:\n", f"      connectors: {own}\n    dee:\n"))
        [key] = [key for key in collect_env_contracts(load_fleet(path)[0], case.paths) if key.name == "GITHUB_PAT"]
        assert key.bot_attached == {"dee"}, own


def test_a_bot_whose_gh_has_a_saved_token_keeps_its_settings_and_the_others_get_their_line(case, monkeypatch):
    """Its git may have another login than its gh, and a line names one for both. Nobody is asked, and no value is told."""
    path, bots, asked = _team(case, primary_manager="", ada=APP, bo="", cy="connectors: [{github: {server: false}}]", dee=""), (
        case.paths.runtime_bots), _asks(monkeypatch, "no")
    _write(bots / "ada/.env", VALUES + "GITHUB_TOKEN=made-up-7q9z\n")
    for bot in "bo", "cy", "dee":
        _write(bots / bot / ".env", "GH_TOKEN=made-up-7q9z\n")
    record, both = {}, ", and a line names one login for both"
    old = path.read_text()
    assert _files(case, record) == {path: (old.encode(), old.replace("    ada:\n", f"      {NOTHING}\n    ada:\n").encode())}
    assert asked.asked == 0 and record["logins"] == {str(path): {"lists": False, "bots": ["primary-manager"]}}
    computers = "its `gh` signs in with GH_TOKEN and its `git` with what this computer has for it" + both
    assert record["logins_left"] == [f"primary/{bot} keeps its older GitHub settings, because {why}" for bot, why in (
        ("ada", "its `gh` signs in with GITHUB_TOKEN and its `git` as the team's App" + both
         + CHOOSE.replace("{}", "{login: app, guide: false}") + "."),
        ("bo", computers + CHOOSE.replace("{}", "{login: {key: GH_TOKEN}, guide: false}") + ". The same goes for primary/dee."),
        ("cy", computers + CHOOSE.replace("{}", "{login: {key: GH_TOKEN}}") + "."))]
    # What it says to write is that login for both.
    path.write_text(old.replace("    dee:\n", "    dee:\n      connectors: [github: {login: {key: GH_TOKEN}, guide: false}]\n"))
    assert "dee" not in str(lines_for(Context(case.paths, *load_fleet(path))))


def test_a_bot_whose_git_would_reach_github_in_another_way_keeps_its_settings(case, monkeypatch):
    """By the older App setting only the two usual spellings go over HTTPS. The rest use the person's own SSH key. A token that
    the person's git settings put into GitHub's address counts with that setting too, and not beside the line."""
    path, bots = _team(case, primary_manager="", ada=APP), case.paths.runtime_bots
    _write(bots / "ada/.env", VALUES)
    _checkout(case.root / "elsewhere/site", "github.com:OneOrg/site", "git@github.com:OneOrg/site")
    (bots / "ada/mounts").mkdir()
    (bots / "ada/mounts/code").symlink_to(case.root / "elsewhere")  # a folder of checkouts
    asked, old = _asks(monkeypatch, "no"), path.read_text()

    def stays(address):
        record = {}
        assert _files(case, record) == {path: (old.encode(), old.replace("    ada:\n", f"      {NOTHING}\n    ada:\n").encode())}
        assert asked.asked == 0 and record["logins_left"] == [
            f"primary/ada keeps its older GitHub settings, because with a line git would reach {address} at another address or "
            "with another login" + CHOOSE.replace("{}", "{login: app, guide: false}") + "."]

    stays("github.com:OneOrg/site")
    (case.root / "elsewhere/site/.git/config").write_text('[remote "one"]\n\turl = https://github.com/OneOrg/site\n')
    theirs = "x:made-up-7q9z"
    (Path.home() / ".gitconfig").write_text(f'[url "https://{theirs}@github.com/"]\n\tinsteadOf = https://github.com/\n')
    stays("https://…@github.com/OneOrg/site")


def test_a_bot_that_would_get_anything_else_with_its_line_keeps_its_settings(case, monkeypatch):
    path = _team(case, primary_manager="", ada="")
    real, folder = conversion.lines_for, case.paths.bot_runtime("ada")
    monkeypatch.setattr(conversion, "lines_for", lambda context: (
        {**real(context)[0], "ada": {"login": "computer"}}, {}))  # which brings the guide
    record = {}
    assert list(_files(case, record)) == [path] and record["logins"][str(path)]["bots"] == ["primary-manager"]
    assert record["logins_left"] == ["primary/ada keeps its older GitHub settings, because a line would also change "
                                     ".claude/settings.local.json and CLAUDE.md" + CHOOSE.replace("{}", "{login: computer}") + "."]
    # A file of the whole team that differs counts for each bot that gets a line.
    conf, other = {f"{folder}/bot.conf": ("file", 0o600, b"")}, "/data/shared"
    assert conversion._changed({folder: {"login": "computer"}}, {**conf, other: ("file", 0o600, b"a")}, dict(conf)) == {
        folder: "a line would also change /data/shared"}


def test_lines_that_cannot_be_compared_are_not_written_and_hold_nothing_up(case, monkeypatch):
    path, real = _team(case, primary_manager=""), conversion._render_configuration

    def render(*args, **options):
        if options["as_it_was"]:
            return real(*args, **options)
        raise RuntimeError("bot primary-manager:\n  something is wrong")
    monkeypatch.setattr(conversion, "_render_configuration", render)
    record = {}
    assert _files(case, record) == {} and record == {"logins_left": [
        f"{path} doesn't say which GitHub login its bots have: bot primary-manager: something is wrong. The older settings "
        "are read."]}

    def refuses(_was):
        raise UpdateError("nobody can say which file changed")
    with pytest.raises(UpdateError, match="nobody can say"):  # that is about the update, and is asked there
        conversion.rewritten_files(_store(case), {}, case.package, [case.paths], refuses)


def test_the_question_for_the_one_list_is_about_that_alone_and_the_lines_come_with_the_yes(case, monkeypatch):
    path = _team(case, primary_manager="integrations: [linear]")
    path.write_text(path.read_text() + "    cy: {expertise: [stage-role], integrations: style, env: {OTHER: made-up-7q9z}}\n")
    _write(path.parent / "library/integrations/style.md", "# Style\nWrite short sentences.\n")
    asked, record, old = _asks(monkeypatch, "yes"), {}, path.read_bytes()
    lists = rewritten(old, lambda name: name == "linear")  # which has a server
    assert _files(case, record) == {path: (old, with_logins(lists, dict.fromkeys(
        ("primary-manager", "cy"), {"login": "computer", "guide": False})))}
    shown = "\n".join(asked.lines)
    assert asked.asked == 1 and "  + Write short sentences." in shown and "github" not in shown.lower() and "7q9z" not in shown
    assert "  -     cy: {expertise: [stage-role], integrations: style, env: {OTHER: …}}\n" in shown
    assert record["settings_yes"] and record["logins"] == {str(path): {"lists": True, "bots": ["cy", "primary-manager"]}}


def test_where_git_goes_is_compared_as_it_is(tmp_path, monkeypatch):
    """Nothing shows what stands before the @ of an address, which can be a key, and another one there is a change. The App has
    no gists."""
    _checkout(tmp_path / "one", "https://github.com/OneOrg/x", "https://gist.github.com/1.git", "work:y")
    own = '[url "https://{}@git.example/"]\n\tinsteadOf = work:\n'
    was, other = own.format("person:made up-7q9z"), own.format("person:made-up-too")
    gists = '[credential "https://gist.github.com"]\n\thelper = x\n'
    assert conversion._git_differs(tmp_path, was.encode(), (was + gists).encode()) == ["https://gist.github.com/1.git"]
    assert conversion._git_differs(tmp_path, was.encode(), other.encode()) == ["https://…@git.example/y"]
    # With a line git pushes only to those addresses of a remote that the line's settings are about.
    with (tmp_path / "one/.git/config").open("a") as config:
        config.write('[remote "both"]\n\turl = https://github.com/OneOrg/x\n\turl = git@git.example:x\n')
    _checkout(tmp_path / "two", "https://github.com/OneOrg/y")
    pushes = was + '[url "https://github.com/"]\n\tpushInsteadOf = https://github.com/\n'
    assert conversion._git_differs(tmp_path, was.encode(), pushes.encode()) == ["git@git.example:x"]
    assert conversion._git_differs(tmp_path, was.encode(), was.encode()) == []


def test_a_bot_whose_login_nobody_can_tell_gets_no_line_and_the_reason_is_told(case, monkeypatch):
    bots, token = case.paths.runtime_bots, "made-up-7q9z"
    path = _team(case, primary_manager="", ada="", bo="", cy="", dee="", eli="", gus="", hal="",
                 fay="connectors: [{github-app: {server: false}}]")
    _write(bots / "ada/.env", "[ -f ~/.more ] && . ~/.more\n")
    _write(bots / "hal/.env", "GITHUB_TOKEN=made-up-too\n")
    for bot, content in (("primary-manager", ""), ("bo", json.dumps({"env": {"GH_TOKEN": token}})), ("cy", "{"),
                         ("dee", json.dumps({"env": {"GH_TOKEN": "", "GITHUB_ENTERPRISE_TOKEN": token}}))):
        _write(bots / bot / ".claude/settings.json", content)
    has = {"eli": {"GITHUB_TOKEN": token}, "gus": None, "hal": {"GH_TOKEN": token, "GITHUB_TOKEN": "made-up-too"}}
    monkeypatch.setattr(key_listing, "_started_with", lambda _context, bot: has.get(bot, {}))
    lines, left = lines_for(Context(case.paths, *load_fleet(path)))
    assert list(lines) == ["primary-manager"]
    way, again = ". To name its login all the same, write its `github` line yourself and run claudlobby config apply", (
        " the next update looks again")
    first = ", which `gh` takes before any other login"
    assert left == {bot: why + ("" if why.endswith(again) else way) for bot, why in {
        "ada": f"a line in {bots}/ada/.env may set GH_TOKEN in a form this check cannot read",
        "bo": f"{bots}/bo/.claude/settings.json gives it a GH_TOKEN{first}, a line's too. Once it is taken out there, `gh` signs "
              f"in with what else the bot has, and{again}",
        "cy": f"{bots}/cy/.claude/settings.json can't be read, and it can give the bot a GH_TOKEN. Once it can be read,{again}",
        "dee": f"{bots}/dee/.claude/settings.json gives it a GITHUB_ENTERPRISE_TOKEN{first} at the GitHub of a company's own",
        "eli": "its running session has a GITHUB_TOKEN that none of its settings give",
        "gus": "nobody can tell which tokens its running session has",
        "hal": "its running session has a GH_TOKEN that none of its settings give"}.items()}


def test_a_bots_session_is_looked_at_without_the_version_that_is_in_place(case, monkeypatch):
    """An update asks as the version that it brings, which no team was published by yet. What can't be read is no answer."""
    context, tmux = Context(case.paths, *load_fleet(_team(case, primary_manager="", ada=""))), Mock(return_value=None)
    folder = case.paths.bot_runtime("ada")
    _write(folder / "bot.conf", "")
    assert key_listing._started_with(context, "ada") is None  # it was set up, and nothing says how its session is called
    (folder / "bot.conf").unlink()
    monkeypatch.setattr("claudlobby.supervision_inventory.Adapter.session_process", tmux)
    monkeypatch.setattr(key_listing.session_environment, "read", {4711: {"GH_TOKEN": "x"}}.get)

    def has(answer):
        tmux.side_effect = [answer]
        return key_listing._started_with(context, "ada")

    assert has(4711) == {} and not tmux.called  # it was never set up
    _write(folder / "bot.conf", "TMUX_SOCKET=t-ada\n")
    with TemporaryDirectory(dir="/tmp") as short:  # a socket's path has to be
        at = Path(short) / "t-ada"
        monkeypatch.setattr("claudlobby.standalone.supervision_inventory.private_socket_path", lambda *_: at)
        assert has(None) == {} and tmux.call_args.args == (folder, "t-ada", "/tmp")
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(at))
            server.listen()
            assert has(4711) == {"GH_TOKEN": "x"}
            for unseen in 4712, 0, None, subprocess.TimeoutExpired("tmux", 30):
                assert has(unseen) is None, unseen
        assert at.exists() and has(0) == {}  # tmux leaves its socket behind


def test_claudlobby_update_writes_no_line_and_goes_through(case, monkeypatch):
    record, asked, old = _put_in_use(case), _asks(monkeypatch, "yes"), case.paths.fleet_yaml.read_bytes()
    _write(case.root / ".env", "export PLANE_EMIT_DISABLED=1\nGITHUB_TOKEN=made-up\n")
    before = dict(record)
    assert _files(case, record) == {} and record == before and asked.asked == 0
    assert case.paths.fleet_yaml.read_bytes() == old


def _elsewhere(path):
    text = path.read_text()
    bots = text[text.index("    primary-manager:\n"):]
    path.write_text("all: &all\n" + bots + text.replace(bots, "    <<: *all\n"))


def _link(path):
    path.rename(path.with_name("elsewhere.yaml"))
    path.symlink_to("elsewhere.yaml")


@pytest.mark.parametrize(("change", "why"), [
    (_link, "it is a link to another file"),
    (_elsewhere, "its bots are written in a way that an update can't change in place")])
def test_a_file_that_cannot_get_the_lines_holds_nothing_up_and_is_told(case, change, why):
    path = _team(case, primary_manager="", ada="")
    change(path)
    record = {}
    assert _files(case, record) == {}
    left = f"{path} doesn't say which GitHub login its bots have: {why}. The older settings are read."
    assert record == {"logins_left": [left]}
    assert _said(record, case.root) == left.replace(str(case.root), "<data root>")
    # Beside the reason why such a file keeps its two lists, nothing is said of a login.
    path.write_text(path.read_text().replace("    ada:\n", "    ada:\n      integrations: [linear]\n"))
    assert _files(case, record) == {} and list(record) == ["lists_kept"]


def test_the_line_is_the_one_that_was_worked_out_for_each_older_setting(case):
    """That table shows with a real git and the bot's own ``gh`` what each setting and its line sign in with. A bot with a
    server or with other logins for some owners gets no line yet, and one with a saved token is told its line."""
    _write(case.root / ".env", VALUES)
    path, wrong = _team(case, primary_manager=""), []
    text = path.read_text()
    for name, (settings, _gh, _git, line, _wants, _asked) in OLDER.items():
        path.write_text(text + "".join(
            f"      {key}: {yaml.safe_dump(value, default_flow_style=True).strip()}\n" for key, value in settings.items()))
        found, lacking = lines_for(Context(case.paths, *load_fleet(path)))
        line = {**line, **({} if "github" in settings.get("integrations", ()) else {"guide": False})}
        if "variable" in name:
            right = found == {} and conversion.to_choose(line) in lacking["primary-manager"]
        else:
            right = (found, lacking) == ({} if "server" in name or "for some" in name else {"primary-manager": line}, {})
        if not right:
            wrong.append((name, found, lacking))
    assert wrong == []


@pytest.mark.parametrize(("lists", "kept", "said"), [
    (False, None, "<data root>/fleet.yaml has a `github` line for ada and bo now, which names the login for `gh` and `git`. "
                  "That changed nothing for a bot."),
    (True, None, "<data root>/fleet.yaml has one list now, `connectors:`, in place of `mcp:` and `integrations:`. {} "
                 "<data root>/fleet.yaml also has a `github` line for ada and bo now, which names the login for `gh` and `git`. "
                 "That changed nothing for a bot."),
    (False, "No space left on device",
     "<data root>/fleet.yaml couldn't be replaced (No space left on device), so it doesn't have a `github` line for ada and bo. "
     "Nothing is different for a bot. claudlobby config apply puts it in use as it is, and the next update after that tries "
     "again."),
])
def test_the_end_of_the_update_says_which_bots_got_a_line(tmp_path, lists, kept, said):
    path = str(tmp_path / "fleet.yaml")
    record = {"logins": {path: {"lists": lists, "bots": ["ada", "bo"]}}, "publication": {"rows": [
        {"target": path, "rewritten": True, "status": "left" if kept else "applied", "left": kept}]}}
    assert _said(record, tmp_path) == said.format("Nothing changed for a bot.")
    if lists:
        assert _said({**record, "settings_yes": "x"}, tmp_path) == said.format("You said yes to what that changed.")


def test_a_whole_update_writes_the_lines_and_the_next_one_finds_nothing_to_do(monkeypatch, capsys):
    case, path, _before = _on_a_computer(monkeypatch, "integrations: [linear]")
    head = updater._head(case.installation)
    _file(case.installation.source / "claudlobby/github_lines.py", b"# fixture: it is there\n")
    brings = _commit(case.installation, "It writes the logins down")
    _run(["git", "-C", case.installation.source, "checkout", "--quiet", head], case.root)
    # The update that brings this puts the one list in, as the version before it did, and no login.
    assert _apply_to(case, brings)["phase"] == "done" and b"github:" not in path.read_bytes()
    lists = path.read_bytes()
    assert _apply_to(case, case.add_target())["phase"] == "done" and _running(case)
    bots = list(load_fleet(_settings(case))[0].bots)
    assert path.read_bytes() == with_logins(lists, dict.fromkeys(bots, {"login": "computer", "guide": False})) != lists
    said = updater._settings_files(read_update(case.installation))
    assert said.startswith("<data root>/local/web-app/fleet.yaml has a `github` line for ") and said.endswith(
        " now, which names the login for `gh` and `git`. That changed nothing for a bot. The file from before is beside it: "
        "fleet.yaml.before-connectors-2.")
    case.later = case.add_target("The next one")
    capsys.readouterr()
    assert _update(case, monkeypatch, capsys)[0] == 0 and updater._head(case.installation) == case.later
    assert updater._settings_files(read_update(case.installation)) is None
