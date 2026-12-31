"""An update puts one list ``connectors:`` into a team's settings file: by itself where no bot gets anything else, and after
one yes where one would (#2156)."""

from contextlib import contextmanager
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import config_install as install, config_staging, connector_conversion as conversion, git_update as updater
from claudlobby import github_computer
from claudlobby import update_operation
from claudlobby.active_config import publish_current_config, snapshot_from_plan
from claudlobby.commands import connector_keys
from claudlobby.config_plan import ConfigInputChanged, ConfigPlanBuilder, PlanError
from claudlobby.config_staging import render_git_configuration
from claudlobby.connector_lists import rewritten
from claudlobby.git_update import EditsPending, UpdateError, read_update
from claudlobby.plain_words import visible
from claudlobby.published_state import changed_teams
from tests.no_team_start import _commit, _run
from tests.prepared_computer import put_back, saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import _config, _in_use
from tests.test_config_install import _file, _publication_store
from tests.test_config_staging import _write, staging_case  # noqa: F401 — a computer whose teams render for real
from tests.test_git_update import update  # noqa: F401 — real managed checkout and dependency lock
from tests.test_local_files import _Earlier
from tests.test_update_changed_file import _Cut, _closed, _running, _view
from tests.test_update_later_version import _stages_end_as_processes, _update
from tests.test_update_operation import _reads_the_levels, _recorded_source

TEAM = "    # What the whole team works with\n    mcp:\n      - posthog  # numbers\n      - gws: {instances: [work, home]}\n"
BOT = "      integrations: [linear, posthog, style]\n"


@pytest.fixture
def case(staging_case):  # noqa: F811
    """One team with the two lists, on a version that converts them."""
    _write(staging_case.package.installation.source / "claudlobby/connector_conversion.py", "")
    return _with(staging_case)


def _with(case, team=TEAM, bot=BOT):
    path = case.paths.fleet_yaml
    text = path.read_text().replace("    channels: []\n", "    channels: []\n" + team)
    path.write_text(text.replace("      skills: [stage-skill]\n", "      skills: [stage-skill]\n" + bot))
    _write(path.parent / "library/integrations/style.md", "# Style\nWrite short sentences.\n")
    return case


def _store(case):
    return SimpleNamespace(root=case.root, installation=case.package.installation, save=lambda _record: None)


def _files(case, record=None, *paths):
    return conversion.rewritten_files(_store(case), {} if record is None else record, case.package, [case.paths, *paths])


def _said(record, root, errors=None):
    """What status says of the settings files after a finished update."""
    return updater.status_view({**record, "phase": "done", "health_errors": errors or {}, "maintenance": False,
                                "config_committed": True,
                                "stage_error": None, "data_root": str(root), "target": "a" * 40, "request_id": "r",
                                "job_outcome": {"result": "finished"}})["finished"]["message"]


def _asks(monkeypatch, answer, meanwhile=lambda: None):
    """The person's terminal, or none for an ``answer`` of None. Several answers come one a question. Returns what was shown
    and how often it asked. Every question has to end by itself, and two of them fit into one stage."""
    shown = SimpleNamespace(lines=[], asked=0)

    @contextmanager
    def terminal():
        if answer is None:
            raise connector_keys.NoTerminal("invalid_argument", "no terminal")

        def ask(_prompt, within):
            assert 2 * within < updater._STAGE_TIMEOUT
            shown.asked += 1
            meanwhile()
            return answer if isinstance(answer, str) else answer[shown.asked - 1]
        yield SimpleNamespace(say=lambda *lines: shown.lines.extend(lines), ask=ask)
    monkeypatch.setattr(connector_keys, "open_terminal", terminal)
    return shown


def _published(case, *others, **options):
    plan = render_git_configuration([case.paths, *others], revision=case.package.source_revision, **options)
    return plan, {path: value for path, value in conversion._made(SimpleNamespace(
        changes={change.target: change for change in plan.changes},
        contents={path.name: path.read_bytes() for path in (plan.directory / "files").iterdir()})).items()}


def test_every_file_of_every_bot_is_as_before_and_nobody_is_asked(case, monkeypatch, tmp_path):
    asked, path = _asks(monkeypatch, "no"), case.paths.fleet_yaml
    record, old = {"needs_yes": True, "lists_kept": {"x": "y"}}, path.read_bytes()  # Of a run of this update that was cut off.
    saved = []  # In the saved record too: what closes a refused update reads it there.
    store = SimpleNamespace(**{**vars(_store(case)), "save": lambda kept: saved.append(dict(kept))})
    files = conversion.rewritten_files(store, record, case.package, [case.paths])
    assert saved and not any("needs_yes" in kept for kept in saved)
    new = old.replace(b"    mcp:\n", b"    connectors:\n").replace(
        b"integrations: [linear, posthog, style]", b"connectors: [{linear: {server: false}}, posthog, style]")
    assert files == {path: (old, new)} and record == {} and asked.asked == 0
    before, was = _published(case)
    now = {}
    (case.root / "state/update-work/render").rename(tmp_path / "before")
    plan, now = _published(case, rewritten=files)
    # Bots, timers, units and host files: the same but for the fingerprint of the settings file that they were made from.
    old_digest, new_digest = (next(change.after["sha256"] for change in plan.changes if change.target == str(path)),
                              before.effects["fleet_sources"]["primary"]["fleet"]["sha256"])[::-1]
    assert now.pop(str(path)) == ("file", path.stat().st_mode & 0o777, new)
    assert {target: (kind, mode, content.replace(old_digest.encode(), new_digest.encode()))
            for target, (kind, mode, content) in was.items()} == now
    assert any(target.endswith("primary-manager/CLAUDE.md") for target in now) and any(
        b"gws-home" in content for _, _, content in now.values())
    # The committed configuration has the new text, and the file stays the person's: no update owns or removes it.
    committed = snapshot_from_plan(plan, case.package.installation, plan.revision)
    assert committed["fleets"]["primary"]["fleet"] == new.decode()
    assert str(path) not in {row["target"] for row in committed["owned_outputs"]}


