"""`connector link github --existing` (#3403): a GitHub App that exists becomes a team's.

The team is that of ``tests/fixtures/key_crew.py``. A local stand-in answers for GitHub, and takes only what the App's own key
signed. Every key, name and number is made up.
"""

from __future__ import annotations

import base64
from dataclasses import replace
from email.utils import formatdate
import json
from pathlib import Path
import re
import subprocess
import time

import pytest
import yaml

from claudlobby import github_login
from claudlobby.commands import connector_keys
from claudlobby.commands.connector_link import _by_hand
from claudlobby.connector_lists import with_logins
from claudlobby.config import GithubAppConfig, GitProject, ProjectConfig, load_fleet
from claudlobby.connectors import _PackLoader
from claudlobby.credentials import needed_by_the_app
from claudlobby.dotenv import read
from claudlobby.github_app import NEEDS
from tests.fixtures.fake_provider import fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import BEFORE, FLEET, scripted
from tests.test_connector_keys import _events, crew  # noqa: F401 - a fixture

NUMBER, INSTALLATION, KEY = "GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY_PATH"
TOKEN = "ghs_madeUpInstallationToken"
ALL = {name: least for name, (_title, least, _why) in NEEDS.items()} | {"metadata": "read"}


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    """The App's key file, one that is another App's, and what the App's signatures are checked with."""
    folder = tmp_path_factory.mktemp("keys")
    for name in ("app", "other"):
        subprocess.run(["openssl", "genrsa", "-out", str(folder / f"{name}.pem"), "2048"], check=True, capture_output=True)
    subprocess.run(["openssl", "rsa", "-in", str(folder / "app.pem"), "-pubout", "-out", str(folder / "app.pub")], check=True,
                   capture_output=True)
    return folder


def _b64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class GitHub:
    """The App 42, "crew-bots" of acme, as GitHub has it."""

    def __init__(self, fake, keys, folder: Path):  # noqa: F811
        self.keys, self.folder, self.signed = keys, folder, []
        self.installations = [self.on("acme")]
        self.repositories = ["acme/site", "acme/api"]
        self.app = {"id": 42, "slug": "crew-bots", "name": "Crew bots", "owner": {"login": "acme"}}
        self.refused = (401, {"date": formatdate(usegmt=True)}, {"message": "A JSON web token could not be decoded"})
        fake.on("GET", "/gh/app", fn=lambda req: self._as_app(req, self.app))
        fake.on("GET", r"/gh/app/installations\?per_page=100&page=(\d+)", fn=lambda req: self._as_app(req, self._page(
            self.installations, req)))
        fake.on("POST", r"/gh/app/installations/\d+/access_tokens", fn=lambda req: self._as_app(req, {"token": TOKEN}, 201))
        fake.on("GET", r"/gh/installation/repositories\?per_page=1", fn=lambda req: self._with_token(
            req, {"total_count": len(self.repositories), "repositories": []}))
        fake.on("GET", r"/gh/installation/repositories\?per_page=100&page=(\d+)", fn=lambda req: self._with_token(
            req, {"repositories": [{"full_name": one} for one in self._page(self.repositories, req)]}))
        fake.on("GET", "/gh/users/crew-bots%5Bbot%5D", fn=lambda req: self._with_token(req, {"id": 9001}))

    @staticmethod
    def on(account: str, number: int = 777, suspended=None, **permissions) -> dict:
        return {"id": number, "account": {"login": account}, "permissions": ALL | permissions, "suspended_at": suspended}

    @staticmethod
    def _page(items: list, req) -> list:
        at = 100 * int(req.path.rpartition("=")[2])
        return items[at - 100:at]

    def _as_app(self, req, answer, status: int = 200):
        jwt = req.headers.get("authorization", "").removeprefix("Bearer ")
        head, body, signature = jwt.split(".")
        (sig := self.folder / "sig").write_bytes(_b64(signature))
        good = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(self.keys / "app.pub"), "-signature", str(sig)],
                              input=f"{head}.{body}".encode(), capture_output=True).returncode == 0
        self.signed.append(jwt)
        return (status, {}, answer) if good and json.loads(_b64(body))["iss"] == 42 else self.refused

    @staticmethod
    def _with_token(req, answer):
        return (200, {}, answer) if req.headers.get("authorization") == f"Bearer {TOKEN}" else (401, {}, {})


