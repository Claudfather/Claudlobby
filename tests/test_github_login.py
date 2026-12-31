"""The login that a bot's ``github`` line names (#3402): how the line is read, and that ``gh`` and ``git`` both sign in
with it and with nothing else, but for a token that one call brings itself.

What counts is run for real: the bot's composed settings are sourced as at a start, and then real git and the composed
``gh`` wrapper are asked for each owner. Every other login lies ready beside the right one, so that any use of it shows:
a computer that is signed in, both of gh's variables, the App and two keys. Each value says whose it is. The gh program
and what mints for the App are stand-ins. Nothing reaches GitHub.

Every push of anybody runs this file. So a bot is composed once and asked for everything in one go, and a table is one test
that names the rows it finds wrong.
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
from claudlobby.github_login import APP, COMPUTER, Login, Logins, git_part, named, of_gh, of_git
from tests.conftest import _write_exec, git_isolation_env, load_lib_module, make_paths

NATIVE = Path(__file__).parents[1] / "claudlobby" / "_runtime_scripts"
MAIN, OTHER = {"key": "MAIN_KEY"}, {"key": "OTHER_KEY"}
PORT_443, GIST = "ssh://git@" + "ssh.github.com:443/", "git@" + "gist.github.com:"
HTTPS, *SSH = WAYS = ("https://github.com/", "git@github.com:", "ssh://git@github.com/", "ssh://git@github.com:22/",
                      "ssh://github.com/", "github.com:", PORT_443, PORT_443.replace(":443", ""))
KEYS = ("MAIN_KEY", "OTHER_KEY", "GH_TOKEN", "GITHUB_TOKEN")
WHO, APPS = {"slug": "my-app", "bot_user_id": 123}, "123+my-app[bot]@users.noreply.github.com"

SSH_FOR_HTTPS = """
[url "git@github.com:"]
	insteadOf = https://github.com/
	pushInsteadOf = https://github.com/
"""
_GH = """#!/bin/bash
has="${GH_TOKEN:-${GITHUB_TOKEN:-computer}}"
case "$1 $2" in
"auth git-credential") [ "$3" = get ] && printf 'username=person\\npassword=%s\\n' "$has" ;;
*)
    echo "$has"
    [ "$has" != refused ] || exit 1
    # An extension of gh, which itself runs gh, and git, for a repository of another owner. It can bring a token there.
    if [ -n "${THEN:-}" ]; then
        read -r next then <<< "$THEN"
        env THEN="$then" ${WITH:-} "$BOT_DIR/tools/gh" pr list -R "$next/site"
    elif [ -n "${PUSH:-}" ]; then
        printf 'url=https://github.com/%s/site\\n\\n' "$PUSH" | env ${WITH:-} git credential fill | sed -n 's/^password=//p'
    fi ;;
esac
"""


def _fleet(root: Path, bot: dict, defaults: dict, team: str = "crew"):
    file = root / "fleet.yaml"
    file.write_text(yaml.safe_dump({"fleet": {
        "name": team, "manager": "writer", "service_prefix": "com.example.crew", "defaults": defaults,
        "bots": {"writer": {"expertise": ["x"], **bot}}}}))
    return load_fleet(file)[0]


#: What both App stand-ins say: a bot whose line names the App gets no value of another App on this computer.
_WHICH_APP = '"$([ "$CLAUDLOBBY_GITHUB_APP_CONF" = /dev/null ] && echo app || echo any-app-on-this-computer)"'


@pytest.fixture(scope="module")
def programs(tmp_path_factory) -> Path:
    """The stand-ins. They are written once, because a Mac looks at every new program before its first start."""
    root = tmp_path_factory.mktemp("programs")
    native, real = root / "native", root / "real"
    native.mkdir()
    real.mkdir()
    _write_exec(real / "gh", _GH)
    _write_exec(real / "ask", "#!/bin/bash\necho asked\n")
    _write_exec(native / "mint-github-token.sh", f"#!/bin/bash\n[ -z \"$NO_TOKEN\" ] && echo {_WHICH_APP}\n")
    _write_exec(native / "git-credential-github-app", f"""#!/bin/bash