def test_a_rewritten_file_is_no_generated_file_for_the_next_software_update(case, tmp_path):
    """That one compares the settings with what is published, and has nothing to rewrite any more."""
    files = _files(case)
    outputs = _published(case, rewritten=files)[0].effects["settings_proof"]["outputs"]
    (case.root / "state/update-work/render").rename(tmp_path / "rewritten")
    case.paths.fleet_yaml.write_bytes(files[case.paths.fleet_yaml][1])
    assert outputs is not None and _published(case)[0].effects["settings_proof"]["outputs"] == outputs


@pytest.mark.parametrize("own", [
    {"mission_edit": {"kind": kind}} for kind in (None, "projects", "settings", "bot", "off")] + [
    {"addition_scope": {"manifests": {}}}, {"initialization_scope": {}, "conversion_scope": {"selection": "x"}},
    {"update_intent": "settings"}])
def test_an_update_with_a_persons_own_change_rewrites_nothing(case, own):
    assert _files(case) and _files(case, dict(own)) == {}


def test_the_update_that_brings_this_rewrites_nothing(case):
    (case.package.installation.source / "claudlobby/connector_conversion.py").unlink()
    assert _files(case) == {}


def _link(case):
    path = case.paths.fleet_yaml
    path.rename(path.with_name("elsewhere.yaml"))
    path.symlink_to("elsewhere.yaml")


def _odd(case):
    path = case.paths.fleet_yaml
    path.write_text(path.read_text().replace("- posthog  # numbers", "- posthog:\n        linear:"))


@pytest.mark.parametrize(("change", "why"), [
    (_link, "it is a link to another file"),
    (lambda case: case.paths.fleet_yaml.parent.chmod(0o555), "nothing can be put beside it (Permission denied)"),
    (_odd, "line 18 has an entry that `connectors:` has no form for"),
])
def test_a_file_that_has_to_stay_holds_nothing_up_and_is_told(case, change, why):
    change(case)
    record, path = {}, case.paths.fleet_yaml
    try:
        assert _files(case, record) == {}
    finally:
        path.parent.chmod(0o755)
    assert record == {"lists_kept": {str(path): why}}
    assert _said(record, case.root) == (
        f"<data root>/fleet.yaml keeps its two lists, `mcp:` and `integrations:`: {why}. Both forms are read.")


def test_a_file_outside_the_installation_stays(case, tmp_path):
    from tests.test_config_staging import _fleet
    outside = _fleet(case.root, tmp_path / "shared/other", "other", case.package)
    outside.fleet_yaml.write_text(outside.fleet_yaml.read_text().replace("    channels: []\n", "    channels: []\n" + TEAM))
    record, why = {}, "it lies outside this installation, where another computer may read it too"
    assert list(_files(case, record, outside)) == [case.paths.fleet_yaml]
    assert record["lists_kept"] == {str(outside.fleet_yaml): why}
    (case.root / "linked").symlink_to(outside.fleet_yaml.parent)
    assert conversion._stays(case.root / "linked/fleet.yaml", case.root) == why


def test_all_teams_are_compared_at_once_and_asked_about_once(case, monkeypatch):
    """The number of teams doesn't make the look longer: a computer can be slow, and a step has its time limit."""
    from tests.test_config_staging import _fleet
    other = _with(SimpleNamespace(paths=_fleet(case.root, case.root / "local/other", "other", case.package)),
                  team="", bot="      integrations: style\n").paths
    yes, real, renders = _asks(monkeypatch, "yes"), conversion._render_configuration, []
    monkeypatch.setattr(conversion, "_render_configuration", lambda *args, **options: renders.append(1) or real(*args, **options))
    assert list(_files(case, None, other)) == [case.paths.fleet_yaml, other.fleet_yaml]
    shown = "\n".join(yes.lines)
    assert len(renders) == 4 and yes.asked == 1  # Two for the question, and two after the yes.
    assert "\nfleet.yaml\n" in shown and "\nlocal/other/fleet.yaml\n" in shown
    assert "other-worker/CLAUDE.md" in shown and "primary-worker" not in shown


def _put_in_use(case, *others):
    """The teams as they are now are what is published, and the record of a ``claudlobby update`` after it."""
    installation, path = case.package.installation, case.paths.fleet_yaml
    # A server whose copy isn't there can't be compared, and such a computer takes no ``claudlobby update``.
    path.write_text(path.read_text().replace(TEAM, "").replace(", posthog", ""))
    plan, made = _published(case, *others)
    for path, (_, mode, content) in made.items():
        if path.endswith("/access.json"):  # Who may write to a bot is taken from here.
            _write(Path(path), content.decode()).chmod(mode)
    _write(case.root / "state/host-uid", "host_" + "1" * 32 + "\n").chmod(0o600)
    fleets = {name: {"fleet_uid": f"fleet_{number:032}", "manager": f"{name}-manager", "manager_uid": f"actor_{number:032}",
                     "bots": {f"{name}-manager": f"actor_{number:032}", f"{name}-worker": f"actor_{number + 5:032}"}}
              for number, name in enumerate(plan.fleets)}
    current = snapshot_from_plan(
        plan, installation, plan.revision, identities={"schema": 1, "host_uid": "host_" + "1" * 32, "fleets": fleets},
        supervision={"manager": "Linux", "domain": "", "directory": str(case.root.parent / "units")})
    publish_current_config(current, installation=installation, expected_previous=None)
    return {"update_intent": "software", "publication_basis": {
        "publication": current["fingerprint"], "revision": current["revision"], "settings": plan.effects["settings_proof"],
        "restart_notice": plan.effects["restart_notice"], "local_files": plan.effects["local_files"]}}