@pytest.fixture
def github(crew, fake, keys, tmp_path):  # noqa: F811
    return GitHub(fake, keys, tmp_path)


def _settings(defaults: str = "", writer: str = "") -> str:
    """A team's settings file with these lines for the team and for one of its two bots."""
    return ("fleet:\n  name: crew\n  manager: writer\n" + (f"  defaults:\n{defaults}" if defaults else "")
            + f"  bots:\n    writer:\n      expertise: [x]\n{writer}    tester:\n      expertise: [x]\n")


def _followed(text: str, said: list[str]) -> str:
    """The settings file once a person has done what ``said`` says, and nothing else."""
    lines, after = text.splitlines(), {}
    steps = [step.splitlines() for step in "\n".join(said).strip("\n").split("\n\n")]
    for told, *new in steps:
        if told.startswith("The GitHub server that bots have now goes"):
            continue
        at = int(re.search(r"line (\d+)", told)[1]) - 1
        if told.startswith("Remove `"):
            lines[at] = None
        elif told.startswith("Put this in place of `github`"):
            (one,), old = new, r"github(: \{.*\})?(?=[],]|$)"
            at = next(n for n in range(at, len(lines)) if re.search(old, lines[n]))
            lines[at] = re.sub(old, one.strip().removeprefix("- "), lines[at], count=1)
        elif "between its brackets" in told:
            (one,), comma = new, ", " if "after a comma" in told else ""
            lines[at] = lines[at].replace("]", f"{comma}{one.strip()}]")
        else:
            assert told.startswith(("Add this ", "In `github_app:` of "))
            if told.startswith("In "):  # what these lines say takes the place of what stood there
                names = tuple(f"{line.split(':')[0]}:" for line in new)
                lines = [None if n > at and line and line.startswith(names) else line for n, line in enumerate(lines)]
            after.setdefault(at, []).extend(new)
    return "".join(f"{one}\n" for n, line in enumerate(lines) for one in (line, *after.get(n, ())) if one is not None)


@pytest.fixture
def link(crew, monkeypatch, capsys):  # noqa: F811
    from claudlobby.__main__ import main

    crew.paths.fleet_yaml.write_text(_settings("    model: opus\n    connectors:\n      - slack\n"))

    def run(*answers, words=("--existing",)):
        shown: list[str] = []
        monkeypatch.setattr(connector_keys, "open_terminal", lambda piped: scripted(answers, shown))
        status = main(["--root", str(crew.root), "--fleet", FLEET, "connector", "link", "github", *words])
        out = capsys.readouterr()
        return status, out.out + out.err, "\n".join(shown)
    return run


def _use(crew, *bots, slug="crew-bots", user=9001) -> None:  # noqa: F811
    for name in bots:
        crew.needs[name] = needed_by_the_app()
        crew.fleet.bots[name].github_app = GithubAppConfig(slug=slug, bot_user_id=user)


