"""The login that a bot's ``github`` line names (#3402): how the line is read, and that ``gh`` and ``git`` both sign in
with it and with nothing else.

What counts is run for real: the bot's composed settings are sourced as at a start, and then real git and the composed
``gh`` wrapper are asked for each owner. Every other login lies ready beside the right one, so that any use of it shows:
a computer that is signed in, both of gh's variables, the App and two keys. Each value says whose it is. The gh program
and what mints for the App are stand-ins. Nothing reaches GitHub.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import subprocess

import pytest
import yaml

from claudlobby import composer
from claudlobby.config import load_fleet
from claudlobby.connectors import of_origin, title
from claudlobby.credentials import declared_by_bot, declared_for_fleet
from claudlobby.github_login import APP, COMPUTER, Login, Logins, named, of_gh, of_git
from tests.conftest import _write_exec, load_lib_module, make_paths

NATIVE = Path(__file__).parents[1] / "claudlobby" / "_runtime_scripts"
MAIN, OTHER = {"key": "MAIN_KEY"}, {"key": "OTHER_KEY"}
PORT_443, GIST = "ssh://git@" + "ssh.github.com:443/", "git@" + "gist.github.com:"
KEYS = ("MAIN_KEY", "OTHER_KEY", "GH_TOKEN", "GITHUB_TOKEN")
WHO, APPS = {"slug": "my-app", "bot_user_id": 123}, "123+my-app[bot]@users.noreply.github.com"

_GH = """#!/bin/bash
has="${GH_TOKEN:-${GITHUB_TOKEN:-computer}}"
case "$1 $2" in
"auth git-credential") [ "$3" = get ] && printf 'username=person\\npassword=%s\\n' "$has" ;;
*) echo "$has" ;;
esac
"""


def _fleet(root: Path, bot: dict, defaults: dict, team: str = "crew"):
    file = root / "fleet.yaml"
    file.write_text(yaml.safe_dump({"fleet": {
        "name": team, "manager": "writer", "service_prefix": "com.example.crew", "defaults": defaults,
        "bots": {"writer": {"expertise": ["x"], **bot}}}}))
    return load_fleet(file)[0]


class Signs:
    """A bot whose files are composed from ``bot`` and ``defaults``, and what its ``gh`` and ``git`` sign in with."""

    def __init__(self, root: Path, monkeypatch, bot: dict, defaults: dict, team: str, persons: str | None):
        root.mkdir()
        fleet, paths = _fleet(root, bot, defaults, team), make_paths(root)
        self.home, self.bot_dir = root / "home", paths.bot_runtime("writer")
        native, real = root / "native", root / "real"
        for folder in (self.home, native, real, self.bot_dir / "tools"):
            folder.mkdir(parents=True)
        _write_exec(real / "gh", _GH)
        _write_exec(native / "mint-github-token.sh", "#!/bin/bash\necho app\n")
        _write_exec(native / "git-credential-github-app",
                    "#!/bin/bash\ngrep -qx host=github.com && printf 'username=x\\npassword=app\\n'\n")
        _write_exec(real / "ask", "#!/bin/bash\necho asked\n")
        (native / "gh-command.py").symlink_to(NATIVE / "gh-command.py")
        person = self.home / "person.gitconfig"
        person.write_text("[user]\n\tname = Person\n\temail = person@example.com\n"
                          + (f"[credential]\n\thelper = !{real}/gh auth git-credential\n" if persons is None else persons))
        monkeypatch.setattr(composer, "_resolve_gh_executable", lambda: str(real / "gh"))
        monkeypatch.setattr(composer, "_operator_gitconfig", lambda: person)
        self.bot = fleet.bots["writer"]
        self.conf = composer.compose_bot_conf(self.bot, fleet, paths)
        baked = replace(paths, package=replace(paths.package, native=native))
        self.gitconfig = composer.compose_bot_gitconfig(self.bot, baked, fleet.name)
        written = {"tools/gh": composer.compose_tool_outputs(self.bot, fleet, paths, self.bot_dir)["gh"], "bot.conf": self.conf,
                   composer.GITCONFIG_FILENAME: self.gitconfig,
                   composer.GH_APP_IDENTITY_FILENAME: composer.compose_bot_gitconfig_app_identity(self.bot)}
        for name, text in written.items():
            if text is not None:
                (self.bot_dir / name).write_text(text)
        (self.bot_dir / "tools" / "gh").chmod(0o755)
        self.env = {
            **{name: name for name in KEYS}, "HOME": str(self.home), "BOT_DIR": str(self.bot_dir),
            "CLAUDLOBBY_NATIVE_DIR": str(native), "PATH": f"{real}:/usr/bin:/bin:/usr/sbin:/sbin", "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": str(real / "ask"), "GIT_CONFIG_GLOBAL": str(person)}

    def run(self, command: str, stdin: str = "", cwd: Path | None = None) -> subprocess.CompletedProcess:
        """``command`` in the bot's shell, as it is after a start: the keys' files first, then ``bot.conf``."""
        return subprocess.run(
            ["/bin/bash", "-c", f'. "$BOT_DIR/bot.conf"; export CLAUDLOBBY_NATIVE_DIR="{self.env["CLAUDLOBBY_NATIVE_DIR"]}"\n'
             + command], input=stdin, env=self.env, cwd=cwd or self.home, capture_output=True, text=True)

    def gh(self, owner: str) -> str:
        return self.run(f"gh pr list -R {owner}/site").stdout.strip()

    def git(self, owner: str, host: str = "github.com") -> str:
        """The password that git has for a repository, as it would for a push. Without one it asks."""
        out = self.run("git credential fill", f"protocol=https\nhost={host}\npath={owner}/site.git\n\n").stdout
        return "".join(line.partition("=")[2] for line in out.splitlines() if line.startswith("password="))

    def addresses(self, url: str) -> set[str]:
        """Where git goes for a remote with this address: to fetch and to push."""
        said = self.run(f"rm -rf at && git init -q at && git -C at remote add origin {url} && git -C at remote -v").stdout
        return {line.split()[1] for line in said.splitlines()}


@pytest.fixture
def signs(tmp_path, monkeypatch):
    def compose(bot: dict | None = None, *, defaults: dict | None = None, line=None, team: str = "crew",
                persons: str | None = None) -> Signs:
        given = {**(bot or {}), **({"connectors": [{"github": line}]} if line is not None else {})}
        return Signs(tmp_path / f"at-{len(list(tmp_path.iterdir()))}", monkeypatch, given, defaults or {}, team, persons)
    return compose


def _read(tmp_path, bot: dict, defaults: dict | None = None):
    return _fleet(tmp_path, bot, defaults or {}).bots["writer"]


# --- whose login -------------------------------------------------------------

LINES = {
    "the computer": ({"login": "computer"}, {"Any": "computer"}),
    "the app": ({"login": "app"}, {"Any": "app"}),
    "a key": ({"login": MAIN}, {"Any": "MAIN_KEY"}),
    "the computer, and others": ({"login": "computer", "owners": {"OneOrg": "app", "OtherOrg": OTHER}},
                                 {"OneOrg": "app", "OtherOrg": "OTHER_KEY", "Any": "computer", "OneOrg-labs": "computer"}),
    "the app, and others": ({"login": "app", "owners": {"OneOrg": "computer", "OtherOrg": OTHER}},
                            {"OneOrg": "computer", "OtherOrg": "OTHER_KEY", "Any": "app"}),
    "a key, and others": ({"login": MAIN, "owners": {"OneOrg": "app", "OtherOrg": "computer"}},
                          {"OneOrg": "app", "OtherOrg": "computer", "Any": "MAIN_KEY"}),
    "a key with gh's own name": ({"login": {"key": "GH_TOKEN"}, "owners": {"OneOrg": "computer", "OtherOrg": OTHER}},
                                 {"OneOrg": "computer", "OtherOrg": "OTHER_KEY", "Any": "GH_TOKEN"}),
    "a key with gh's second name": ({"login": {"key": "GITHUB_TOKEN"}, "owners": {"OneOrg": "computer"}},
                                    {"OneOrg": "computer", "Any": "GITHUB_TOKEN"}),
    "an owner with the usual login": ({"login": "app", "owners": {"OneOrg": "app"}}, {"OneOrg": "app", "Any": "app"}),
}


@pytest.mark.parametrize("line, wants", LINES.values(), ids=LINES)
def test_gh_and_git_sign_in_with_the_login_that_the_line_names(signs, line, wants):
    bot = signs(line=line)
    assert {owner: (bot.gh(owner), bot.git(owner)) for owner in wants} == {
        owner: (login, login) for owner, login in wants.items()}


@pytest.mark.parametrize("persons", ["", """
[url "git@github.com:"]
	insteadOf = https://github.com/
	pushInsteadOf = https://github.com/
