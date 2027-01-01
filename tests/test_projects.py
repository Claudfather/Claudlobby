"""fleet.yaml `projects`: the field, the derived registry, `project show` and composition."""

from __future__ import annotations

import json
from pathlib import Path
import shlex

import pytest
import yaml

from claudlobby.config import GitProject, load_fleet_snapshot
from tests.package_fixtures import git_package
from tests.test_printify_skill import _grant_allows
from claudlobby.paths import Paths


def _fleet(tmp_path, projects=None, bots=None, **defaults):
    body = {"fleet": {"name": "web-app", "manager": "lead", "service_prefix": "com.example.web-app",
                      "defaults": {**({"projects": projects} if projects is not None else {}), **defaults},
                      "bots": bots or {"lead": {"expertise": ["project-team"], "manages": ["engineer"]},
                                       "engineer": {"expertise": ["project-team"], "reports_to": "lead"}}}}
    return load_fleet_snapshot(tmp_path / "fleet.yaml", yaml.safe_dump(body).encode(), None)[0]


def _local(name="first-project"):
    return str(Path.home() / "claudfather-projects" / f"{name}.git")


def test_defaults_projects_reach_every_bot_and_a_bot_list_replaces_them(tmp_path):
    fleet = _fleet(tmp_path, [{"name": "first-project", "origin": {"local": _local()}}],
                   bots={"lead": {"expertise": ["project-team"]},
                         "engineer": {"expertise": ["project-team"], "projects": [
                             {"name": "site", "origin": {"github": "example-org/site"}, "merge": "ask"}]}})
    assert fleet.bots["lead"].projects == (GitProject("first-project", local=_local()),)
    site = fleet.bots["engineer"].projects[0]
    assert site == GitProject("site", github="example-org/site")
    assert site.clone_url == "https://github.com/example-org/site.git" and site.origin == {"github": "example-org/site"}


@pytest.mark.parametrize(("entry", "message"), [
    ({"name": "Bad", "origin": {"local": "~/claudfather-projects/x.git"}}, "project name"),
    ({"name": "x", "origin": {"local": "~/claudfather-projects/x.git"}, "merge": "auto"}, "merge must be"),
    ({"name": "x", "origin": {"local": "/opt/x.git"}}, "inside the account's home"),
    ({"name": "x", "origin": {"local": "~"}}, "inside the account's home"),
    ({"name": "x", "origin": {"local": "~/.ssh/x.git"}}, "protected"),
    ({"name": "x", "origin": {"local": "~/.config/gh"}}, "protected"),
    ({"name": "x", "origin": {"local": "~/my projects/x.git"}}, "letters, digits"),
    ({"name": "x", "origin": {"local": "~/a/x.git", "github": "o/x"}}, "exactly one"),
    ({"name": "x", "origin": {"github": "owner/../x"}}, "OWNER/NAME"),
    ({"name": "x", "origin": {"github": "owner"}}, "OWNER/NAME"),
    ({"name": "x"}, "exactly name, origin"),
    ({"name": "x", "origin": {"local": "~/a/x.git"}, "copy": "y"}, "exactly name, origin"),
])
def test_refused_projects(tmp_path, entry, message):
    with pytest.raises(ValueError, match=message):
        _fleet(tmp_path, [entry])


@pytest.mark.parametrize(("leads_to", "below"), [("system", ""), ("protected", ""), ("outside_home", ""),
                                               ("inside_home", ""), ("outside_home", "/x.git")])
def test_a_link_below_home_refuses_wherever_it_leads(tmp_path, leads_to, below):
    home = Path.home().resolve()
    (home / ".ssh").mkdir(exist_ok=True)
    (home / "real.git").mkdir()
    target = {"system": Path("/etc"), "protected": home / ".ssh", "outside_home": tmp_path,
              "inside_home": home / "real.git"}[leads_to]
    (home / "linked").symlink_to(target)
    written = "~/linked" + below
    with pytest.raises(ValueError, match="no links"):
        _fleet(tmp_path, [{"name": "x", "origin": {"local": written}}])