def test_an_app_is_linked_with_two_answers_and_one_yes(crew, github, link, keys):  # noqa: F811
    crew.fleet.projects = {"site": ProjectConfig("site", "Site", repos=["Acme/Site", "acme/docs"]),
                           "tool": ProjectConfig("tool", "Tool", git=GitProject("tool", github="else/tool"))}
    github.installations = [github.on("acme", statuses="read", actions=None)]
    status, out, shown = link("no number", "042", "/no/such.pem", "-----BEGIN RSA PRIVATE KEY-----", str(keys / "app.pem"), "yes")
    assert status == 0, out
    has, copy = read(crew.level), next((crew.root / "state/keys" / FLEET).iterdir())
    assert {name: has[name] for name in (NUMBER, INSTALLATION, KEY)} == {NUMBER: "42", INSTALLATION: "777", KEY: str(copy)}
    assert crew.level.read_text().startswith(BEFORE)
    assert copy.read_bytes() == (keys / "app.pem").read_bytes() and copy.stat().st_mode & 0o777 == 0o600
    # What was wrong was asked for again, and before the yes a person saw what GitHub said.
    assert "only digits" in shown and "could not be read" in shown and "Type where the file is" in shown
    assert shown.index("(what is typed from here on is not shown)") < shown.index("Type where the file is")  # the rest of a key
    before = shown[:shown.index("Save them?")]
    assert """
  App        crew-bots, number 42, of acme
  Reaches    2 repositories of acme: acme/site, acme/api
  Not in it  acme/docs and else/tool, which crew works on. Add them to the App at GitHub if its bots are to push there
  Lacks      Commit statuses: Read and write, to show a team's review on a pull request
             Actions: Read-only, to read why one failed
             Add them on the App's page, then approve that for acme
""" in before
    assert before.endswith(f"""
  Saves      its number, its place there and where a copy of its key is, in {crew.level}
  Copies     the key to {crew.root / "state/keys" / FLEET}, for your user only

""") and f"{NUMBER}:" not in out  # a heading with nothing below it
    assert crew.restarts == [] and [data["key"] for _event, data in _events(crew, "key_changed")] == [NUMBER, INSTALLATION, KEY]
    assert "The file that you gave still has the key in it.\n\ncrew-bots is linked. No bot uses it yet." in out
    # What it says to change in the settings file gives each bot the App and takes nothing away.
    file = crew.paths.fleet_yaml
    file.write_text(_followed(file.read_text(), out[out.index("\n\nAdd this"):out.index("\n\nThe bots of crew then")].splitlines()))
    for one in load_fleet(file)[0].bots.values():
        assert github_login.of_gh(one) == github_login.of_git(one) == github_login.Logins(github_login.APP)
        assert (one.github_app.slug, one.github_app.bot_user_id) == ("crew-bots", 9001) and one.model == "opus"
        assert [entry.name for entry in one.connectors] == ["github", "slack"]
    assert "What that takes is in" in link("", "")[1]  # the bots have it with the next update
    # No key, signature or token is anywhere but in the copy.
    secret = [line for line in (keys / "app.pem").read_text().splitlines() if "-----" not in line]
    kept = "".join(path.read_text(errors="replace") for path in crew.root.rglob("*") if path.is_file() and path != copy)
    for one in (*secret, *github.signed, TOKEN):
        assert one not in out + shown + kept


_FACTS = "    github_app: {slug: crew-bots, bot_user_id: 9001}\n"


@pytest.mark.parametrize("before, others", [
    (_settings(), []), (_settings("    connectors:\n    - slack\n    - gws: {instances: [work]}\n"), ["gws", "slack"]),
    (_settings("    connectors: [slack, notion]\n"), ["notion", "slack"]), (_settings("    connectors: []\n"), []),
    (_settings("    connectors:\n    model: opus\n"), []), (_settings("    connectors: [github, slack]\n"), ["slack"]),
    (_settings("    connectors:\n      - slack\n      - github: {login: computer}\n"), ["slack"]),
    (_settings("    mcp: [github, slack]\n    integrations: [notion]\n"), ["notion", "slack"]),
    (_settings("    connectors: [slack, github: {login: computer, owners: {Acme: {key: ACME_TOKEN}}}]\n"), ["slack"]),
    ("x-base: &base\n  connectors: [slack]\n" + _settings("    <<: *base\n    model: opus\n"), ["slack"]),
    (_settings("    model: opus\n", "      connectors: [github, slack]\n"), ["slack"]),
    (_settings("    connectors: [slack]\n    github_app:\n      slug: old-bots\n      enabled: false\n"), ["slack"]),
    (_settings("    connectors: [slack]\n" + _FACTS), ["slack"]),
    (with_logins(_settings("    connectors: [slack]\n").encode(), dict.fromkeys(
        ("writer", "tester"), {"login": "computer", "guide": False})).decode(), ["slack"]),
    (_settings("    connectors: [slack]\n", "      connectors: [notion, github: {login: {key: ACME_TOKEN}}]\n"),
     ["notion", "slack"])],
    ids=["nothing", "lines", "brackets", "empty brackets", "empty", "github", "a login", "older lists", "an owner's login",
         "merged", "a bot's own", "an old App", "the App's facts", "as an update writes it", "a login of one bot's own"])