"""], ids=["plain", "a person who takes SSH for HTTPS"])
@pytest.mark.parametrize("line, wants", LINES.values(), ids=LINES)
def test_an_address_becomes_https_where_a_token_signs_in(signs, line, wants, persons):
    bot = signs(line=line, persons=persons)
    ways = "https://github.com/", "git@github.com:", "ssh://git@github.com/", PORT_443
    for owner, login in wants.items():
        for way in ways[1:] if login == "computer" else ways:
            assert bot.addresses(f"{way}{owner}/x") == {f"{way if login == 'computer' else ways[0]}{owner}/x"}


@pytest.mark.parametrize("line, wants", [({"login": MAIN}, "MAIN_KEY"), ({"login": "app"}, "asked"),
                                         ({"login": "computer", "owners": {"OneOrg": MAIN}}, "computer")])
def test_a_gist_has_the_usual_login_or_none(signs, line, wants):
    bot = signs(line=line)
    assert bot.git("someone", "gist.github.com") == wants
    assert bot.addresses(f"{GIST}abc.git") == {f"{GIST if wants == 'computer' else 'https://gist.github.com/'}abc.git"}


@pytest.mark.parametrize("line", [{"login": "computer"}, {"login": "computer", "owners": {"OneOrg": "computer"}}])
def test_a_line_with_this_computers_login_leaves_the_persons_git_as_it_is(signs, line):
    bot = signs(line=line)
    assert bot.gitconfig is None and "GIT_CONFIG_GLOBAL" not in bot.conf


def test_gh_signs_in_for_git_where_the_person_has_nothing_else(signs):
    bot = signs(line={"login": "computer", "owners": {"OneOrg": "app"}}, persons="")
    assert (bot.git("Any"), bot.git("OneOrg")) == ("computer", "app")


def test_a_line_without_a_login_changes_nothing(signs):
    plain, none = signs({"connectors": ["github"]}), signs({})
    assert named(plain.bot) is None and plain.gitconfig is None
    assert plain.gh("Any") == none.gh("Any") == "GH_TOKEN" and "unset GH_TOKEN" not in plain.conf


def test_gh_takes_the_owner_of_the_checkout_that_it_runs_in(signs):
    bot = signs(line={"login": "computer", "owners": {"OneOrg": "app"}})
    here = bot.home / "site"
    bot.run(f"git init -q {here} && git -C {here} remote add origin git@github.com:oneorg/site.git")
    assert bot.run("gh pr list", cwd=here).stdout.strip() == "app"
    assert bot.run("gh pr list -R Third/site", cwd=here).stdout.strip() == "computer"
    assert bot.run("GH_REPO=OneOrg/site gh run list").stdout.strip() == "app"


def test_the_owner_of_a_checkout_is_not_guessed_where_git_does_not_answer(monkeypatch):
    reader = load_lib_module("gh-command")
    monkeypatch.setattr(reader, "git", lambda *args: None)
    with pytest.raises(SystemExit, match="git didn't say which repository this is"):
        reader.owner(reader.read(["pr", "list"]), "/any", None)
    assert reader.owner(reader.read(["pr", "list", "-R", "OneOrg/x"]), "/any", None) == "OneOrg"


def test_the_owner_of_a_checkout_that_git_cannot_read_is_not_guessed(tmp_path):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    (tmp_path / ".git" / "config").write_text("[broken")
    (tmp_path / "deeper").mkdir()
    reader = load_lib_module("gh-command")
    for here in (tmp_path, tmp_path / "deeper"):
        with pytest.raises(SystemExit, match="git didn't say which repository this is: .*config"):
            reader.owner(reader.read(["api", "graphql"]), str(here), None)


# --- a login that fails is never replaced --------------------------------------


@pytest.mark.parametrize("team, said", [("crew", "crew"), ("the \\ writer's", """'the \\ writer'"'"'s'""")])
@pytest.mark.parametrize("line, owner, whose", [
    ({"login": MAIN}, "Any", "MAIN_KEY has no value here, and it is the GitHub login of this bot."),
    ({"login": "computer", "owners": {"OneOrg": MAIN}}, "OneOrg",
     "MAIN_KEY has no value here, and it is the GitHub login of this bot for OneOrg."),
])
def test_a_key_without_a_value_stops_both_and_says_how_to_set_it(signs, line, owner, whose, team, said):
    bot = signs(line=line, team=team)
    bot.env["MAIN_KEY"] = ""
    gh = bot.run(f"gh pr list -R {owner}/site")
    git = bot.run("git credential fill", f"protocol=https\nhost=github.com\npath={owner}/site.git\n\n")
    for ran in (gh, git):
        assert ran.returncode and not ran.stdout
        assert f"{whose} A person sets it with: claudlobby --fleet {said} connector keys set MAIN_KEY\n" in ran.stderr


def test_an_app_that_gives_no_token_stops_both(signs):
    bot = signs(line={"login": "computer", "owners": {"OneOrg": "app"}})
    native = Path(bot.env["CLAUDLOBBY_NATIVE_DIR"])
    _write_exec(native / "mint-github-token.sh", "#!/bin/bash\nexit 1\n")
    _write_exec(native / "git-credential-github-app", "#!/bin/bash\necho quit=1\n")
    assert bot.run("gh pr list -R OneOrg/site").returncode == 1
    assert (bot.gh("OneOrg"), bot.git("OneOrg"), bot.gh("Any"), bot.git("Any")) == ("", "", "computer", "computer")


def test_a_call_whose_owner_cannot_be_told_does_not_run(signs):
    bot = signs(line={"login": "computer", "owners": {"OneOrg": "app"}})
    (Path(bot.env["CLAUDLOBBY_NATIVE_DIR"]) / "gh-command.py").unlink()
    ran = bot.run("gh pr list -R OneOrg/site")
    assert ran.returncode == 1 and not ran.stdout and "it could not be told whose repository this is about" in ran.stderr


def test_git_names_the_key_that_github_refused(signs):
    bot = signs(line={"login": "computer", "owners": {"OneOrg": MAIN}})
    refused = "protocol=https\nhost=github.com\npath=OneOrg/site.git\nusername=x-access-token\npassword=MAIN_KEY\n\n"
    assert "GitHub refused MAIN_KEY, the login of this bot for OneOrg" in bot.run("git credential reject", refused).stderr


# --- whose name is on a commit --------------------------------------------------


@pytest.mark.parametrize("line, projects, ours, theirs", [
    ({"login": "app"}, False, APPS, APPS),
    ({"login": "computer", "owners": {"OneOrg": "app"}}, False, APPS, "person@example.com"),
    ({"login": "computer", "owners": {"OneOrg": "app"}}, True, APPS, "writer@crew.invalid"),
    ({"login": MAIN}, False, "person@example.com", "person@example.com"),
    ({"login": MAIN}, True, "writer@crew.invalid", "writer@crew.invalid"),
    ({"login": "computer"}, True, "writer@crew.invalid", "writer@crew.invalid"),
])
def test_a_commit_has_the_apps_name_where_the_app_signs_in(signs, line, projects, ours, theirs):
    project = {"projects": [{"name": "site", "origin": {"github": "OneOrg/site"}}]} if projects else {}
    bot = signs({"github_app": WHO, **project}, line=line)
    for owner, email in (("OneOrg", ours), ("Third", theirs)):
        here = bot.home / owner
        bot.run(f"git init -q {here} && git -C {here} remote add origin git@github.com:{owner}/site.git")
        assert bot.run("git config user.email", cwd=here).stdout.strip() == email
        bot.run(f"git -C {here} remote set-url origin {PORT_443}{owner}/site.git")
        assert bot.run("git config user.email", cwd=here).stdout.strip() == email


# --- how the line is read --------------------------------------------------------


def _line(**more) -> dict:
    return {"connectors": [{"github": more}]}


def test_a_bots_own_line_counts_before_the_teams(tmp_path):
    team = _line(login="app", owners={"OneOrg": MAIN, "Kept": "computer"})
    assert named(_read(tmp_path, {}, team)) == Logins(APP, {"OneOrg": Login("key", "MAIN_KEY"), "Kept": COMPUTER})
    own = named(_read(tmp_path, _line(login=OTHER, owners={"oneorg": "app"}), team))
    assert own == Logins(Login("key", "OTHER_KEY"), {"oneorg": APP, "Kept": COMPUTER})
    # Only what the line says itself is another: a login is never widened by a line that names none.
    assert named(_read(tmp_path, _line(owners={"New": MAIN}), team)).usual == APP
    assert named(_read(tmp_path, {"connectors": ["github"]}, team)).usual == APP
    assert named(_read(tmp_path, _line(owners={"New": MAIN}), {})).usual == COMPUTER


def test_a_line_with_a_login_brings_no_github_server(tmp_path):
    [entry] = _read(tmp_path, _line(login="computer"), {"connectors": ["github"]}).connectors
    assert not entry.server and entry.login == COMPUTER


@pytest.mark.parametrize("line", [
    {"login": "App"}, {"login": None}, {"login": {"key": "not a name"}}, {"login": {"key": "KEY", "more": 1}}, {"login": ["app"]},
    {"login": "app", "server": True}, {"login": "app", "instances": ["work"]}, {"owners": {}}, {"owners": ["OneOrg"]},
    {"owners": {"One/Org": "app"}}, {"owners": {'x"': "app"}}, {"owners": {"-x": "app"}}, {"owners": {3: "app"}},
    {"owners": {"One\n": "app"}}, {"owners": {"OneOrg": "computer", "oneorg": "app"}},
    {"owners": {"OneOrg": {"key": "GH_TOKEN"}}}, {"owners": {"OneOrg": {"key": "GITHUB_TOKEN"}}},
])
def test_a_line_that_cannot_be_meant_so_is_refused(tmp_path, line):
    with pytest.raises(ValueError, match="bot 'writer': entry 1 of `connectors:`"):
        _read(tmp_path, {"connectors": [{"github": line}]})


@pytest.mark.parametrize("token", ["ghp_madeupmadeup0001", "github_pat_madeup0002", "gho_madeup0003"])
@pytest.mark.parametrize("where", ["login", "owner"])
def test_a_token_in_the_line_is_refused_and_not_repeated(tmp_path, token, where):
    line = {"login": {"key": token}} if where == "login" else {"login": "app", "owners": {"OneOrg": {"key": token}}}
    with pytest.raises(ValueError, match="never the key itself") as refused:
        _read(tmp_path, {"connectors": [{"github": line}]})
    assert "madeup" not in str(refused.value)


def test_two_lines_that_name_a_login_are_refused(tmp_path):
    with pytest.raises(ValueError, match="two lines of `connectors:` name a GitHub login"):
        _read(tmp_path, {"connectors": [{"github": {"login": "app"}}, {"github": {"owners": {"OneOrg": "computer"}}}]})


@pytest.mark.parametrize("older, names", [
    ({"git_credentials": {"OneOrg": "MAIN_KEY"}}, "`git_credentials:`"),
    ({"github_app": {**WHO, "orgs": ["OneOrg"]}}, "`orgs:` of `github_app:`"),
    ({"connectors": ["github-app"]}, "the connector `github-app`"),
])
@pytest.mark.parametrize("of", ["bot", "team"])
def test_an_older_setting_beside_the_line_is_refused(tmp_path, older, names, of):
    line = _line(login="app")
    bot, team = ({**older, "connectors": [*older.get("connectors", []), *line["connectors"]]}, {}) if of == "bot" else (line, older)
    with pytest.raises(ValueError, match="bot 'writer': its `github` line names its GitHub login") as refused:
        _read(tmp_path, bot, team)
    assert names in str(refused.value)


def test_a_key_that_the_line_names_is_one_that_the_bot_needs(tmp_path):
    line = _line(login="app", owners={"OneOrg": MAIN, "OtherOrg": "computer"})
    bot = _read(tmp_path, line)
    needs = {need.name: need.origin for need in declared_by_bot("writer", bot, make_paths(tmp_path), projects=())}
    assert needs == {"MAIN_KEY": "github_login/OneOrg", "GITHUB_APP_ID": "mcp/github-app",
                     "GITHUB_APP_INSTALLATION_ID": "mcp/github-app", "GITHUB_APP_PRIVATE_KEY_PATH": "mcp/github-app"}


def test_a_key_that_the_line_names_has_its_place_and_its_service(tmp_path):
    fleet, paths = _fleet(tmp_path, _line(login=OTHER, owners={"OneOrg": MAIN}), {}), make_paths(tmp_path)
    assert {(var.name, var.description, var.default_tier) for var in composer.collect_env_contracts(fleet, paths)} >= {
        ("OTHER_KEY", "GitHub login of the bot", "fleet"), ("MAIN_KEY", "GitHub login of the bot for OneOrg", "fleet")}
    assert title(paths, of_origin(paths, "github_login/OneOrg").name) == "GitHub"
    assert {(one.var, one.kind, one.source) for one in declared_for_fleet(fleet, paths)[0]} >= {
        ("MAIN_KEY", "github_login", "OneOrg"), ("OTHER_KEY", "github_login", "*")}


# --- what the older settings say ---------------------------------------------------


@pytest.mark.parametrize("settings, gh, git", [
    ({}, Logins(COMPUTER), Logins(COMPUTER)),
    ({"github_app": WHO}, Logins(APP), Logins(APP)),
    ({"github_app": {**WHO, "orgs": ["OneOrg"]}}, Logins(APP), Logins(COMPUTER, {"OneOrg": APP})),
    ({"git_credentials": {"OneOrg": "MAIN_KEY"}}, Logins(COMPUTER), Logins(COMPUTER, {"OneOrg": Login("key", "MAIN_KEY")})),
    ({"git_credentials": {"OneOrg": "MAIN_KEY"}, "github_app": {**WHO, "orgs": ["OneOrg", "TwoOrg"]}}, Logins(APP),
     Logins(COMPUTER, {"OneOrg": Login("key", "MAIN_KEY"), "TwoOrg": APP})),
])
def test_what_the_older_settings_say_is_what_the_bot_signs_in_with(signs, settings, gh, git):
    bot = signs(settings)
    assert (of_gh(bot.bot), of_git(bot.bot)) == (gh, git)
    bot.env |= {"GH_TOKEN": "", "GITHUB_TOKEN": ""}  # which come first by these settings
    for its, asked in ((gh, bot.gh), (git, bot.git)):
        for owner, login in {"Any": its.usual, **its.apart}.items():
            assert asked(owner) == (login.key or login.kind)


# --- whose repository a gh call is about ----------------------------------------------

CALLS = {
    "HereOrg": [
        "pr list",
        "co 5",
        "run list",
        "discussion list",
        "pr comment 3 -b https://github.com/OneOrg/x/pull/3",
        "discussion comment -b https://github.com/OneOrg/x/pull/3 3",
        "agent-task create https://github.com/OneOrg/x/issues/3",
        "pr checkout OneOrg/x",
        "variable set URL --body https://github.com/OneOrg/x",
        "repo view",
        "repo deploy-key add keys/id.pub",
        "api repos/{owner}/{repo}/pulls",
        "api repos/:owner/:repo/pulls",
    ],
    "OneOrg": [
        "pr view -R OneOrg/x 3",
        "-R OneOrg/x pr view 3",
        "pr view --repo=https://github.com/OneOrg/x 3",
        "pr view https://github.com/OneOrg/x/pull/3",
        "issue comment https://github.com/OneOrg/x/issues/3 -b hi",
        "discussion comment https://github.com/OneOrg/x/discussions/3",
        "repo view OneOrg/x",
        "repo view -b a/b OneOrg/x",
        "repo view -t a/b OneOrg/x",
        "pr view -R ssh://git@github.com:22/OneOrg/x 3",
        "pr view -R git@my-github:OneOrg/x.git 3",
        "pr view -R github.com/OneOrg/x 3",
        "repo clone ssh://user@ssh.github.com:443/OneOrg/x.git",
        "repo clone https://github.com:443/OneOrg/x/",
        "repo clone https://github.com/OneOrg/x/blob/main/README.md",
        "repo clone OneOrg/x a/b -- --depth 1",
        "repo clone https://github.com/OneOrg/x.git",
        "repo clone git@github.com:OneOrg/x.git",
        "repo create OneOrg/new --private",
        "repo fork Two/x --org OneOrg",
        "repo fork --remote-name a/b OneOrg/x",
        "repo sync --source Two/x OneOrg/x",
        "repo sync -s Two/x -b a/b OneOrg/x",
        "repo list OneOrg",
        "repo list -L 5 OneOrg",
        "repo list --topic a/b --source OneOrg",
        "repo clone -u a/b OneOrg/x",
        "secret set KEY --org OneOrg --body x",
        "secret set KEY -oOneOrg",
        "variable list -o OneOrg",
        "search prs --owner OneOrg fix",
        "search prs --owner OneOrg --owner OneOrg fix",
        "search prs -R OneOrg/x fix",
        "project item-list 1 --owner OneOrg",
        "status --org OneOrg",
        "attestation verify f -o OneOrg",
        "skill install OneOrg/x name",
        "skill install --dir a/b OneOrg/x name",
        "extension install OneOrg/gh-x",
        "extension install --pin a/b OneOrg/gh-x",
        "release download v1 -R OneOrg/x -O a/b",
        "api repos/OneOrg/x/pulls",
        "api /orgs/OneOrg/repos?per_page=9",
        "api users/OneOrg",
        "api https://api.github.com/repos/OneOrg/x",
        "api -X POST repos/OneOrg/x/issues -f owner=Two",
    ],
    "": [
        "repo view mine",
        "repo create new",
        "repo list",
        "repo clone mine OneOrg/x",
        "search prs --owner OneOrg,Two fix",
        "search prs --owner OneOrg --owner Two fix",
        "search prs fix",
        "project item-list 1 --owner @me",
        "",
        "--version",
        "version",
        "help pr",
        "pr list --help",
        "run list -h",
        "auth status",
        "auth git-credential get",
        "gist create f",
        "api user",
        "api notifications",
        "api",
    ],
}


@pytest.mark.parametrize("args, whose", [(args, whose) for whose, calls in CALLS.items() for args in calls])
def test_the_owner_of_a_call_is_the_one_it_is_about(monkeypatch, args, whose):
    reader = load_lib_module("gh-command")
    monkeypatch.setattr(reader, "_owner_here", lambda here, env_repo: "HereOrg")
    assert reader.owner(reader.read(args.split()), "/any", None) == whose


@pytest.mark.parametrize("fields, whose", [
    (['query={repository(owner:"OneOrg",name:"x"){id}}'], "OneOrg"),
    (["query=query($o:String!,$n:String!){repository(owner: $o, name: $n){id}}", "o=OneOrg", "n=x"], "OneOrg"),
    (['query={user(login:"someone"){id} repository(owner:"OneOrg",name:"x"){id}}'], "OneOrg"),
    (['query={organization(login:"OneOrg"){id}}'], "OneOrg"),
    (["query=@q.graphql", "owner=OneOrg"], "OneOrg"),
    (["query=query($owner:String!){repository(owner:$owner,name:$name){id}}", "owner={owner}"], "HereOrg"),
    (["query=mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{id}}}", "id=PRRT_x"], "HereOrg"),
])
def test_a_graphql_call_is_about_the_owner_it_names_or_the_repository_here(monkeypatch, fields, whose):
    reader = load_lib_module("gh-command")
    monkeypatch.setattr(reader, "_owner_here", lambda here, env_repo: "HereOrg")
    args = ["api", "graphql", *(word for field in fields for word in ("-f", field))]
    assert reader.owner(reader.read(args), "/any", None) == whose


def test_outside_a_checkout_a_call_is_about_no_owner(tmp_path):
    reader = load_lib_module("gh-command")
    assert reader.owner(reader.read(["pr", "list"]), str(tmp_path), None) == ""
    assert reader.owner(reader.read(["pr", "list"]), str(tmp_path), "OneOrg/x") == "OneOrg"


@pytest.mark.parametrize("remotes, whose", [
    ({"origin": "https://github.com/OneOrg/x.git"}, "OneOrg"),
    ({"origin": "https://user@github.com:443/OneOrg/x"}, "OneOrg"),
    ({"origin": "git@github.com:OneOrg/x.git"}, "OneOrg"),
    ({"origin": "GIT@GITHUB.COM:OneOrg/x"}, "OneOrg"),
    ({"origin": "git@github.com:/OneOrg/x"}, "OneOrg"),
    ({"origin": "ssh://git@github.com:22/OneOrg/x"}, "OneOrg"),
    ({"origin": "ssh://user@ssh.github.com:443/OneOrg/x.git/"}, "OneOrg"),
    ({"origin": "github.com-work:OneOrg/x.git"}, "OneOrg"),
    ({"origin": "work:OneOrg/x.git"}, "OneOrg"),
    ({"aaa": "git@github.com:Another/x", "origin": "git@github.com:OneOrg/x"}, "OneOrg"),
    ({"bbb": "git@github.com:Another/x", "aaa": "git@github.com:OneOrg/x"}, "OneOrg"),
    ({"origin": "git@github.com:Another/x", "github": "git@github.com:OneOrg/x"}, "OneOrg"),
    ({"github": "git@github.com:Another/x", "upstream": "git@github.com:OneOrg/x"}, "OneOrg"),
    ({"upstream": "https://git.example/Another/x", "origin": "git@github.com:OneOrg/x"}, "OneOrg"),
    ({"upstream": "git@github.com:Another/x", "origin": "git@github.com:OneOrg/x", "mark origin": "base"}, "OneOrg"),
    ({"upstream": "git@github.com:Another/x", "mark upstream": "OneOrg/x"}, "OneOrg"),
    ({"origin": "/srv/OneOrg/x.git"}, ""),
    ({"origin": "../OneOrg/x"}, ""),
    ({"origin": "file:///OneOrg/x.git"}, ""),
    ({}, ""),
])
def test_a_checkout_is_the_owners_whose_repository_gh_takes_there(tmp_path, remotes, whose):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    for name, value in remotes.items():
        key = f"remote.{name.removeprefix('mark ')}.gh-resolved" if name.startswith("mark ") else f"remote.{name}.url"
        subprocess.run(["git", "-C", tmp_path, "config", key, value], check=True)
    assert load_lib_module("gh-command")._owner_here(str(tmp_path), None) == whose