@pytest.mark.parametrize("would_change", ["what is published", "an edit that waits"])
def test_claudlobby_update_compares_what_is_published_and_writes_no_file(case, monkeypatch, would_change):
    """One team that would change holds the whole computer, whatever the other's lists are. An edit neither counts nor is lost."""
    from tests.test_config_staging import _fleet
    lists = ["      integrations: style\n", "      integrations: [style]\n"]
    if would_change == "an edit that waits":
        lists.reverse()
    other = _with(SimpleNamespace(paths=_fleet(case.root, case.root / "local/other", "other", case.package)),
                  team="", bot=lists[0]).paths
    record = _put_in_use(case, other)
    other.fleet_yaml.write_text(other.fleet_yaml.read_text().replace(*lists))
    files, asked = {path: path.read_bytes() for path in (case.paths.fleet_yaml, other.fleet_yaml)}, _asks(monkeypatch, "yes")
    if would_change == "what is published":
        with pytest.raises(UpdateError) as caught:
            _files(case, record, other)
        assert str(caught.value) == (
            "one list, `connectors:`, in fleet.yaml and local/other/fleet.yaml would change CLAUDE.md for other/other-worker. "
            "To see it and answer, run claudlobby host update apply in a terminal on this computer. "
            "Edits that are not published yet go in before it, with claudlobby config apply. "
            "Until you say yes there, this computer stays on its version and gets no later updates, security fixes included.")
        assert record["needs_yes"] is True
    else:
        assert _files(case, record, other) == {} and "needs_yes" not in record
        # The other file's edit waits, so nothing is said of its lists.
        assert _said(record, case.root) == (
            "<data root>/fleet.yaml keeps its two lists, `mcp:` and `integrations:`. Both forms are read.")
    assert asked.asked == 0 and {path: path.read_bytes() for path in files} == files
    with pytest.raises(PlanError, match="software updates cannot write declarations"):
        _published(case, published_review=record["publication_basis"], rewritten={case.paths.fleet_yaml: (b"", b"")})


@pytest.mark.parametrize("by_now", ["gone", "a folder"])
def test_claudlobby_update_goes_on_where_a_compared_file_cannot_be_read_any_more(case, monkeypatch, by_now):
    """That is an edit that waits as well, so nothing is said of the file's lists."""
    record, path, compare = _put_in_use(case), case.paths.fleet_yaml, conversion._both

    def both(*args):
        seen = compare(*args)
        path.unlink()
        if by_now == "a folder":
            path.mkdir()
        return seen

    monkeypatch.setattr(conversion, "_both", both)
    assert _files(case, record) == {} and not {"lists_kept", "needs_yes"} & record.keys()


@pytest.mark.parametrize("named", [True, False])
def test_claudlobby_update_speaks_of_a_changed_file_before_the_lists(case, named):
    """One that would refuse the version anyway. The lists alone would need a yes here. Where the last update kept no list
    of these files, nobody can say which one changed, and only a person can go on."""
    path = case.paths.fleet_yaml
    path.write_text(path.read_text().replace(BOT, "      integrations: style\n"))
    record = _put_in_use(case)
    (Path.home() / ".gitconfig").write_text("[user]\n    name = Example\n")
    if not named:
        del record["publication_basis"]["local_files"]
    way = r"config apply.*\.gitconfig" if named else "run claudlobby host update apply"
    with pytest.raises(ConfigInputChanged, match=way) as caught:
        _files(case, record)
    assert caught.value.needs_yes is not named and "one list" not in str(caught.value)


def test_teams_that_cannot_be_rendered_as_they_are_say_so_themselves(case):
    path = case.paths.fleet_yaml
    path.write_text(path.read_text().replace("expertise: [stage-role]", "expertise: [nowhere]"))
    record = {}
    assert _files(case, record) == {} and record == {}


def test_a_comparison_that_cannot_be_made_changes_nothing(case, monkeypatch):
    real = conversion._render_configuration

    def render(*args, **options):
        if options["as_it_was"]:
            return real(*args, **options)
        raise PlanError("bot primary-worker:\n  something is wrong")
    monkeypatch.setattr(conversion, "_render_configuration", render)
    record = {}
    with pytest.raises(UpdateError) as caught:
        _files(case, record)
    assert str(caught.value) == (
        "nobody can tell whether one list, `connectors:`, in fleet.yaml changes something for a bot. Until that can be told, "
        "this computer stays on its version and gets no later updates, security fixes included. The reason: "
        "bot primary-worker: something is wrong")
    assert record == {}


def test_a_change_for_a_bot_is_shown_whole_and_asked_once(staging_case, monkeypatch):  # noqa: F811
    # The old reader took one word for its letters, so this bot never had the guide.
    _write(staging_case.package.installation.source / "claudlobby/connector_conversion.py", "")
    case = _with(staging_case, team="", bot="      integrations: style\n")
    record, yes = {}, _asks(monkeypatch, "yes")
    path, old = case.paths.fleet_yaml, case.paths.fleet_yaml.read_bytes()
    files = _files(case, record)
    assert files == {path: (old, old.replace(b"integrations: style", b"connectors: [style]"))}
    shown = "\n".join(yes.lines)
    assert "  -       integrations: style\n  +       connectors: [style]" in shown
    assert "runtime/bots/primary-worker/CLAUDE.md" in shown and "  + Write short sentences." in shown
    assert "primary-manager" not in shown and "composed.json" not in shown
    assert _files(case, record) == files and yes.asked == 1  # The same update prepares again after a download.
    path.write_text(path.read_text() + "# edited\n")
    _files(case, record)
    assert yes.asked == 1  # What it changes is the same.
    path.write_text(path.read_text().replace("      skills: [stage-skill]\n      integrations: style",
                                             "      skills: [stage-skill]\n      integrations: linear"))
    _files(case, record)
    assert yes.asked == 2 and record["settings_yes"]
    path.write_text(path.read_text().replace("integrations: linear", "integrations: [linear]"))
    assert _files(case, record) and yes.asked == 2 and "settings_yes" not in record  # Nothing changes any more.


def test_what_changes_while_a_person_reads_is_shown_too(staging_case, monkeypatch):  # noqa: F811
    _write(staging_case.package.installation.source / "claudlobby/connector_conversion.py", "")
    case = _with(staging_case, team="", bot="      integrations: style\n")
    guide = case.paths.fleet_yaml.parent / "library/integrations/style.md"
    yes = _asks(monkeypatch, "yes", lambda: _write(guide, "# Style\nNever\x1b[2K apologise.\n"))
    assert _files(case) and yes.asked == 2
    assert [line for line in yes.lines if "Write short" in line or "apologise" in line] == [
        "  + Write short sentences.", f"  + {visible('Never' + chr(27) + '[2K apologise.')}"]
    assert chr(27) not in "".join(yes.lines)