def test_what_it_says_to_write_takes_nothing_from_the_settings(tmp_path, before, others):
    """A name that stands twice in fleet.yaml counts once, the last, and nothing says so."""
    (file := tmp_path / "fleet.yaml").write_text(before)
    had = {name: bot.connectors for name, bot in load_fleet(file)[0].bots.items()}
    said = _by_hand(file, {"slug": "crew-bots", "bot_user_id": "9001"}, [], all_use_it=False)
    file.write_text(_followed(before, said))
    yaml.load(file.read_text(), Loader=_PackLoader)  # it refuses a name that stands twice
    for name, bot in load_fleet(file)[0].bots.items():
        assert (bot.github_app.slug, bot.github_app.bot_user_id) == ("crew-bots", 9001)
        owners = next((entry.owners for entry in had[name] if entry.name == "github"), {})
        assert github_login.of_gh(bot) == github_login.Logins(github_login.APP, owners)
        assert [entry.guide for entry in bot.connectors if entry.name == "github"] == [
            next((entry.guide for entry in had[name] if entry.name == "github"), True)]
        rest = [entry for entry in bot.connectors if entry.name != "github"]
        assert rest == [entry for entry in had[name] if entry.name != "github"]
        assert name != "writer" or [entry.name for entry in rest] == others
    assert ("The GitHub server that bots have now goes" in "\n".join(said)) == any(
        entry.name == "github" and entry.server for its in had.values() for entry in its)
    assert _by_hand(file, {"slug": "crew-bots", "bot_user_id": "9001"}, [], all_use_it=False) == []


@pytest.mark.parametrize("before, lack, place", [
    (_settings(writer="      connectors: [github: {login: app}]\n"), ["writer"], "writer"),
    (_settings("    connectors: [github: {login: app}]\n"), ["tester", "writer"], "defaults"),
    (_settings("    github_app:\n      slug: old-bots\n"), ["tester", "writer"], "defaults"),
    (_settings(_FACTS, "      connectors: [github: {login: app}]\n      github_app:\n        enabled: false\n"), ["writer"],
     "writer"),
    ("x-app: &app\n  github_app: {slug: old-bots, orgs: [acme]}\n" + _settings(writer="      <<: *app\n"), ["writer"], "writer")],
    ids=["one bot", "all bots", "an old App", "a bot of its own", "merged"])
def test_the_facts_of_the_app_go_where_they_give_no_other_bot_the_app(tmp_path, before, lack, place):
    (file := tmp_path / "fleet.yaml").write_text(before)
    was = load_fleet(file)[0].bots
    had = {name: github_login.uses_app(bot) for name, bot in was.items()}
    said = _by_hand(file, {"slug": "crew-bots", "bot_user_id": "9001"}, lack, all_use_it=all(had.values()))
    assert f"`{place}:`" in "\n".join(said) and "login" not in "\n".join(said)
    file.write_text(_followed(before, said))
    bots = load_fleet(file)[0].bots
    assert {name: github_login.uses_app(bot) for name, bot in bots.items()} == had
    for name in lack:
        app, before_ = bots[name].github_app, was[name].github_app
        assert (app.slug, app.bot_user_id, app.orgs) == ("crew-bots", 9001, before_.orgs if before_ else [])


def test_enter_keeps_what_is_saved_and_says_how_the_app_stands(crew, github, link, keys):  # noqa: F811
    link("42", str(keys / "app.pem"), "yes")
    before = crew.level.read_text()
    status, out, shown = link("", "")
    assert status == 0 and crew.level.read_text() == before and "Enter for 42" in shown
    assert "nothing to save" in shown and "2 repositories of acme" in shown
    assert "crew-bots is linked" in out and "still has the key" not in out
    crew.paths.fleet_yaml.write_text("fleet: [")  # what was saved stays saved
    status, out, _shown = link("", "")
    assert status == 0 and f"{crew.paths.fleet_yaml} can't be read as it is now." in out


