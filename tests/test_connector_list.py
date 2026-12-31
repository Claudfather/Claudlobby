"""``connectors:`` in fleet.yaml: the one list of the services a bot works with, and the two lists before it, ``mcp:``
and ``integrations:``, which are still read. How each gives a bot its files, and what is said of a line that does nothing.
"""
import itertools
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import composer, connectors, doctor, validator
from claudlobby.__main__ import main
from claudlobby.commands import orientation
from claudlobby.config import _connectors_of, _merge_connectors, load_fleet_snapshot
from claudlobby.paths import Paths
from claudlobby.plane import registry_emit
from tests.conftest import MINIMAL_FLEET_YAML
from tests.package_fixtures import git_package


def read(**holder):
    return [(entry.name, entry.instances, entry.server) for entry in _connectors_of(holder, where="bot 'lead'")]


def test_the_forms_of_an_entry():
    assert read(connectors=["posthog", {"gws": {"instances": ["work", "home"]}}, {"notion": {"server": False}}, {"neon": None},
                            {"linear": {}}, {"github": {"server": True, "instances": ["ci"]}}, "mail/a", "mail/"]) == [
        ("posthog", ["default"], True), ("gws", ["work", "home"], True), ("notion", ["default"], False),
        ("neon", ["default"], True), ("linear", ["default"], True), ("github", ["ci"], True),
        ("mail/a", ["default"], True), ("mail/", ["default"], True)]
    assert read(connectors=[]) == read(connectors=None) == read() == []


@pytest.mark.parametrize("entry", [
    7, None, "", " ", ["posthog"], {}, {"posthog": None, "neon": None}, {7: None}, {"gws": ["work"]}, {"gws": "work"},
    {"gws": {"instance": ["work"]}}, {"gws": {"instances": "work"}}, {"gws": {"instances": [1]}}, {"gws": {"instances": [""]}},
    {"gws": {"instances": None}}, {"gws": {"server": "no"}}, {"gws": {"server": None}},
    {"gws": {"server": False, "instances": ["work"]}},
])
def test_an_entry_that_cannot_be_read_is_refused_and_not_passed_over(entry):
    with pytest.raises(ValueError, match=r"bot 'lead': entry 2 of `connectors:` can't be read\. Write `posthog`, or "):
        read(connectors=["neon", entry])


@pytest.mark.parametrize("value", ["posthog", {"posthog": None}, True, 0])
def test_a_value_that_is_no_list_is_refused(value):
    with pytest.raises(ValueError, match="bot 'lead': `connectors:` must be a list"):
        read(connectors=value)


@pytest.mark.parametrize("old", ["mcp", "integrations"])
def test_one_place_has_the_one_list_or_the_two_before_it(tmp_path, old):
    with pytest.raises(ValueError, match=f"bot 'lead': `connectors:` takes the place of .* Move what `{old}:` lists to it"):
        read(connectors=["posthog"], **{old: ["neon"]})
    # An old list with nothing in it, as in the ready-made teams, is no second answer.
    for empty in ([], None):
        assert read(connectors=["posthog"], **{old: empty}) == [("posthog", ["default"], True)]
    # The team's defaults and a bot are two places.
    for defaults, own in (({old: ["neon"]}, {"connectors": ["posthog"]}), ({"connectors": ["posthog"]}, {old: ["neon"]})):
        bot = _team(tmp_path, defaults, own)[0].bots["lead"]
        assert [entry.name for entry in bot.connectors] == ["neon", "posthog"]


def test_a_service_named_twice_has_its_server_when_one_line_has_it():
    lines = _connectors_of({"connectors": [{"gws": {"server": False}}, {"gws": {"instances": ["work"]}}, "gws", "acme"]}, where="x")
    assert [(entry.name, entry.instances, entry.server) for entry in _merge_connectors(lines[:2], lines[2:])] == [
        ("acme", ["default"], True), ("gws", ["work"], True)]
    assert [entry.server for entry in _merge_connectors(lines[:1])] == [False]


def _team(root, defaults, own):
    document = yaml.safe_load(MINIMAL_FLEET_YAML)
    document["fleet"]["defaults"].update(defaults)
    document["fleet"]["bots"]["lead"].update(own)
    paths = Paths(root=root, fleet_dir=root, package=git_package(root))
    return load_fleet_snapshot(root / "fleet.yaml", yaml.safe_dump(document).encode(), None)[0], paths


def test_an_old_entry_is_one_new_entry_for_every_shipped_service(tmp_path):
    """The bot is the same one, so its files and its rights are. A server never came without its guide, and still doesn't."""
    def bot(**own):
        return _team(tmp_path, {}, own)[0].bots["lead"]
    paths = _team(tmp_path, {}, {})[1]
    servers, guides = ({one.name for one in found if one.shipped} for found in (
        connectors.servers(paths), connectors.all_guides(paths)))
    assert len(servers) > 10 and len(guides - servers) > 5
    for name in servers:
        assert bot(mcp=[name]) == bot(connectors=[name]) == bot(mcp=[name], integrations=[name])
        assert bot(integrations=[name]) == bot(connectors=[{name: {"server": False}}]) != bot(connectors=[name])
    for name in guides - servers:
        both = [bot(**own) for own in ({"integrations": [name]}, {"connectors": [name]})]
        assert [composer.resolve_effective_integrations(one, paths) for one in both] == [[name], [name]]
        assert [composer.compose_mcp_json(one, paths) for one in both] == [composer.compose_mcp_json(bot(), paths)] * 2