[ -z "$NO_TOKEN" ] || {{ echo quit=1; exit; }}
grep -qx host=github.com && printf 'username=x\\npassword=%s\\n' {_WHICH_APP}
""")
    (native / "gh-command.py").symlink_to(NATIVE / "gh-command.py")
    return root


class Signs:
    """A bot whose files are composed from ``bot`` and ``defaults``, and what its ``gh`` and ``git`` sign in with."""

    def __init__(self, root: Path, programs: Path, monkeypatch, bot: dict, defaults: dict, team: str, persons: str | None):
        root.mkdir()
        fleet, paths = _fleet(root, bot, defaults, team), make_paths(root)
        native, real = programs / "native", programs / "real"
        self.home, self.bot_dir = root / "home", paths.bot_runtime("writer")
        self.home.mkdir()
        (self.bot_dir / "tools").mkdir(parents=True)
        self.person = self.home / "person.gitconfig"
        self.person.write_text("[user]\n\tname = Person\n\temail = person@example.com\n"
                               + (f"[credential]\n\thelper = !{real}/gh auth git-credential\n" if persons is None else persons))
        monkeypatch.setattr(composer, "_resolve_gh_executable", lambda: str(real / "gh"))
        monkeypatch.setattr(composer, "_operator_gitconfig", lambda: self.person)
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
        self.env = git_isolation_env(self.person, {
            **{name: name for name in KEYS}, "HOME": str(self.home), "BOT_DIR": str(self.bot_dir),
            "CLAUDLOBBY_NATIVE_DIR": str(native), "PATH": f"{real}:/usr/bin:/bin:/usr/sbin:/sbin",
            "GIT_ASKPASS": str(real / "ask")})

    def run(self, command: str, stdin: str = "", cwd: Path | None = None) -> subprocess.CompletedProcess:
        """``command`` in the bot's shell, as it is after a start: the keys' files first, then ``bot.conf``."""
        return subprocess.run(
            ["/bin/bash", "-c", f'. "$BOT_DIR/bot.conf"; export CLAUDLOBBY_NATIVE_DIR="{self.env["CLAUDLOBBY_NATIVE_DIR"]}"\n'
             + command], input=stdin, env=self.env, cwd=cwd or self.home, capture_output=True, text=True)

    def gh(self, *owners: str) -> dict[str, str]:
        """The login of a ``gh`` call about a repository of each owner."""
        said = self.run("".join(f'echo "$(gh pr list -R {owner}/site)"\n' for owner in owners)).stdout
        return dict(zip(owners, said.splitlines(), strict=True))

    def git(self, *owners: str, host: str = "github.com") -> dict[str, str]:
        """The password that git has for a repository of each owner, as for a push. Without one it asks."""
        said = self.run("".join(
            f"printf 'protocol=https\\nhost={host}\\npath={owner}/site.git\\n\\n' | git credential fill"
            f" | sed -n 's/^password=/{owner} /p'\n" for owner in owners)).stdout
        return dict.fromkeys(owners, "") | dict(line.split() for line in said.splitlines())

    def goes(self, *addresses: str) -> dict[str, str]:
        """Where git goes for a remote with each address: to fetch and to push, and it has to be one place."""
        remotes = "".join(f'[remote "{n}"]\n\turl = {address}\n' for n, address in enumerate(addresses))
        said = self.run("rm -rf at && git init -q at && cat >> at/.git/config && git -C at remote -v", remotes).stdout
        places: dict[str, set[str]] = {address: set() for address in addresses}
        for line in said.splitlines():
            n, place, _way = line.split()
            places[addresses[int(n)]].add(place)
        return {address: " or ".join(sorted(its)) for address, its in places.items()}


@pytest.fixture
def signs(tmp_path, programs, monkeypatch):
    def compose(bot: dict | None = None, *, defaults: dict | None = None, line=None, team: str = "crew",
                persons: str | None = None) -> Signs:
        given = {**(bot or {}), **({"connectors": [{"github": line}]} if line is not None else {})}
        return Signs(tmp_path / f"at-{len(list(tmp_path.iterdir()))}", programs, monkeypatch, given, defaults or {}, team, persons)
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
    wants = wants | {spelt: wants[owner] for owner in line.get("owners", {})  # GitHub takes all of these for one owner
                     for spelt in (owner.lower(), owner.upper(), owner.swapcase())}
    assert (bot.gh(*wants), bot.git(*wants)) == (wants, wants)
    alone, wrapper = set(wants.values()) == {"computer"}, (bot.bot_dir / "tools" / "gh").read_text()
    assert ("# call has the login that the bot's settings name, or a token that it brings itself." in wrapper) != alone
    # A gist has the usual login, or none: an App has no gists.
    usual = wants["Any"]
    assert bot.git("someone", host="gist.github.com") == {"someone": "asked" if usual == "app" else usual}

    # A token that one gh call brings itself counts for that call, whoever the owner is, and when GitHub refuses it the call
    # ends there. One that has the name of the bot's own key can't be told from it.
    own = line["login"] == {"key": "GH_TOKEN"}
    said = bot.run("".join(f'echo "$(GH_TOKEN=brought gh pr list -R {owner}/site)"\n' for owner in wants)).stdout.split()
    assert said == [login if own and login != "GH_TOKEN" else "brought" for login in wants.values()]
    ran = bot.run("GH_TOKEN=refused gh pr list -R Any/site")
    assert (ran.returncode, ran.stdout) == (1, "refused\n")  # gh ran once, and with no other login after it
    # For git a token counts that stands in the address. It has no variable of its own, and sees gh's only where gh signs it in.
    asked = "printf 'url=https://%sgithub.com/Any/site\\n\\n' {} | {} git credential fill | sed -n 's/^password=//p'"
    assert bot.run(asked.format("x:brought@", "")).stdout.split() == ["brought"]
    assert bot.run(asked.format("''", "GH_TOKEN=brought")).stdout.split() == ["brought" if alone or own else usual]

    # A token signs in over HTTPS alone, also beside a person who takes SSH for HTTPS. A bot that has this computer's sign-in
    # and no other keeps its addresses as they are written.
    goes = {f"{way}{owner}/x": f"{way if alone else HTTPS}{owner}/x" for owner in wants for way in WAYS}
    goes[f"{GIST}abc.git"] = f"{GIST if alone else 'https://gist.github.com/'}abc.git"
    goes["git@github-work:OneOrg/x"] = "git@github-work:OneOrg/x"  # a host name from the person's SSH settings
    assert bot.goes(*goes) == goes
    bot.person.write_text(SSH_FOR_HTTPS)
    assert alone or bot.goes(*goes) == goes


def test_a_line_with_this_computers_login_leaves_the_persons_git_as_it_is(signs):
    for line in {"login": "computer"}, {"login": "computer", "owners": {"OneOrg": "computer"}}:
        bot = signs(line=line)
        assert (bot.gitconfig, "GIT_CONFIG_GLOBAL" in bot.conf) == (None, False), line


# --- a token that one call brings itself -----------------------------------------


def test_a_script_that_brings_its_own_token_signs_in_with_that_one_before_and_after_the_line(signs):
    """So an update that writes the line changes nothing for what a team runs."""
    for settings, line in ({}, {"login": "computer"}), ({"github_app": WHO}, {"login": "app"}):
        said = []
        for bot in signs(settings), signs(settings, line=line):
            bot.env |= {"GH_TOKEN": "", "GITHUB_TOKEN": ""}
            (bot.home / "release.sh").write_text("GH_TOKEN=$OTHER_KEY gh pr list -R OneOrg/site\ngh pr list -R OneOrg/site\n"
                                                 "GITHUB_TOKEN=$OTHER_KEY gh pr list -R OneOrg/site\n")
            said.append(bot.run("bash release.sh").stdout.split())
        before, after = said
        assert before[::2] == after[::2] == ["OTHER_KEY", "OTHER_KEY"] and after[1] == line["login"]


def test_what_the_file_gave_one_call_is_not_brought_to_a_call_inside_it(signs):
    """Whatever variable ``gh`` takes the usual login from. One that is ``GH_TOKEN`` itself can't be told from a brought one.
    A call inside another can bring a token too, and where the usual login has no value the other's doesn't stand in for it."""
    for login, usual in ("computer", "computer"), ({"key": "GITHUB_TOKEN"}, "GITHUB_TOKEN"), ({"key": "GH_TOKEN"}, "GH_TOKEN"):
        bot = signs(line={"login": login, "owners": {"OneOrg": "app", "OtherOrg": OTHER, "Own": "computer"}})
        for call, said in (("THEN=OtherOrg gh pr list -R OneOrg/site", "app OTHER_KEY"),
                           ("THEN=Any PUSH=Any gh pr list -R OtherOrg/site", f"OTHER_KEY {usual} {usual}"),
                           ("THEN='OneOrg Any' PUSH=OneOrg gh pr list -R Own/site", f"computer app {usual} app"),
                           ("THEN=OneOrg PUSH=Any gh pr list -R Own/site", f"computer app {usual}"),
                           ("GH_TOKEN=brought THEN=OneOrg gh pr list -R Any/site",
                            "brought " + ("app" if usual == "GH_TOKEN" else "brought")),
                           ("WITH=GH_TOKEN=inner THEN=Any gh pr list -R OneOrg/site", "app inner"),
                           ("WITH=GITHUB_TOKEN=inner THEN=Any gh pr list -R OneOrg/site",
                            "app " + ("GH_TOKEN" if usual == "GH_TOKEN" else "inner")),
                           (f"WITH={usual}=inner PUSH=Any gh pr list -R OneOrg/site",
                            "app " + ("computer" if usual == "computer" else "inner"))):
            assert bot.run(call).stdout.split() == said.split(), (login, call)
        if usual != "computer":
            bot.env[usual] = ""
            for then in "THEN", "PUSH":
                ran = bot.run(f"{then}=Any gh pr list -R OneOrg/site")
                assert ran.stdout == "app\n" and f"{usual} has no value" in ran.stderr, (login, then, ran.stderr)


@pytest.mark.parametrize("persons", ["", '[credential]\n\thelper = "!f() { echo username=x; echo password=another; }; f"\n'])
def test_beside_another_login_this_computers_sign_in_is_that_of_its_gh(signs, persons):
    bot = signs(line={"login": "computer", "owners": {"OneOrg": "app"}}, persons=persons)
    assert bot.git("Any", "OneOrg") == {"Any": "computer", "OneOrg": "app"}


def test_git_tells_whose_repository_an_address_is_about_or_stops(signs):
    """Git asks for x/../OneOrg/site and GitHub gets a call about OneOrg/site."""
    bot = signs(line={"login": "computer", "owners": {"OneOrg": "app"}})
    clear = {"OneOrg": "app", "%4FneOrg/site": "app", "/OneOrg/site": "app", "OneOrg/.github": "app", "Any/OneOrg": "computer"}
    asked = "printf 'url=https://github.com/%s\\n\\n' '{}' | git credential fill"
    assert {path: bot.run(asked.format(path)).stdout.partition("password=")[2].strip() for path in clear} == clear
    bot.env["path"] = "OneOrg/site"  # a variable that happens to have the helper's name for it
    assert "password=computer" in bot.run("printf 'protocol=https\\nhost=github.com\\n\\n' | git credential fill").stdout
    for path in "./OneOrg/site", "Any/../OneOrg/site", "Any/./x", "Any/%2e%2e/OneOrg/site":
        ran = bot.run(asked.format(path))
        assert ran.returncode and not ran.stdout and "It is not clear whose repository an address with" in ran.stderr, path


def test_a_line_without_a_login_changes_nothing(signs):
    plain, none = signs({"connectors": ["github"]}), signs({})
    assert named(plain.bot) is None and plain.gitconfig is None
    assert plain.gh("Any") == none.gh("Any") == {"Any": "GH_TOKEN"} and "unset GH_TOKEN" not in plain.conf


def test_gh_takes_the_owner_of_the_checkout_that_it_runs_in(signs):
    bot = signs(line={"login": "computer", "owners": {"OneOrg": "app"}})
    here = bot.home / "site"
    said = bot.run(f"git init -q {here} && git -C {here} remote add origin git@github.com:oneorg/site.git\n"
                   f"(cd {here} && gh pr list; gh pr list -R Third/site); GH_REPO=OneOrg/site gh run list").stdout
    assert said.split() == ["app", "computer", "app"]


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
def test_a_key_without_a_value_stops_both_and_says_how_to_set_it(signs, team, said):
    bot = signs(line={"login": MAIN, "owners": {"OneOrg": OTHER}}, team=team)
    bot.env |= {"MAIN_KEY": "", "OTHER_KEY": ""}
    for owner, key, whose in ("Any", "MAIN_KEY", "this bot"), ("OneOrg", "OTHER_KEY", "this bot for OneOrg"):
        gh = bot.run(f"gh pr list -R {owner}/site")
        git = bot.run("git credential fill", f"protocol=https\nhost=github.com\npath={owner}/site.git\n\n")
        for ran in (gh, git):
            assert ran.returncode and not ran.stdout, ran.args
            assert (f"{key} has no value here, and it is the GitHub login of {whose}. "
                    f"A person sets it with: claudlobby --fleet {said} connector keys set {key}\n") in ran.stderr
            # Git repeats its helper's text after that, and a reader may not find another key in it as one that is missing.
            assert ran.stderr.count("KEY has no value") == 1


def test_an_app_that_gives_no_token_stops_both_and_so_does_a_call_whose_owner_cannot_be_told(signs):
    bot = signs(line={"login": "computer", "owners": {"OneOrg": "app"}})
    bot.env["NO_TOKEN"] = "1"
    assert bot.run("gh pr list -R OneOrg/site").returncode == 1
    assert (bot.gh("OneOrg", "Any"), bot.git("OneOrg", "Any")) == ({"OneOrg": "", "Any": "computer"},) * 2
    bot.env = {**bot.env, "NO_TOKEN": "", "CLAUDLOBBY_NATIVE_DIR": str(bot.home)}  # where no gh-command.py is
    ran = bot.run("gh pr list -R OneOrg/site")
    assert ran.returncode == 1 and not ran.stdout and "it could not be told whose repository this is about" in ran.stderr


@pytest.mark.parametrize("logins, whose", [(Logins(APP, {"OneOrg": COMPUTER}), "this bot for OneOrg"),
                                           (Logins(COMPUTER, {"Another": APP}), "this bot")])
def test_an_owner_with_this_computers_login_where_no_gh_is_says_so(tmp_path, logins, whose):
    (tmp_path / "config").write_text(git_part(logins, "crew", app_helper="", gh=None))
    ran = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\npath=OneOrg/site.git\n\n",
                         env=git_isolation_env(tmp_path / "config", GIT_ASKPASS="/bin/echo"), capture_output=True, text=True)
    assert ran.returncode and not ran.stdout  # and nobody is asked for a password instead
    assert (f"This computer had no gh when this bot was set up, and its sign-in is the GitHub login of {whose}. "
            "A person installs gh, then updates the team\n") in ran.stderr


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
    wants = {f"{way}{owner}/site.git": email for owner, email in (("OneOrg", ours), ("oNEoRG", ours), ("Third", theirs))
             for way in SSH[::2]}
    said = bot.run("git init -q at && cd at && cp .git/config ../plain\n" + "".join(
        f"cp ../plain .git/config && printf '[remote \"origin\"]\\n\\turl = {address}\\n' >> .git/config && git config user.email\n"
        for address in wants)).stdout
    assert dict(zip(wants, said.splitlines(), strict=True)) == wants


# --- how the line is read --------------------------------------------------------


def _line(**more) -> dict:
    return {"connectors": [{"github": more}]}


def test_a_bots_own_line_takes_the_place_of_the_teams(tmp_path):
    team = _line(login="app", owners={"OneOrg": MAIN, "TwoOrg": "computer"})
    teams = Logins(APP, {"OneOrg": Login("key", "MAIN_KEY"), "TwoOrg": COMPUTER})
    assert named(_read(tmp_path, {}, team)) == named(_read(tmp_path, {"connectors": ["github"]}, team)) == teams
    own = named(_read(tmp_path, _line(login=OTHER, owners={"oneorg": "app"}), team))
    assert own == Logins(Login("key", "OTHER_KEY"), {"oneorg": APP})


def test_a_login_for_some_owners_alone_is_refused(tmp_path):
    """A team whose GitHub App was the login for everything would have this computer's sign-in, and nobody told."""
    some = _line(owners={"New": "computer"})
    for bot, team in (some, {}), (some, {"github_app": WHO}), (some, _line(login="app")), ({}, some), ({"github_app": WHO}, some):
        assert "`login:` always stands there" in _refusal(tmp_path, bot, team)