@pytest.mark.parametrize(("answer", "said"), [
    (None, "it puts one list, `connectors:`, into fleet.yaml, and that changes something for a bot. To see every change and "
           "answer, run claudlobby host update apply in a terminal on this computer. Until you say yes there, this computer "
           "stays on its version and gets no later updates, security fixes included."),
    ("", "you didn't say yes to what it changes in fleet.yaml. Until you do, this computer stays on its version and gets no "
         "later updates, security fixes included. claudlobby host update apply shows the changes again and asks."),
])
def test_without_a_yes_the_update_says_what_that_means(staging_case, monkeypatch, answer, said):  # noqa: F811
    _write(staging_case.package.installation.source / "claudlobby/connector_conversion.py", "")
    case, record = _with(staging_case, team="", bot="      integrations: style\n"), {}
    _asks(monkeypatch, answer)
    before = case.paths.fleet_yaml.read_bytes()
    with pytest.raises(UpdateError) as caught:
        _files(case, record)
    assert str(caught.value) == said and record == {"needs_yes": True}
    assert case.paths.fleet_yaml.read_bytes() == before


def test_both_renders_have_to_see_the_same_other_files(case, monkeypatch):
    """A file that is saved between the two is no change of the bots, so both are made again. One that a single render
    reads is no reason to."""
    asked, real, seen = _asks(monkeypatch, "no"), conversion._render_configuration, []
    role = case.root / "library/expertise/stage-role.md"

    def render(*args, **options):
        seen.append(options["as_it_was"])
        if len(seen) == 2:
            role.write_text("# Stage role\nRead the task twice.\n")
        builder = real(*args, **options)
        if not options["as_it_was"]:
            builder.input(_write(case.root / "read-with-the-new-list-alone", "x"))
        return builder
    monkeypatch.setattr(conversion, "_render_configuration", render)
    assert _files(case) and seen == [True, False] * 2 and asked.asked == 0


# The writing. The settings file goes through the same journal as every other file of an update.

OLD, NEW, EDITED = b"mcp: [posthog]\n", b"connectors: [posthog]\n", b"mcp: [posthog, gws]\n"


@pytest.fixture
def writing(update):  # noqa: F811
    installation, revision, _, _ = update
    root = installation.data_root
    settings = _file(root / "local/acme/fleet.yaml", OLD, 0o640)
    instructions = _file(root / "local/acme/runtime/ada/CLAUDE.md", b"old instructions\n")
    builder = ConfigPlanBuilder(root, ("acme",), effects={"rewritten": [str(settings)]})
    original, _ = builder.input_snapshot(settings)
    builder.edit_declaration(settings, original, NEW)
    builder.file(instructions, b"new instructions\n")
    return SimpleNamespace(plan=builder.freeze(revision), installation=installation, settings=settings,
                           instructions=instructions)


def _apply(case):
    with _publication_store(case.plan, case.installation) as store:
        install.prepare_publication(case.plan, store)
        assert install.apply_publication(case.plan, store) == "applied"
        return next(row for row in store.load()["publication"]["rows"] if row.get("rewritten"))


def test_the_record_of_the_run_cannot_name_other_files_as_rewritten(writing):
    """Such a file is left to whoever saved it, so the update looks at it with other eyes."""
    with _publication_store(writing.plan, writing.installation) as store:
        install.prepare_publication(writing.plan, store)
        record = store.load()
        for row in record["publication"]["rows"]:
            row["rewritten"] = row["target"] == str(writing.instructions)
        store.save(record)
        with pytest.raises(install.ConfigInstallError, match="which paths are rewritten"):
            install.apply_publication(writing.plan, store)


def _beside(case):
    return {path.name: path.read_bytes() for path in case.settings.parent.iterdir()
            if path.is_file() and path != case.settings}


def test_the_old_file_itself_stays_beside_the_new_one(writing):
    before = writing.settings.stat()
    row = _apply(writing)
    kept = writing.settings.with_name("fleet.yaml.before-connectors")
    assert row["kept"] == str(kept) and _beside(writing) == {kept.name: OLD}
    assert (kept.stat().st_ino, kept.stat().st_mode, kept.stat().st_mtime_ns) == (
        before.st_ino, before.st_mode, before.st_mtime_ns)
    assert writing.settings.read_bytes() == NEW and writing.settings.stat().st_mode == before.st_mode
    assert writing.instructions.read_bytes() == b"new instructions\n"


def test_where_the_old_file_is_stands_at_the_end_as_long_as_it_is_there(writing, monkeypatch):
    root = writing.installation.data_root
    record = {"publication": {"rows": [_apply(writing)]}, "request_id": "r", "phase": "done", "config_committed": True,
              "data_root": str(root), "health_errors": {"ada": "is down"}}
    said = ("<data root>/local/acme/fleet.yaml has one list now, `connectors:`, in place of `mcp:` and `integrations:`. "
            "Nothing changed for a bot.")
    where = " The file from before is beside it: fleet.yaml.before-connectors."
    assert _said(record, root) == said + where
    monkeypatch.setattr(updater, "read_update", lambda _installation: record)
    monkeypatch.setattr(updater, "_why_it_ended", lambda *_args: {"message": "ada is down.", "next": "NEXT"})
    frame = {"state": "unhealthy", "next": "continue", "request_id": "r"}
    assert updater._last_words(None, frame, None) == (f"ada is down. {said}{where}\nTo go on: NEXT", 6)
    record.update(health_errors={}, maintenance=False, stage_error=None, target="a" * 40)
    words, code = updater._last_words(None, {**frame, "state": "healthy", "next": None}, None)
    assert words.endswith(f"is running. {said}{where}") and code == 0
    writing.settings.with_name("fleet.yaml.before-connectors").unlink()
    assert _said(record, root) == said