def test_each_bot_has_its_own_form_beside_the_other(tmp_path):
    document = yaml.safe_load(MINIMAL_FLEET_YAML)["fleet"]
    for shared in ({"mcp": ["github"], "integrations": ["vercel"]}, {"connectors": ["github", {"vercel": {"server": False}}]}):
        document["defaults"].update(shared)
        document["bots"]["lead"].update(mcp=["posthog"], integrations=["notion"])
        document["bots"]["worker-1"].update(connectors=["posthog", {"notion": {"server": False}}])
        fleet = load_fleet_snapshot(tmp_path / "fleet.yaml", yaml.safe_dump({"fleet": document}).encode(), None)[0]
        lead, worker = ([(entry.name, entry.server) for entry in fleet.bots[name].connectors] for name in ("lead", "worker-1"))
        assert lead == worker == [("github", True), ("notion", False), ("posthog", True), ("vercel", False)]
        assert fleet.overruled_connectors == ()
        for key in shared:
            del document["defaults"][key]


def _overruled(root, defaults, own):
    lines = _team(root, defaults, own)[0].overruled_connectors
    return [line.removeprefix("bot 'lead': connector ").split(". ")[0] for line in lines if line.startswith("bot 'lead'")]


def test_a_line_that_another_one_overrules_is_named(tmp_path, monkeypatch):
    work, home = ({"gws": {"instances": [name]}} for name in ("work", "home"))
    lost = "'gws' has the accounts work, not home"
    assert _overruled(tmp_path, {"mcp": [work]}, {"mcp": [home]}) == [lost]
    assert _overruled(tmp_path, {"mcp": [work]}, {"connectors": [home]}) == [lost]
    assert _overruled(tmp_path, {}, {"connectors": [work, home]}) == _overruled(tmp_path, {}, {"mcp": [work, home]}) == [lost]
    assert _overruled(tmp_path, {"connectors": ["gws"]}, {"connectors": [work]}) == ["'gws' has the accounts default, not work"]
    guide = {"notion": {"server": False}}
    kept = ("'notion' has its server in spite of `server: false`, since another line lists it with the server, in `defaults:` "
            "or on the bot")
    assert _overruled(tmp_path, {"connectors": ["notion"]}, {"connectors": [guide]}) == [kept]
    assert _overruled(tmp_path, {"mcp": ["notion"]}, {"connectors": [guide]}) == [kept]
    for defaults, own in ((["notion", guide], []), ([], [guide, "notion"])):
        assert _overruled(tmp_path, {"connectors": defaults}, {"connectors": own}) == [kept]
    login = {"github": {"login": "app"}}
    assert _overruled(tmp_path, {"connectors": [login]}, {"mcp": ["github"]}) == [
        "'github' has no server in spite of `mcp:`, since a line that names a GitHub login brings none"]
    assert _overruled(tmp_path, {"connectors": [login]}, {"connectors": ["github"]}) == []  # which keeps the team's line
    assert _overruled(tmp_path, {"mcp": ["github"]}, {"connectors": [login]}) == []  # the bot's own line says so
    alone, said = {"github": {"login": "app", "guide": False}}, [
        "'github' has no guide in spite of the line for it, since the one that names a GitHub login says `guide: false`"]
    for defaults, own in (([], [alone, "github"]), ([alone], ["github"]), ([alone], [{"github": {"server": False}}])):
        assert _overruled(tmp_path, {"connectors": defaults}, {"connectors": own}) == said
    assert _overruled(tmp_path, {"connectors": ["github"]}, {"connectors": [alone]}) == []
    # Nothing is lost here: the same accounts, no accounts of its own, a guide alone that a bot or the older list adds to.
    for defaults, own in (([work], [work]), ([work], ["gws"]), ([guide], [guide]), ([guide], ["notion"])):
        assert _overruled(tmp_path, {"connectors": defaults}, {"connectors": own}) == []
    assert _overruled(tmp_path, {"mcp": ["notion"]}, {"integrations": ["notion"]}) == []
    monkeypatch.setattr(validator, "_validate_mcp_packages", lambda *a: None)
    rows = validator.validate(*_team(tmp_path, {"mcp": [work]}, {"mcp": [home]})).categorized()
    assert [text for kind, text in rows if kind == "connector-overruled"] == [
        f"bot 'lead': connector {lost}. The first line that gives its server counts, the team's before the bot's. "
        "Name all its accounts there"]


@pytest.mark.parametrize("old", ["--mcp", "--integrations"])
@pytest.mark.parametrize("value", [["github"], []])
def test_bot_create_names_the_new_option_for_an_old_one(old, value, capsys):
    assert main(["bot", "create", "--name", "sol", old, *value]) == 2
    said = capsys.readouterr().err
    assert f"{old} is now --connectors, which gives" in said and "{server: false}" in said