def test_a_line_with_a_login_brings_no_github_server(tmp_path):
    [entry] = _read(tmp_path, _line(login="computer"), {"connectors": ["github"]}).connectors
    assert not entry.server and entry.login == COMPUTER


def test_a_line_can_say_that_the_bot_has_no_guide(tmp_path):
    """An update writes that for a bot that had none, so the line changes nothing for it."""
    paths, has = make_paths(tmp_path), {}
    for guide in ({}, {"guide": True}, {"guide": False}):
        fleet = _fleet(tmp_path, _line(login="computer", **guide), {})
        bot = fleet.bots["writer"]
        assert named(bot) == Logins(COMPUTER)
        has[str(guide)] = composer.resolve_effective_integrations(bot, paths), declared_for_fleet(fleet, paths)[1]
    assert has == {"{}": (["github"], {"github"}), "{'guide': True}": (["github"], {"github"}), "{'guide': False}": ([], set())}


def _refusal(tmp_path, bot: dict, defaults: dict | None = None) -> str:
    """What a settings file with these lines is refused with, or that it isn't."""
    try:
        return f"not refused: {_read(tmp_path, bot, defaults).connectors}"
    except ValueError as refused:
        return str(refused)


def test_a_line_that_cannot_be_meant_so_is_refused(tmp_path):
    lines = (
        {"login": "App"}, {"login": None}, {"login": {"key": "not a name"}}, {"login": {"key": "KEY", "more": 1}},
        {"login": ["app"]}, {"guide": False}, {"login": "app", "guide": "no"}, {"login": "app", "server": True},
        {"login": "app", "instances": ["work"]}, {"owners": {}},
        {"owners": ["OneOrg"]}, {"owners": {"One/Org": "app"}}, {"owners": {'x"': "app"}}, {"owners": {"-x": "app"}},
        {"owners": {3: "app"}}, {"owners": {"One\n": "app"}}, {"owners": {"OneOrg": "computer", "oneorg": "app"}},
        {"owners": {"OneOrg": {"key": "GH_TOKEN"}}}, {"owners": {"OneOrg": {"key": "GITHUB_TOKEN"}}})
    said = [(line, _refusal(tmp_path, _line(**line))) for line in lines]
    assert [(line, its) for line, its in said if "bot 'writer': entry 1 of `connectors:`" not in its] == []