def test_a_taken_name_is_never_overwritten_and_stops_nothing(writing):
    taken = {"fleet.yaml.before-connectors": b"an earlier one\n", "fleet.yaml.before-connectors-2": b"another\n"}
    for name, content in taken.items():
        _file(writing.settings.with_name(name), content)
    row = _apply(writing)
    assert Path(row["kept"]).name == "fleet.yaml.before-connectors-3"
    assert _beside(writing) == {**taken, "fleet.yaml.before-connectors-3": OLD}


def test_a_run_cut_off_anywhere_leaves_one_whole_file_and_the_next_goes_on(writing, monkeypatch):
    """Every save, every link and every replacement is the last thing a run did, one after the other."""
    left, real = [0], {name: getattr(install, name) for name in ("_save", "_replace")} | {"link": install.os.link}

    def cut(name):
        def step(*args, **options):
            result = real[name](*args, **options)
            left[0] -= 1
            if left[0] == 0:
                raise _Cut(name)
            return result
        return step
    runs = 0
    while True:
        runs, left[0] = runs + 1, runs + 1
        with monkeypatch.context() as patch, _publication_store(writing.plan, writing.installation) as store:
            for name in ("_save", "_replace"):
                patch.setattr(install, name, cut(name))
            patch.setattr(install.os, "link", cut("link"))
            try:
                install.prepare_publication(writing.plan, store)
                install.apply_publication(writing.plan, store)
            except _Cut:
                assert writing.settings.read_bytes() in (OLD, NEW)
                assert writing.settings.read_bytes() == OLD or OLD in _beside(writing).values()
        if left[0] > 0:
            break
        assert _apply(writing)["status"] == "applied"
        assert writing.settings.read_bytes() == NEW and _beside(writing) == {"fleet.yaml.before-connectors": OLD}
        _again(writing)
    assert runs > 8


def _again(case):
    """The same update once more, from the files as they were."""
    case.settings.unlink()
    case.settings.with_name("fleet.yaml.before-connectors").rename(case.settings)
    case.instructions.write_bytes(b"old instructions\n")
    with _publication_store(case.plan, case.installation) as store:
        record = store.load()
        record.pop("publication")
        store.save(record)
        updater.shutil.rmtree(store.work / "publication")


SAVED = ("<data root>/local/acme/fleet.yaml was saved while the update was at work, and it stays as it was saved. That isn't "
         "in effect yet: the bots run with {}. claudlobby config apply shows it and asks.")


@pytest.mark.parametrize("by", ["itself", "another file"])
@pytest.mark.parametrize("when", ["before", "link", "linked", "replace"])
def test_a_file_that_a_person_saves_meanwhile_stays_theirs(writing, monkeypatch, when, by):
    """Whenever the save comes, the file has it afterwards, and no bot waits for that."""
    saves, link, replace = [], install.os.link, install._replace

    def save(now):
        if now == when and not saves:
            saves.append(now)
            if by == "itself":
                writing.settings.write_bytes(EDITED)
            else:
                _file(writing.settings.with_name("draft"), EDITED, 0o600).rename(writing.settings)

    def linking(*args, **options):
        save("link")
        link(*args, **options)
        save("linked")

    def replacing(source, target):
        if target == writing.settings:
            save("replace")
        replace(source, target)
    monkeypatch.setattr(install.os, "link", linking)
    monkeypatch.setattr(install, "_replace", replacing)
    with _publication_store(writing.plan, writing.installation) as store:
        install.prepare_publication(writing.plan, store)
        save("before")
        assert install.apply_publication(writing.plan, store) == "applied"
        record = store.load()
    assert saves and writing.instructions.read_bytes() == b"new instructions\n"
    if (when, by) == ("replace", "another file"):
        # The one moment that nothing can see: another file takes the name between the comparison and the replacement.
        assert (writing.settings.read_bytes(), _beside(writing)) == (NEW, {"fleet.yaml.before-connectors": OLD})
        return
    assert writing.settings.read_bytes() == EDITED
    assert _beside(writing) == ({"fleet.yaml.before-connectors": OLD} if (when, by) == ("linked", "another file") else {})
    root = writing.installation.data_root
    assert _said(record, root) == SAVED.format("what the file said before")
    assert _said({**record, "settings_yes": "x"}, root) == SAVED.format("what you said yes to")


@pytest.mark.parametrize("cut", [False, True])
def test_the_old_file_may_be_taken_away_at_once(writing, monkeypatch, cut):
    replace = install._replace

    def replacing(source, target):
        replace(source, target)
        if target == writing.settings:
            target.with_name("fleet.yaml.before-connectors").unlink()
            if cut:
                raise _Cut("replaced")
    with monkeypatch.context() as patch:
        patch.setattr(install, "_replace", replacing)
        if cut:
            with pytest.raises(_Cut):
                _apply(writing)
        assert _apply(writing)["status"] == "applied" and writing.settings.read_bytes() == NEW and not _beside(writing)


def test_a_save_and_a_cut_together_lose_nothing(writing, monkeypatch):
    """Saved in the last instant, and the run was cut off before it saw that."""
    replace = install._replace

    def replacing(source, target):
        if target != writing.settings:
            return replace(source, target)
        writing.settings.write_bytes(EDITED)
        replace(source, target)
        raise _Cut("replaced")
    with monkeypatch.context() as patch, _publication_store(writing.plan, writing.installation) as store:
        patch.setattr(install, "_replace", replacing)
        install.prepare_publication(writing.plan, store)
        with pytest.raises(_Cut):
            install.apply_publication(writing.plan, store)
    assert (writing.settings.read_bytes(), _beside(writing)) == (NEW, {"fleet.yaml.before-connectors": EDITED})
    assert _apply(writing)["status"] == "left"
    assert (writing.settings.read_bytes(), _beside(writing)) == (EDITED, {})


@pytest.mark.parametrize(("name", "why"), [
    *((name, OSError(28, "No space left on device")) for name in ("link", "replace", "mkdtemp", "_materialize")),
    ("_materialize", install.ConfigInstallError("No space left on device"))])