def test_a_link_goes_on_once_the_app_has_repositories(crew, github, link, keys):  # noqa: F811
    github.installations = []
    status, out, shown = link("42", str(keys / "app.pem"), "yes")
    has = read(crew.level)
    assert status == 0 and has[NUMBER] == "42" and Path(has[KEY]).is_file() and INSTALLATION not in has
    assert "  Reaches    nothing: it is on no account yet\n" in shown
    assert "  Saves      its number and where a copy of its key is, in" in shown
    assert f"{INSTALLATION} stays as it was, since the App is on no account yet." in out
    assert "https://github.com/apps/crew-bots/installations/new, then run this command again" in out and "github_app:" not in out
    github.installations = [github.on("acme")]
    status, out, shown = link("", "", "yes")
    assert status == 0 and read(crew.level) == has | {INSTALLATION: "777"} and "No bot uses it yet" in out
    assert f"{NUMBER} already" in out and f"{INSTALLATION} is saved for crew" in out


def test_one_of_several_accounts_is_chosen_and_kept(crew, github, link, keys):  # noqa: F811
    github.installations = [github.on("acme"), github.on("gone", 5, "2026-01-01T00:00:00Z"), github.on("other-org", 888)]
    status, out, shown = link("42", str(keys / "app.pem"), "3", "", words=("--existing",))
    assert status != 0 and "no account was chosen" in out and crew.level.read_text() == BEFORE
    assert "    1  acme\n    2  other-org\n" in shown and "no number from 1 to 2" in shown
    link("42", str(keys / "app.pem"), "2", "yes")
    assert read(crew.level)[INSTALLATION] == "888"
    status, _out, shown = link("", "")  # and is not asked again
    assert status == 0 and "2 repositories of other-org" in shown and read(crew.level)[INSTALLATION] == "888"


def test_a_suspended_app_is_named(crew, github, link, keys):  # noqa: F811
    github.installations = [github.on("acme", suspended="2026-01-01T00:00:00Z")]
    _status, out, shown = link("42", str(keys / "app.pem"), "yes")
    assert "nothing: it is suspended on acme" in shown and "Lift that at GitHub" in out and INSTALLATION not in read(crew.level)


@pytest.mark.parametrize("case, says", [
    ("another key", "GitHub knows no App 42 with this key"), ("another number", "GitHub knows no App 43 with this key"),
    ("no key", "not an RSA private key"), ("a slow clock", "clock is about 20 min behind GitHub's"),
    ("a fast clock", "clock is about 20 min ahead of GitHub's"), ("no answer", "GitHub: HTTP 503"),
    ("an odd name", "a form that it doesn't use"), ("an odd repository", "a form that it doesn't use"),
    ("no bot account", "GitHub: HTTP 404"), ("an incident", "during an open incident")])
def test_what_github_does_not_tell_changes_nothing(crew, fake, github, link, keys, tmp_path, case, says):  # noqa: F811
    number, file = "43" if case == "another number" else "42", keys / ("other.pem" if case == "another key" else "app.pem")
    if case == "no key":
        (file := tmp_path / "public.pem").write_text((keys / "app.pub").read_text())
    elif case.endswith("clock"):
        there = formatdate(time.time() + (1200 if "slow" in case else -1200), usegmt=True)
        fake.on("GET", "/gh/app", 401, {"message": "'Issued at' claim ('iat') must be an Integer"}, {"date": there})
    elif case == "no answer":
        fake.on("GET", r"/gh/app/installations.*", 503, {})
    elif case == "an odd name":
        github.app["slug"] = "crew\x1b[2J"
    elif case == "an odd repository":
        github.repositories.append("acme/\x1b[2J")
    elif case == "no bot account":
        fake.on("GET", "/gh/users/.*", 404, {"message": f"Nothing for {TOKEN}"})
    elif case == "an incident":  # in which GitHub can refuse a good key
        fake.on("GET", "/gh/app", 401, {})
        fake.page("/ghstatus", "github-api-incident")
    status, out, shown = link(number, str(file))
    assert status != 0 and says in out and "nothing was changed" in out and "\x1b" not in out + shown and TOKEN not in out + shown
    assert crew.level.read_text() == BEFORE and not (crew.root / "state/keys").exists()
    if case == "another key":  # the print that GitHub's page shows for a key, to compare
        public = subprocess.run(["openssl", "rsa", "-in", str(file), "-pubout", "-outform", "DER"], capture_output=True, check=True)
        print_ = subprocess.run(["openssl", "dgst", "-sha256", "-binary"], input=public.stdout, capture_output=True, check=True)
        assert f"SHA256:{base64.b64encode(print_.stdout).decode()}" in out