def test_a_mistyped_key_is_refused_with_how_the_line_is_written(tmp_path):
    said = [(line, _refusal(tmp_path, _line(**line)), right) for line, right in (
        ({"logn": "app"}, "Write `github: {login: app}`"), ({"owner": {"OneOrg": "app"}}, "Write `github: {login: app}`"),
        ({"login": "app", "owner": {"OneOrg": "app"}}, "Write `github: {login: app}`"),
        ({"login": {"ky": "MAIN_KEY"}}, "`{key: NAME}`"),
        ({"login": "app", "owners": {"OneOrg": {"ky": "MAIN_KEY"}}}, "`{key: NAME}`"))]
    assert [(line, its) for line, its, right in said if right not in its] == []


def test_a_token_in_the_line_is_refused_and_not_repeated(tmp_path):
    said = [(token, _refusal(tmp_path, _line(**line)))
            for token in ("ghp_madeupmadeup0001", "github_pat_madeup0002", "gho_madeup0003", "bad0" * 10)
            for line in ({"login": {"key": token}}, {"login": "app", "owners": {"OneOrg": {"key": token}}})]
    assert [(token, its) for token, its in said if "never the key itself" not in its or token in its] == []


def test_two_lines_that_name_a_login_are_refused(tmp_path):
    with pytest.raises(ValueError, match="two lines of `connectors:` name a GitHub login"):
        _read(tmp_path, {"connectors": [{"github": {"login": "app"}}, {"github": {"login": "computer"}}]})