def _files(root, defaults, own, bot="lead"):
    fleet, paths = _team(root, defaults, own)
    return composer.render_bot_files(fleet.bots[bot], fleet, paths, boot_delay_s=0, cascade={})


@pytest.fixture
def own_files(tmp_path):
    """A fleet's own server, its own guides in a folder, and a guide named like the second account of a service."""
    for name, content in {"mcp/ledger.json": '{"ledger": {"command": "ledger-mcp"}}',
                          "integrations/mail/a.md": "---\ntitle: Mail A\n---\nText.\n",
                          "integrations/mail/b.md": "---\ntitle: Mail B\n---\nText.\n",
                          "integrations/gws-work.md": "---\ntitle: How we use gws\n---\nText.\n"}.items():
        path = tmp_path / "library" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return tmp_path


OLD = ({"mcp": ["github", {"gws": {"instances": ["work"]}}], "integrations": ["vercel", "notion"]},
       {"mcp": ["ledger", "linear", "gws"], "integrations": ["mail/", "neon", "linear", "gws-work"]})
NEW = ({"connectors": ["github", {"gws": {"instances": ["work"]}}, "vercel", {"notion": {"server": False}}]},
       {"connectors": ["ledger", "linear", "gws", "mail/", "neon", "gws-work"]})


def test_the_one_list_gives_the_same_files_as_the_two_before_it(own_files):
    old, new = _files(own_files, *OLD), _files(own_files, *NEW)
    assert old == new
    for part in ('"github"', '"gws-work"', '"ledger"', '"linear"'):
        assert part in new[".mcp.json"].content
    assert '"notion"' not in new[".mcp.json"].content
    for title in ("### Mail A", "### Mail B", "### How we use gws", "### Neon", "### Notion", "### Vercel"):
        assert title in new["CLAUDE.md"].content, title
    assert _files(own_files, *OLD, bot="worker-1") == _files(own_files, *NEW, bot="worker-1")


def test_the_order_of_the_lines_means_nothing(own_files):
    shared, own = (lists["connectors"] for lists in NEW)
    first = _files(own_files, *NEW)
    for more in itertools.islice(itertools.permutations(own), 0, None, 131):
        assert _files(own_files, {"connectors": shared[::-1]}, {"connectors": [*more]}) == first


def test_what_is_told_of_a_bot(tmp_path):
    """``bot show`` has the list as it was read. The record has the servers and the guides that the bot really has."""
    fleet, paths = _team(tmp_path, {"connectors": ["github"]}, {"connectors": ["nowhere", {"notion": {"server": False}}, "neon"]})
    told = orientation._bot(SimpleNamespace(fleet=fleet, paths=paths), "lead")
    assert told["declared"]["connectors"] == ["github", "neon", "notion", "nowhere"]
    equipment = told["effective_configuration"]["equipment"]
    assert (equipment["mcp"], equipment["integrations"]) == (["github"], ["github", "neon", "notion"])
    lists = [registry_emit.fleet_payload(paths, _team(tmp_path, defaults, {})[0], None)["defaults_summary"]["list_tier_hashes"]
             for defaults in ({}, {"connectors": ["github"]}, {"connectors": ["neon"]})]
    assert len({one["connectors"] for one in lists}) == 3


def test_doctor_looks_for_the_servers_alone(tmp_path):
    """That a guide is missing is a warning of ``config validate``, not a failure here."""
    for listed, status in (
            ({"integrations": ["nowhere"]}, "pass"), ({"connectors": [{"nowhere": {"server": False}}]}, "pass"),
            ({"connectors": ["neon"]}, "pass"), ({"mcp": ["nowhere"]}, "fail"), ({"connectors": ["nowhere"]}, "fail")):
        report = doctor.DoctorReport()
        doctor.check_mcp_configs(*_team(tmp_path, {}, listed), report)
        assert [check.status for check in report.checks] == [status], listed


def test_what_validate_says_of_a_name(own_files, monkeypatch):
    monkeypatch.setattr(validator, "_validate_mcp_packages", lambda *a: None)

    def said(*connectors):
        rows = validator.validate(*_team(own_files, {}, {"connectors": [*connectors]})).categorized()
        return [text.removeprefix("bot 'lead': connector ") for kind, text in rows if kind == "connector-missing"]
    assert said("neon", "github", "ledger", "mail/", "mail/a", {"notion": {"server": False}},
                {"gws": {"instances": ["work"]}}) == []
    assert said("posthgo") == ["'posthgo' is in neither library/connectors/ nor the fleet's library/mcp/ or "
                               "library/integrations/, so the bot goes without it — did you mean 'posthog'?"]
    assert said({"ledger": {"server": False}}) == ["'ledger' has no guide, and `server: false` leaves out its server"]
    assert said({"neon": {"instances": ["work"]}}) == ["'neon' has a guide and no server, so its `instances:` do nothing"]