def test_a_team_whose_bots_use_another_app_gets_no_second_one(crew, github, link, keys):  # noqa: F811
    _use(crew, "writer", slug="old-bots")
    status, out, _shown = link("42", str(keys / "app.pem"))
    assert status != 0 and "writer uses the App old-bots" in out and crew.level.read_text() == BEFORE
    # With the same number it is this App, which has a new name at GitHub.
    crew.level.write_text(f"{BEFORE}{NUMBER}=42\n")
    status, out, _shown = link("", str(keys / "app.pem"), "yes", "")
    assert status == 0 and "writer signs in as crew-bots. For its commits the settings don't have the name" in out


def test_the_bots_that_use_it_already_are_tested_and_restarted(crew, github, link, keys):  # noqa: F811
    _use(crew, "writer", "tester")
    crew.fleet.bots["tester"].github_app.bot_user_id = None
    status, out, shown = link("42", str(keys / "app.pem"), "yes", "writer")
    assert status == 0 and "the key works and the installation reaches 2 repositories" in shown and crew.restarts == ["writer"]
    assert "tester signs in as crew-bots. For its commits the settings don't have the" in out and "connectors:" not in out
    crew.fleet.bots["tester"].github_app.bot_user_id = 9001
    assert "tester and writer use crew-bots." in link("", "", "")[1]


def test_what_is_there_already_and_who_else_reads_it_is_said_before_the_yes(crew, github, link, keys):  # noqa: F811
    """A team in the installation's own folder has one file with the whole installation."""
    crew.contexts[0].paths = paths = replace(crew.paths, fleet_dir=None)
    crew.another_team("dan")
    crew.needs["dan"] = needed_by_the_app()
    (level := paths.fleet_config_dir / ".env").write_text(f"{NUMBER}=7\n")
    status, _out, shown = link("42", str(keys / "app.pem"), "yes")
    before = shown[:shown.index("Save them?")]
    assert status == 0 and before.count("  Also       dan of others, for ") == 1 and "so this reaches them too" in before
    assert f"in {level}, in place of the value there\n" in before and read(level)[NUMBER] == "42"


def test_a_second_team_has_an_app_of_its_own(crew, github, link, keys):  # noqa: F811
    """What the whole installation has stays, and this team's own comes before it."""
    (crew.root / ".env").write_text(f"{NUMBER}=7\n")
    _status, out, shown = link("42", str(keys / "app.pem"), "yes", words=("--existing", "--json"))
    assert (crew.root / ".env").read_text() == f"{NUMBER}=7\n" and read(crew.level)[NUMBER] == "42"
    assert json.loads(out)["data"]["app"] == {"id": 42, "name": "crew-bots", "owner": "acme", "account": "acme",
                                              "bot_user_id": 9001, "repositories": ["acme/site", "acme/api"], "lacks": []}
    assert re.search(r"Hides +the App of .*, for this team alone", shown)


def test_every_repository_is_read_and_ten_are_shown(crew, github, link, keys):  # noqa: F811
    github.repositories = [f"acme/r{at}" for at in range(203)]
    crew.fleet.projects = {"last": ProjectConfig("last", "Last", repos=["acme/r202"])}
    _status, out, shown = link("42", str(keys / "app.pem"), "", words=("--existing", "--json"))
    assert "203 repositories of acme: acme/r0," in shown and "acme/r9 and 193 more" in shown and "Not in it" not in shown
    said = json.loads(out)["data"]
    assert len(said["app"]["repositories"]) == 203 and said["app"]["bot_user_id"] == 9001 and crew.level.read_text() == BEFORE


def test_what_it_needs_first(crew, link, fake):  # noqa: F811
    status, out, _shown = link("")
    assert status == 0 and "Nothing was typed" in out and crew.level.read_text() == BEFORE and fake.seen == []