def test_a_home_reached_through_a_link_keeps_its_real_path(tmp_path, monkeypatch):
    home = Path.home().resolve()
    link = tmp_path / "home-link"
    link.symlink_to(home)
    monkeypatch.setenv("HOME", str(link))
    fleet = _fleet(tmp_path, [{"name": "x", "origin": {"local": "~/claudfather-projects/x.git"}}])
    assert fleet.bots["lead"].projects[0].local == str(home / "claudfather-projects/x.git")


def test_duplicate_names_and_disagreeing_bots_refuse(tmp_path):
    entry = {"name": "x", "origin": {"local": "~/a/x.git"}}
    with pytest.raises(ValueError, match="declared twice"):
        _fleet(tmp_path, [entry, entry])
    with pytest.raises(ValueError, match="two different origins"):
        _fleet(tmp_path, [entry], bots={"lead": {"expertise": ["project-team"]}, "engineer": {
            "expertise": ["project-team"], "projects": [{"name": "x", "origin": {"local": "~/b/x.git"}}]}})


def test_projects_derive_registry_entries_that_win_their_names(tmp_path):
    project = tmp_path / "home-folder" / "first-project"
    fleet = _fleet(tmp_path, [{"name": "first-project", "origin": {"local": _local()}},
                              {"name": "site", "origin": {"github": "example-org/site"}}],
                   scope={"org": "example-org", "repos": ["site", "first-project"]},
                   mounts={"project": str(project)})
    registry = fleet.projects
    assert registry["first-project"].git == GitProject("first-project", local=_local())
    assert registry["first-project"].repos == [] and registry["first-project"].validation.tier == "review"
    # A github origin's repository derives nothing more; a repo or folder that would
    # take a project's name yields it (a repo takes its qualified name, a folder a number).
    assert registry["site"].repos == ["example-org/site"]
    assert "example-org/site" not in [r for key, p in registry.items() if key != "site" for r in p.repos]
    assert registry["example-org-first-project"].repos == ["example-org/first-project"]
    assert registry["first-project-2"].directory == str(project)
    assert set(registry) == {"first-project", "site", "example-org-first-project", "first-project-2"}
    from claudlobby.config import derived_project_sources
    assert derived_project_sources(registry) == ["scope.repos", "mounts.project", "projects"]
    assert derived_project_sources({k: v for k, v in registry.items() if v.git}) == ["projects"]


def test_project_show_reports_origin_merge_and_copy(tmp_path):
    from claudlobby.commands.orientation import _project
    from types import SimpleNamespace

    fleet = _fleet(tmp_path, [{"name": "first-project", "origin": {"local": _local()}}])
    context = SimpleNamespace(fleet=fleet, paths=SimpleNamespace(fleet_config_dir=tmp_path,
                              fleet_yaml=tmp_path / "fleet.yaml", projects_yaml=tmp_path / "projects.yaml"))
    shown = _project(context, fleet.projects["first-project"])
    assert shown["origin"] == {"local": _local()} and shown["merge"] == "ask"
    assert shown["copy"] == "projects/first-project"
    assert shown["validation"]["source"] == "derived_from_bot_projects"
    plain = _fleet(tmp_path, scope={"org": "example-org", "repos": ["shop"]})
    assert not {"origin", "merge", "copy"} & set(_project(context, plain.projects["shop"]))


def _render(tmp_path, content, bot_id):
    from claudlobby.composer import render_bot_files

    fleet, _ = load_fleet_snapshot(tmp_path / "fleet.yaml", content, None)
    paths = Paths(root=tmp_path / "data", fleet_dir=tmp_path / "data", package=git_package(tmp_path / "data"))
    return fleet, render_bot_files(fleet.bots[bot_id], fleet, paths)


@pytest.mark.parametrize("bot_id", ["lead", "engineer", "reviewer"])
def test_a_fleet_without_projects_composes_as_before(tmp_path, bot_id):
    from claudlobby.commands.setup import _template_config

    project = Path.home() / "work"; project.mkdir()
    content = _template_config("local-project", "local-team", None, "Review it", project_directory=str(project))
    document = yaml.safe_load(content)
    assert "projects" not in document["fleet"]["defaults"]
    document["fleet"]["defaults"]["projects"] = []
    _, before = _render(tmp_path, content, bot_id)
    _, after = _render(tmp_path, yaml.safe_dump(document, sort_keys=False).encode(), bot_id)
    assert {name: f and f.content for name, f in before.items()} == {name: f and f.content for name, f in after.items()}
    assert before[".gitconfig"] is None
    assert "CLAUDLOBBY_PROJECTS" not in before["bot.conf"].content
    assert "GIT_CONFIG_GLOBAL" not in before["bot.conf"].content