def test_a_disk_that_refuses_holds_no_bot_back(writing, monkeypatch, name, why):
    owner = {"mkdtemp": install.tempfile, "_materialize": install}.get(name, install.os)
    real = getattr(owner, name)

    def refuse(*args, **options):
        if (any(str(part).startswith(str(writing.settings)) for part in args)
                or str(options.get("dir")) == str(writing.settings.parent)
                or name == "_materialize" and args[0].parent.parent == writing.settings.parent):
            raise why
        return real(*args, **options)
    monkeypatch.setattr(owner, name, refuse)
    row = _apply(writing)
    assert (row["status"], row["left"]) == ("left", "No space left on device")
    assert writing.settings.read_bytes() == OLD and _beside(writing) == {}
    assert [path.name for path in writing.settings.parent.iterdir() if path.is_dir()] == ["runtime"]
    assert writing.instructions.read_bytes() == b"new instructions\n"
    record, root = {"publication": {"rows": [row]}}, writing.installation.data_root
    said = ("<data root>/local/acme/fleet.yaml couldn't be replaced (No space left on device), so it keeps its two lists, "
            "`mcp:` and `integrations:`. {} claudlobby config apply puts it in use as it is, and the next update after that tries "
            "again.")
    assert _said(record, root) == said.format("Nothing is different for a bot.")
    # The same when a bot didn't come back, or after a yes.
    agreed = said.format("The bots run with what you said yes to.")
    assert _said({**record, "settings_yes": "x"}, root, {"ada": "is down"}) == agreed


def test_a_refusal_and_a_cut_together_keep_the_old_file(writing, monkeypatch):
    """The disk refused, the second name was taken away again, and the run was cut off before it could say so."""
    replace, save = install._replace, install._save

    def refuse(source, target):
        if target == writing.settings:
            raise OSError(28, "No space left on device")
        replace(source, target)

    def saving(directory, journal):
        if any(row["status"] == "left" for row in journal["rows"]):
            raise _Cut("left")
        save(directory, journal)
    with monkeypatch.context() as patch:
        patch.setattr(install, "_replace", refuse)
        patch.setattr(install, "_save", saving)
        with pytest.raises(_Cut):
            _apply(writing)
    assert (writing.settings.read_bytes(), _beside(writing)) == (OLD, {})
    assert _apply(writing)["status"] == "applied"
    assert (writing.settings.read_bytes(), _beside(writing)) == (NEW, {"fleet.yaml.before-connectors": OLD})


# A whole computer: the team runs, and an ordinary update goes through all its steps.

def _converts(_folder, monkeypatch):
    """A running team, on a version that converts its settings from the next update on. Its file is one from before."""
    case = _in_use(None, monkeypatch)
    path = _settings(case)
    path.write_text(path.read_text().replace("    connectors: [", "    mcp: [", 1))
    head = updater._head(case.installation)
    _file(case.installation.source / "claudlobby/connector_conversion.py", b"# fixture: it is there\n")
    brings = _commit(case.installation, "It converts")
    _run(["git", "-C", case.installation.source, "checkout", "--quiet", head], case.root)
    before = path.read_bytes()
    assert case.update(brings)["phase"] == "done" and path.read_bytes() == before and b" mcp: [" in before
    return case


def _settings(case):
    return Path(_config(case)["fleets"]["web-app"]["manifest"])


def _on_a_computer(monkeypatch, line=None, library=None):
    """That computer, its file and what is in it. ``line`` is written in for the first bot and in use already, with the
    ``library`` files of the team's own, and the computer can take ``claudlobby update``."""
    case = put_back("converts", _converts, monkeypatch)
    path = _settings(case)
    for name, text in (library or {}).items():
        _write(path.parent / "library" / name, text)
    if line:
        _reads_the_levels(monkeypatch)
        text = path.read_text()
        first = next(one for one in text.splitlines() if one.strip().startswith("expertise:"))
        path.write_text(text.replace(first, f"{first[:len(first) - len(first.lstrip())]}{line}\n{first}", 1))
        with monkeypatch.context() as patch:
            patch.setattr(conversion, "rewritten_files", lambda *_args: {})
            assert case.update(case.add_target("With the line"))["phase"] == "done"
        _recorded_source(case, case.root.parent)
    monkeypatch.setattr(updater, "_fetch_prepared_target", lambda _installation, asked: asked)
    return case, path, path.read_bytes()


def _apply_to(case, target):
    """``claudlobby host update apply TARGET``, to its end."""
    updater.apply_or_continue(case.installation, target=target, from_prepared_remote=True)
    assert read_update(case.installation)["require_clean"] is True
    return case.run_job()


def test_an_update_rewrites_the_file_and_says_where_the_old_one_is(monkeypatch, capsys):
    case, path, before = _on_a_computer(monkeypatch, "integrations: [linear]  # tasks")
    # ``claudlobby update`` takes the version and leaves the file.
    case.later = case.add_target("Without the file")
    code, said = _update(case, monkeypatch, capsys)
    assert code == 0 and path.read_bytes() == before and updater._head(case.installation) == case.later
    assert said.endswith("/fleet.yaml keeps its two lists, `mcp:` and `integrations:`. Both forms are read.\n")
    assert _apply_to(case, case.add_target())["phase"] == "done" and _running(case)
    assert path.read_bytes() == rewritten(before, lambda _name: True) != before
    assert path.with_name("fleet.yaml.before-connectors").read_bytes() == before
    assert _config(case)["fleets"]["web-app"]["fleet"] == path.read_text()
    said = updater._settings_files(read_update(case.installation))
    assert said == (
        "<data root>/local/web-app/fleet.yaml has one list now, `connectors:`, in place of `mcp:` and `integrations:`. "
        "Nothing changed for a bot. The file from before is beside it: fleet.yaml.before-connectors.")
    assert f"claudlobby update: {said}\n" in "".join(capsys.readouterr())
    # What the update wrote is what is in use, so it is nobody's edit, and ``claudlobby update`` goes on as well.
    assert changed_teams(_config(case)) == [] and updater._pending_files(_config(case)) == 0
    case.later = case.add_target("The next one")
    assert _update(case, monkeypatch, capsys)[0] == 0 and updater._head(case.installation) == case.later
    assert updater._settings_files(read_update(case.installation)) is None