def test_an_older_setting_beside_the_line_is_refused(tmp_path):
    line = _line(login="app")
    for older, names in (({"git_credentials": {"OneOrg": "MAIN_KEY"}}, "`git_credentials:`"),
                         ({"github_app": {**WHO, "orgs": ["OneOrg"]}}, "`orgs:` of `github_app:`"),
                         ({"connectors": ["github-app"]}, "the connector `github-app`")):
        both = {**older, "connectors": [*older.get("connectors", []), *line["connectors"]]}
        for its in _refusal(tmp_path, both), _refusal(tmp_path, line, older):
            assert "bot 'writer': its `github` line names its GitHub login" in its and names in its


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


def _all(usual: str, **owners: str) -> dict[str, str]:
    return {"Any": usual, "OneOrg": usual, "TwoOrg": usual, **owners}


# Each older setting, what gh and git sign in with by it, the line in its place (#3402, step 24), and what both sign in with by
# that. The bot has repositories of OneOrg and TwoOrg. "asked" says that something is another one afterwards: a login, or a
# GitHub server that posted with its own.
OLDER = {
    "nothing": ({}, _all("computer"), _all("computer"), {"login": "computer"}, _all("computer"), ""),
    "the guide alone": ({"integrations": ["github"]}, _all("computer"), _all("computer"), {"login": "computer"},
                        _all("computer"), ""),
    "the server": ({"mcp": ["github"]}, _all("computer"), _all("computer"), {"login": "computer"}, _all("computer"), "asked"),
    "the server, on the one list": ({"connectors": ["github"]}, _all("computer"), _all("computer"), {"login": "computer"},
                                    _all("computer"), "asked"),
    "gh's own variable": ({"env": {"GH_TOKEN": "GH_TOKEN"}}, _all("GH_TOKEN"), _all("GH_TOKEN"), {"login": {"key": "GH_TOKEN"}},
                          _all("GH_TOKEN"), ""),
    "the app": ({"github_app": WHO}, _all("app"), _all("app"), {"login": "app"}, _all("app"), ""),
    "the app beside gh's own variable": ({"github_app": WHO, "env": {"GH_TOKEN": "GH_TOKEN"}}, _all("GH_TOKEN"), _all("app"),
                                         {"login": "app"}, _all("app"), "asked"),
    "the app, switched off": ({"github_app": {**WHO, "enabled": False}}, _all("computer"), _all("computer"),
                              {"login": "computer"}, _all("computer"), ""),
    "the app and the server": ({"github_app": WHO, "mcp": ["github"]}, _all("app"), _all("app"), {"login": "app"}, _all("app"),
                               "asked"),
    "the app's server alone": ({"mcp": ["github-app"]}, _all("computer"), _all("computer"), {"login": "app"}, _all("app"),
                               "asked"),
    "the app for some": ({"github_app": {**WHO, "orgs": ["OneOrg"]}}, _all("app"), _all("computer", OneOrg="app"),
                         {"login": "app", "owners": {"TwoOrg": "computer"}}, _all("app", TwoOrg="computer"), "asked"),
    "a key for some": ({"git_credentials": {"OneOrg": "MAIN_KEY"}}, _all("computer"), _all("computer", OneOrg="MAIN_KEY"),
                       {"login": "computer", "owners": {"OneOrg": MAIN}}, _all("computer", OneOrg="MAIN_KEY"), "asked"),
    "the app, and a key for some": (
        {"github_app": WHO, "git_credentials": {"OneOrg": "MAIN_KEY"}}, _all("app"), _all("app", OneOrg="MAIN_KEY"),
        {"login": "app", "owners": {"OneOrg": MAIN}}, _all("app", OneOrg="MAIN_KEY"), "asked"),
    "the app and a key, each for some": (
        {"github_app": {**WHO, "orgs": ["OneOrg", "TwoOrg"]}, "git_credentials": {"OneOrg": "MAIN_KEY"}}, _all("app"),
        _all("computer", OneOrg="MAIN_KEY", TwoOrg="app"), {"login": "app", "owners": {"OneOrg": MAIN}},
        _all("app", OneOrg="MAIN_KEY"), "asked"),
}