@pytest.mark.parametrize("bot_id", ["lead", "engineer", "reviewer"])
def test_project_team_composes_narrow_rules_identity_and_clone_list(tmp_path, bot_id):
    from claudlobby.commands.setup import _template_config

    content = _template_config("project-team", "web-app", None, "Build the app", project_new="first-project")
    fleet, files = _render(tmp_path, content, bot_id)
    bot = fleet.bots[bot_id]
    origin = str(Path.home().resolve() / "claudfather-projects" / "first-project.git")
    assert bot.projects == (GitProject("first-project", local=origin),)
    assert bot.expertise == ["project-team"] + ["project-team-lead"] * (bot_id == "lead") and bot.permission_mode == "auto"
    assert "worker-lifecycle" not in bot.protocols and not bot.connectors and not bot.channels
    settings = json.loads(files[".claude/settings.local.json"].content)
    allow, deny = settings["permissions"]["allow"], settings["permissions"]["deny"]
    assert not any(rule.startswith(("Bash(git", "Bash(gh")) and rule != "Bash(gh pr list *)" for rule in allow)
    assert [rule for rule in allow if "project merge" in rule] == (
        ["Bash(claudlobby --json project merge *)"] if bot_id == "lead" else [])
    assert ("Edit(./projects/**)" in allow) == (bot_id != "reviewer") and "Read(./projects/**)" in allow
    gh = f"/{Path.home().resolve()}/.config/gh/**"
    assert {"Bash(gh auth *)", f"Read({gh})", f"Edit({gh})"} <= set(deny)
    if bot_id == "reviewer":
        assert {"Edit", "Write", "NotebookEdit"} <= set(deny)

    def denied(command):
        return any(_grant_allows(rule, command) for rule in deny if rule.startswith("Bash("))

    # Only the lead merges, and no bot changes the shared repository by hand.
    merge = f"claudlobby --json project merge first-project --branch task/a --commit {'a' * 40} --permission p"
    assert denied(merge) == (bot_id != "lead") and f"Edit(/{origin}/**)" in deny
    for command in (f"rm {origin}/hooks/pre-receive", "rm ~/claudfather-projects/first-project.git/hooks/pre-receive",
                    f"git --git-dir={origin} update-ref refs/heads/main HEAD", "git update-ref refs/heads/main HEAD",
                    "git config core.hooksPath /dev/null", "git push --receive-pack=x origin HEAD:main"):
        assert denied(command), command
    assert not any(denied(command) for command in ("git push origin task/a", "git fetch origin", "git status"))
    conf = files["bot.conf"].content
    assert f"export CLAUDLOBBY_PROJECTS={shlex.quote(f'first-project={origin}')}" in conf
    assert 'export GIT_CONFIG_GLOBAL="$BOT_DIR/.gitconfig"' in conf
    gitconfig = files[".gitconfig"].content
    assert gitconfig.index("[include]") < gitconfig.index("[user]")
    title = {"lead": "Lead", "engineer": "Engineer", "reviewer": "Reviewer"}[bot_id]
    assert f'\tname = "{title}"\n\temail = {bot_id}@web-app.invalid\n' in gitconfig
    assert "credential" not in gitconfig  # a local project needs no GitHub helper
    instructions = files["CLAUDE.md"].content
    prose = " ".join(instructions.split())
    assert "these rules decide for this project" in prose
    assert "only through `claudlobby project merge`" in prose
    assert "### Worker Lifecycle Protocol" not in instructions
    if bot_id == "lead":
        assert len(instructions.encode()) < 128 * 1024