def test_a_rule_that_the_version_brings_for_every_bot_is_no_question(monkeypatch, capsys):
    """It is the version's own, and no person could judge it. The one list changes nothing for a bot beside it."""
    case, path, before = _on_a_computer(monkeypatch, "integrations: [linear]")
    asked, bots, known = _asks(monkeypatch, "no"), case.root / "local/web-app/runtime/bots", github_computer.deny_rules

    def refused():
        return [set(json.loads(one.read_text())["permissions"]["deny"]) for one in bots.glob("*/.claude/settings.local.json")]

    monkeypatch.setattr(github_computer, "deny_rules", lambda root: (*known(root), "Bash(first)"))
    case.later = case.add_target("With a rule")
    assert not any("Bash(first)" in one for one in refused())
    assert _update(case, monkeypatch, capsys)[0] == 0 and path.read_bytes() == before
    assert refused() and all("Bash(first)" in one for one in refused())
    monkeypatch.setattr(github_computer, "deny_rules", lambda root: (*known(root), "Bash(second)"))
    assert _apply_to(case, case.add_target("With another"))["phase"] == "done" and path.read_bytes() != before
    assert all("Bash(second)" in one and "Bash(first)" not in one for one in refused()) and asked.asked == 0


def test_a_file_saved_while_the_bots_go_down_is_an_edit_that_waits(monkeypatch):
    case, path, before = _on_a_computer(monkeypatch)
    compared, edited = rewritten(before, lambda _name: True), before + b"# saved meanwhile\n"
    real = update_operation.apply_publication

    def saves(*args):
        path.write_bytes(edited)
        return real(*args)
    with monkeypatch.context() as patch:
        patch.setattr(update_operation, "apply_publication", saves)
        assert _apply_to(case, case.add_target())["phase"] == "done" and _running(case)
    assert path.read_bytes() == edited and _config(case)["fleets"]["web-app"]["fleet"] == compared.decode()
    assert "saved while the update was at work" in updater._settings_files(read_update(case.installation))
    assert changed_teams(_config(case)) == ["web-app"]
    stands, later = read_update(case.installation), case.add_target("The next one")
    with pytest.raises(EditsPending, match="claudlobby config apply for edits"):
        updater.apply_or_continue(case.installation, target=later, from_prepared_remote=True)
    assert read_update(case.installation) == stands and _running(case)
    with monkeypatch.context() as patch:  # ``config apply`` puts it in use, as it was saved
        patch.setattr(conversion, "rewritten_files", lambda *_args: {})
        assert case.update(case.add_target("The edit"))["phase"] == "done" and path.read_bytes() == edited
    assert _apply_to(case, case.add_target("The one after"))["phase"] == "done"
    assert path.read_bytes() == compared + b"# saved meanwhile\n" == _config(case)["fleets"]["web-app"]["fleet"].encode()
    assert path.with_name("fleet.yaml.before-connectors").read_bytes() == edited


def test_until_the_question_is_settled_no_command_takes_a_later_version(monkeypatch, capsys):
    """Not after no answer, a no, or a yes that was cut off. With the yes, the update goes through."""
    case, path, before = _on_a_computer(monkeypatch, "integrations: linear")
    stands, config, states = read_update(case.installation), _config(case), dict(case.native.states)
    case.later = case.add_target()

    def nothing_changed():
        assert _config(case) == config and case.native.states == states and path.read_bytes() == before
        assert not path.with_name("fleet.yaml.before-connectors").exists()

    for answer in (None, "no"):
        _asks(monkeypatch, answer)
        with pytest.raises(UpdateError) as caught:
            updater.apply_or_continue(case.installation, target=case.later, from_prepared_remote=True)
        said = str(caught.value)
        assert not isinstance(caught.value, EditsPending) and "security fixes included" in said
        assert "claudlobby host update apply" in said and said in _view(case)["closed"]["message"]
        asked = _asks(monkeypatch, "yes")  # ``claudlobby update`` asks nobody
        code, said = _update(case, monkeypatch, capsys)
        assert code == 6 and asked.asked == 0 and said.startswith(
            f"The update to {case.later} needs your yes: one list, `connectors:`, in local/web-app/fleet.yaml would change ")
        assert "for web-app/" in said and (
            "run claudlobby host update apply in a terminal on this computer. Until you say yes there, this computer stays on its "
            "version and gets no later updates, security fixes included. Nothing was") in said
        _closed(case, stands)
        nothing_changed()
    code, said = _update(case, monkeypatch, capsys, "--json")
    assert (code, json.loads(said)["reason"]) == (6, "needs_yes")
    notes = [json.loads(note.read_text()) for note in (case.root / "state/closed-updates").glob("*.json")]
    assert len(notes) == 5 and all(note["needs_yes"] for note in notes)

    def fails(*_args):
        raise PlanError("something is wrong")

    with monkeypatch.context() as patch:
        patch.setattr(conversion, "_both", fails)
        code, said = _update(case, patch, capsys, "--json")
    assert (code, json.loads(said)["reason"]) == (6, "settings_unknown")
    assert "The reason: something is wrong." in _view(case)["closed"]["message"]
    _closed(case, stands)

    def cut(*_args, **_options):
        raise KeyboardInterrupt

    _asks(monkeypatch, "yes")
    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(updater, "prepare_application_operation", cut)
        updater.apply_or_continue(case.installation, target=case.later, from_prepared_remote=True)
    code, said = _update(case, monkeypatch, capsys, "--json")
    assert (code, json.loads(said)["reason"]) == (7, "another_request")
    nothing_changed()
    _asks(monkeypatch, None)  # The yes is kept.
    assert _apply_to(case, case.later)["phase"] == "done" and path.read_bytes() == rewritten(before, lambda _name: True) != before
    assert "You said yes to what that changed." in updater._settings_files(read_update(case.installation))