@pytest.mark.parametrize("settings, gh, git, line, wants, asked", OLDER.values(), ids=OLDER)
def test_what_an_older_setting_signs_in_with_and_what_the_line_in_its_place_does(
        signs, tmp_path, settings, gh, git, line, wants, asked):
    def told(logins: Logins) -> dict[str, str]:
        return {owner: login.key or login.kind for owner in gh for login in (logins.apart.get(owner, logins.usual),)}

    bot = signs(settings)
    bot.env |= {"GH_TOKEN": "", "GITHUB_TOKEN": ""}  # so that only the settings give one
    # By an older setting the App is the bot's, or the one that was set up last on this computer where the bot lacks a value.
    def any_app(logins: dict[str, str]) -> dict[str, str]:
        return {owner: "any-app-on-this-computer" if login == "app" else login for owner, login in logins.items()}

    assert (bot.gh(*gh), bot.git(*git)) == (any_app(gh), any_app(git))
    # In other letters OneOrg is somebody else there, for git alone. By the line it is OneOrg: see the test of the line itself.
    assert (bot.gh("oneORG"), bot.git("oneORG")) == (any_app({"oneORG": gh["OneOrg"]}), any_app({"oneORG": git["Any"]}))
    if "env" not in settings:  # whose value can come from a file, which the rule doesn't read
        assert (told(of_gh(bot.bot)), told(of_git(bot.bot))) == (gh, git)
    # What the line gives is what gh and git do: see the test of the line itself.
    after = _read(tmp_path, _line(**line))
    assert told(named(after)) == wants and not any(entry.server for entry in after.connectors)
    assert ((gh, git) != (wants, wants) or any(entry.server for entry in bot.bot.connectors)) == (asked == "asked")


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
        "repo read-file README.md -o OneOrg",
        "not-known-yet list",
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
        "search prs --owner OneOrg,oneorg fix",
        "search prs -R OneOrg/x fix",
        "search prs --owner OneOrg --repo oneorg/x,OneOrg/y fix",
        "pr list -R Two/x -R OneOrg/x",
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
        "not-known-yet list --org OneOrg",
        "not-known-yet new --owner=OneOrg x",
        "not-known-yet view -R OneOrg/x 3",
    ],
    "": [
        "repo view mine",
        "repo create new",
        "repo list",
        "repo clone mine OneOrg/x",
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


GRAPHQL = {
    "OneOrg": [
        ['query={repository(owner:"OneOrg",name:"x"){id}}'],
        ["query=query($o:String!,$n:String!){repository(owner: $o, name: $n){id}}", "o=OneOrg", "n=x"],
        ['query={user(login:"someone"){id} repository(owner:"OneOrg",name:"x"){id}}'],
        ['query={organization(login:"OneOrg"){id}}'],
        ['query={a:repository(owner:"OneOrg",name:"x"){id} b:repository(owner:"oneorg",name:"y"){id}}'],
        ["query=@q.graphql", "owner=OneOrg"],
    ],
    "HereOrg": [
        ["query=query($owner:String!){repository(owner:$owner,name:$name){id}}", "owner={owner}"],
        ["query=mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{id}}}", "id=PRRT_x"],
    ],
}


def _wrong(monkeypatch, calls: dict[str, list]) -> list[tuple]:
    """The calls that are taken for another's than they are: each with the owner that it is about and the one that was said."""
    reader = load_lib_module("gh-command")
    monkeypatch.setattr(reader, "_owner_here", lambda here, env_repo: "HereOrg")
    said = [(args, whose, reader.owner(reader.read(args), "/any", None)) for whose, its in calls.items() for args in its]
    return [(args, whose, its) for args, whose, its in said if its != whose]


def test_the_owner_of_a_call_is_the_one_it_is_about(monkeypatch):
    assert _wrong(monkeypatch, {whose: [args.split() for args in calls] for whose, calls in CALLS.items()}) == []


def test_a_graphql_call_is_about_the_owner_it_names_or_the_repository_here(monkeypatch):
    assert _wrong(monkeypatch, {
        whose: [["api", "graphql", *(word for field in fields for word in ("-f", field))] for fields in calls]
        for whose, calls in GRAPHQL.items()}) == []


@pytest.mark.parametrize("call", [
    ["search", "prs", "--owner", "OneOrg,Two"],
    ["search", "prs", "--owner", "OneOrg", "--owner", "Two"],
    ["search", "prs", "--repo", "OneOrg/x", "--repo", "Two/x"],
    ["search", "prs", "--repo", "OneOrg/x,Two/x"],
    ["search", "prs", "--owner", "OneOrg", "-R", "Two/x"],
    ["api", "graphql", "-f", 'query={a:repository(owner:"OneOrg",name:"x"){id} b:repository(owner:"Two",name:"y"){id}}'],
    ["api", "graphql", "-f", 'query=query($o:String!){organization(login:$o){id} user(login:"Two"){id}}', "-f", "o=OneOrg"],
], ids=["one flag", "two flags", "two repositories", "a list of them", "an owner and a repository", "two in a query",
        "two accounts"])
def test_a_call_about_several_owners_does_not_get_the_login_of_one(call):
    reader = load_lib_module("gh-command")
    with pytest.raises(SystemExit, match=r"it names several owners \((OneOrg, Two|Two, OneOrg)\).* Make one call for each"):
        reader.owner(reader.read(call), "/any", None)


def test_outside_a_checkout_a_call_is_about_no_owner(tmp_path):
    reader = load_lib_module("gh-command")
    assert reader.owner(reader.read(["pr", "list"]), str(tmp_path), None) == ""
    assert reader.owner(reader.read(["pr", "list"]), str(tmp_path), "OneOrg/x") == "OneOrg"


CHECKOUTS = [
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
]


def test_a_checkout_is_the_owners_whose_repository_gh_takes_there(tmp_path):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    config, reader, wrong = tmp_path / ".git" / "config", load_lib_module("gh-command"), []
    plain = config.read_text()
    for remotes, whose in CHECKOUTS:
        config.write_text(plain + "".join(
            f'[remote "{name.removeprefix("mark ")}"]\n\t{"gh-resolved" if name.startswith("mark ") else "url"} = {value}\n'
            for name, value in remotes.items()))
        if (said := reader._owner_here(str(tmp_path), None)) != whose:
            wrong.append((remotes, whose, said))
    assert wrong == []