def test_routed_bots_add_the_identity_and_bots_without_projects_compose_none(tmp_path):
    from claudlobby.composer import compose_bot_gitconfig
    from dataclasses import replace

    fleet = _fleet(tmp_path, [{"name": "site", "origin": {"github": "example-org/site"}}])
    paths = Paths(root=tmp_path, fleet_dir=tmp_path, package=git_package(tmp_path))
    bot = fleet.bots["engineer"]
    routed = compose_bot_gitconfig(replace(bot, git_credentials={"example-org": "SITE_TOKEN"}), paths, "web-app")
    assert routed.rstrip().endswith("email = engineer@web-app.invalid")
    assert compose_bot_gitconfig(replace(bot, projects=()), paths, "web-app") is None


def test_a_git_project_kept_on_this_computer_needs_no_repository_to_validate(tmp_path):
    """The project-team's derived registry names a local repository, not a GitHub one: it is not an error."""
    from claudlobby.commands.setup import _template_config
    from claudlobby.validator import validate

    content = _template_config("project-team", "web-app", None, "Build the app", project_new="first-project")
    fleet, _ = load_fleet_snapshot(tmp_path / "fleet.yaml", content, None)
    paths = Paths(root=tmp_path / "data", fleet_dir=tmp_path / "data", package=git_package(tmp_path / "data"))
    assert fleet.projects_derived and fleet.projects["first-project"].repos == []
    assert not [error for error in validate(fleet, paths).errors if "repos is empty" in error]


def _declared(tmp_path, projects_yaml, projects=None, **defaults):
    body = {"fleet": {"name": "web-app", "manager": "lead", "service_prefix": "com.example.web-app",
                      "defaults": {**({"projects": projects} if projects is not None else {}), **defaults},
                      "bots": {"lead": {"expertise": ["project-team"]}}}}
    content = yaml.safe_dump(projects_yaml).encode() if projects_yaml is not None else None
    return load_fleet_snapshot(tmp_path / "fleet.yaml", yaml.safe_dump(body).encode(), content)[0]


_SHOP = {"projects": {"shop": {"title": "Shop", "repos": ["example-org/shop"], "validation": {"tier": "preview"}}}}


def test_a_declared_projects_yaml_keeps_the_git_projects_fleet_yaml_names(tmp_path):
    fleet = _declared(tmp_path, _SHOP, [{"name": "first-project", "origin": {"local": _local()}}],
                      scope={"org": "example-org", "repos": ["other"]}, mounts={"project": str(tmp_path / "dir")})
    assert not fleet.projects_derived
    # scope.repos and mounts.project stay replaced by the declared file.
    assert set(fleet.projects) == {"shop", "first-project"}
    assert fleet.projects["shop"].validation.tier == "preview" and fleet.projects["shop"].git is None
    kept = fleet.projects["first-project"]
    assert kept.git == GitProject("first-project", local=_local()) and kept.validation.tier == "review"


def test_a_declared_entry_adds_its_bar_to_a_git_project_it_shares_a_key_with(tmp_path):
    fleet = _declared(tmp_path, {"projects": {"site": {"title": "Site", "repos": ["example-org/site"],
                                                       "validation": {"tier": "preview"}}}},
                      [{"name": "site", "origin": {"github": "example-org/site"}},
                       {"name": "zed", "origin": {"local": _local("zed")}},
                       {"name": "alpha", "origin": {"local": _local("alpha")}}])
    assert list(fleet.projects) == ["site", "alpha", "zed"]  # declared first, kept sorted after
    site = fleet.projects["site"]
    assert site.title == "Site" and site.validation.tier == "preview" and site.declared
    assert site.git == GitProject("site", github="example-org/site")
    assert site.repos == ["example-org/site"]
    assert not fleet.projects["alpha"].declared


def test_an_attached_git_project_adds_its_repository_once(tmp_path):
    fleet = _declared(tmp_path, {"projects": {"site": {"title": "Site", "repos": ["example-org/docs"]}}},
                      [{"name": "site", "origin": {"github": "example-org/site"}}])
    assert fleet.projects["site"].repos == ["example-org/docs", "example-org/site"]