def test_a_changed_file_of_the_persons_own_is_refused_before_they_are_asked(monkeypatch):
    """There is one way out of it, ``claudlobby config apply``. Then the question about the lists comes."""
    case, path, before = _on_a_computer(monkeypatch, "integrations: linear")
    stands, git = read_update(case.installation), Path.home() / ".gitconfig"
    git.write_text("[user]\n    name = Example\n")
    asked, case.later = _asks(monkeypatch, "yes"), case.add_target()
    with pytest.raises(UpdateError, match=r"local files changed since publication.*claudlobby config apply.*\.gitconfig"):
        updater.apply_or_continue(case.installation, target=case.later, from_prepared_remote=True)
    _closed(case, stands)
    assert asked.asked == 0 and path.read_bytes() == before
    with monkeypatch.context() as patch:  # ``config apply`` puts it in use
        patch.setattr(conversion, "rewritten_files", lambda *_args: {})
        assert case.update(case.add_target("The Git file"))["phase"] == "done"
    assert _apply_to(case, case.add_target("With both"))["phase"] == "done" and asked.asked == 1
    # What the update rewrote is no changed file for the next one.
    assert path.read_bytes() != before and _apply_to(case, case.add_target("The next one"))["phase"] == "done"
    assert asked.asked == 1


@pytest.mark.parametrize("line", ["integrations: linear", None])
def test_where_nobody_can_say_which_file_changed_that_comes_first(monkeypatch, capsys, line):
    """The last update came from an earlier version, which kept one fingerprint for all of them. Its yes takes the files as
    they are, and what the one list changes for a bot is asked after it."""
    case, path, before = _on_a_computer(monkeypatch, line)
    if not line:
        _reads_the_levels(monkeypatch)
        _recorded_source(case, case.root.parent)
    _Earlier(monkeypatch, account=True)
    _stages_end_as_processes(monkeypatch)
    stands, case.later = read_update(case.installation), case.add_target()
    code, said = _update(case, monkeypatch, capsys, "--json")
    assert (code, json.loads(said)["reason"]) == (6, "needs_yes")
    said = [_view(case)["closed"]["message"]]
    for answer in (None, "no"):
        asked = _asks(monkeypatch, answer)
        with pytest.raises(UpdateError) as caught:
            updater.apply_or_continue(case.installation, target=case.later, from_prepared_remote=True)
        assert asked.asked == (answer is not None) and "one list" not in "".join(asked.lines)
        said.append(str(caught.value))
    for text in said:
        assert "needs your yes" in text and "run claudlobby host update apply" in text and "config apply" not in text
    if line:  # A yes to the files alone changes nothing either. It is kept by the time of the second question.
        kept = []
        _asks(monkeypatch, ("yes", "no"), lambda: kept.append("files_taken" in read_update(case.installation)))
        with pytest.raises(UpdateError, match="needs your yes.*didn't say yes to what it changes in local"):
            updater.apply_or_continue(case.installation, target=case.later, from_prepared_remote=True)
        assert kept == [False, True]
    _closed(case, stands)
    assert path.read_bytes() == before
    asked = _asks(monkeypatch, "Y")
    assert _apply_to(case, case.later)["phase"] == "done" and asked.asked == 1 + bool(line)
    assert path.read_bytes() == rewritten(before, lambda _name: True) != before


def test_a_yes_that_brings_a_bot_the_teams_own_skill_is_enough(monkeypatch):
    """The folder of that skill is new among what the update reads, and nobody changed a file."""
    case, path, before = _on_a_computer(monkeypatch, "integrations: deploy", {
        "integrations/deploy.md": "---\nrequires: {skills: [deploy]}\n---\n# Deploy\nAsk first.\n",
        "skills/deploy/SKILL.md": "---\nname: deploy\ndescription: Deploys\n---\nOne at a time.\n"})
    asked, git, real = _asks(monkeypatch, "yes"), Path.home() / ".gitconfig", config_staging.render_git_configuration

    def saves(*args, **options):
        git.write_text("[user]\n    name = Example\n")
        return real(*args, **options)

    def leads_elsewhere(*args, **options):
        rendered = real(*args, **options)
        rendered.effects["local_files"]["leads"]["the home folder"] = "/home/user"
        return rendered
    for name, changes, named in (("File", saves, r"\.gitconfig"), ("Mount", leads_elsewhere, "the home folder")):
        # One that did change, after the yes, is one all the same.
        with monkeypatch.context() as patch:
            patch.setattr(config_staging, "render_git_configuration", changes)
            with pytest.raises(UpdateError, match="local files changed since publication.*run claudlobby host update apply "
                                                  rf"again\. Changed: \S*{named}\."):
                updater.apply_or_continue(case.installation, target=case.add_target(name), from_prepared_remote=True)
        git.unlink(missing_ok=True)
    skills = case.root / "local/web-app/runtime/bots"
    assert not list(skills.glob("*/.claude/skills/deploy")) and path.read_bytes() == before
    assert _apply_to(case, case.add_target("Again"))["phase"] == "done" and asked.asked == 3
    assert list(skills.glob("*/.claude/skills/deploy/SKILL.md")) and path.read_bytes() != before


def test_a_settings_file_saved_while_the_update_is_prepared_is_refused_before_they_are_asked(monkeypatch):
    """The edits were counted before that."""
    case, path, before = _on_a_computer(monkeypatch, "integrations: linear")
    stands, real = read_update(case.installation), updater._application_stage
    edited = before + b"# saved meanwhile\n"

    def saves(store, stage, **options):
        if stage == "render":
            path.write_bytes(edited)
        return real(store, stage, **options)
    monkeypatch.setattr(updater, "_application_stage", saves)
    asked = _asks(monkeypatch, "yes")
    with pytest.raises(UpdateError, match="pending declarations"):
        updater.apply_or_continue(case.installation, target=case.add_target(), from_prepared_remote=True)
    _closed(case, stands)
    assert asked.asked == 0 and path.read_bytes() == edited


def test_a_changed_input_is_still_the_updates_own_affair(case, monkeypatch):
    def changes(*_args, **_options):
        raise ConfigInputChanged("input changed during rendering: x")
    monkeypatch.setattr(conversion, "_render_configuration", changes)
    with pytest.raises(ConfigInputChanged):
        _files(case)