def test_project_show_reads_a_clashing_declared_entry_as_declared_with_its_origin(tmp_path):
    from claudlobby.commands.orientation import _project
    from types import SimpleNamespace

    fleet = _declared(tmp_path, {"projects": {"site": {"title": "Site", "repos": ["example-org/site"],
                                                       "validation": {"tier": "preview"}}}},
                      [{"name": "site", "origin": {"github": "example-org/site"}},
                       {"name": "first-project", "origin": {"local": _local()}}])
    context = SimpleNamespace(fleet=fleet, paths=SimpleNamespace(fleet_config_dir=tmp_path,
                              fleet_yaml=tmp_path / "fleet.yaml", projects_yaml=tmp_path / "projects.yaml"))
    shown = _project(context, fleet.projects["site"])
    assert shown["origin"] == {"github": "example-org/site"} and shown["copy"] == "projects/site"
    assert shown["validation"]["source"] == "projects_yaml_or_loader_default"
    assert shown["validation"]["source_path"] == str(tmp_path / "projects.yaml")
    kept = _project(context, fleet.projects["first-project"])
    assert kept["validation"]["source"] == "derived_from_bot_projects"
    assert kept["validation"]["source_path"] == str(tmp_path / "fleet.yaml")


def test_a_git_project_on_a_repository_a_declared_entry_lists_is_not_kept_again(tmp_path):
    from claudlobby.validator import validate

    fleet = _declared(tmp_path, {"projects": {"site-web": {"title": "Site", "repos": ["example-org/site"]}}},
                      [{"name": "site", "origin": {"github": "example-org/site"}}])
    assert set(fleet.projects) == {"site-web"}
    paths = Paths(root=tmp_path / "data", fleet_dir=tmp_path / "data", package=git_package(tmp_path / "data"))
    assert "project-overlap" not in str(validate(fleet, paths).warnings)


def test_a_declared_entry_with_no_repos_validates_only_for_a_team_project_key(tmp_path):
    from claudlobby.validator import validate

    paths = Paths(root=tmp_path / "data", fleet_dir=tmp_path / "data", package=git_package(tmp_path / "data"))
    bar = {"projects": {"first-project": {"title": "First", "validation": {"tier": "preview"}}}}
    fleet = _declared(tmp_path, bar, [{"name": "first-project", "origin": {"local": _local()}}])
    assert not [e for e in validate(fleet, paths).errors if "repos is empty" in e]
    stray = _declared(tmp_path, {"projects": {"nope": {"title": "Nope"}}},
                      [{"name": "first-project", "origin": {"local": _local()}}])
    assert any("repos is empty" in e for e in validate(stray, paths).errors)


def test_without_projects_yaml_the_derived_registry_is_unchanged(tmp_path):
    fleet = _declared(tmp_path, None, [{"name": "first-project", "origin": {"local": _local()}}])
    assert fleet.projects_derived and set(fleet.projects) == {"first-project"}
    assert fleet.projects["first-project"].git == GitProject("first-project", local=_local())


def test_the_validator_labels_a_kept_git_project_derived_and_a_declared_one_not(tmp_path):
    from claudlobby.validator import validate

    fleet = _declared(tmp_path, {"projects": {"shop": {"title": "Shop", "repos": ["bad repo"]}}},
                      [{"name": "first-project", "origin": {"local": _local()}}])
    paths = Paths(root=tmp_path / "data", fleet_dir=tmp_path / "data", package=git_package(tmp_path / "data"))
    errors = validate(fleet, paths).errors
    assert any(e.startswith("project 'shop'") and "whitespace" in e for e in errors)
    assert not [e for e in errors if "repos is empty" in e]
    fleet.projects["first-project"].title = "a|b"
    errors = validate(fleet, paths).errors
    assert any(e.startswith("derived project 'first-project'") for e in errors)


def test_the_registry_label_names_the_team_projects_list_only_when_some_are_kept(tmp_path):
    from claudlobby.config import declared_project_source

    pure = _declared(tmp_path, _SHOP)
    assert declared_project_source(pure.projects) == "projects.yaml"
    mixed = _declared(tmp_path, _SHOP, [{"name": "first-project", "origin": {"local": _local()}}])
    assert declared_project_source(mixed.projects) == "projects.yaml and the team's projects list"
    attached = _declared(tmp_path, {"projects": {"first-project": {"title": "F", "validation": {"tier": "preview"}}}},
                         [{"name": "first-project", "origin": {"local": _local()}}])
    assert declared_project_source(attached.projects) == "projects.yaml"
