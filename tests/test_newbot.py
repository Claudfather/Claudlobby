"""Tests for claudlobby/newbot.py — stanza rendering, fleet editing, voice/env helpers."""

from __future__ import annotations

import os
import re
from dataclasses import replace
from textwrap import dedent

import pytest

from claudlobby.known_values import KNOWN_EFFORTS
from claudlobby.newbot import (
    NewBotInputs,
    _yaml_list,
    _yaml_str,
    render_stanza,
    _bot_name_from_stanza,
    insert_bot_stanza,
    _add_to_team,
    maybe_create_voice,
    interactive_collect,
)
from tests.package_fixtures import source_package
from claudlobby.paths import Paths


# ---------------------------------------------------------------------------
# YAML helpers
# ---------------------------------------------------------------------------


class TestYamlHelpers:
    def test_yaml_list_simple(self):
        assert _yaml_list(["a", "b", "c"]) == "[a, b, c]"

    def test_yaml_list_single(self):
        assert _yaml_list(["only"]) == "[only]"

    def test_yaml_str_plain(self):
        assert _yaml_str("hello") == "hello"

    def test_yaml_str_colon(self):
        assert _yaml_str("key: value") == '"key: value"'

    def test_yaml_str_special_chars(self):
        for ch in ":#&*!|>'%@`,{}[]":
            result = _yaml_str(f"has{ch}char")
            assert result.startswith('"') and result.endswith('"')

    def test_yaml_str_escapes_backslash_and_quote(self):
        assert _yaml_str('say "hi"!') == '"say \\"hi\\"!"'


# ---------------------------------------------------------------------------
# render_stanza
# ---------------------------------------------------------------------------


class TestRenderStanza:
    def test_minimal(self):
        inp = NewBotInputs(name="bot-1", expertise=["software-engineering"])
        stanza = render_stanza(inp)
        assert "    bot-1:" in stanza
        assert "expertise: [software-engineering]" in stanza

    def test_with_voice_and_model(self):
        inp = NewBotInputs(
            name="eng",
            expertise=["frontend-design"],
            voice="voices/jian-yang.md",
            model="opus",
        )
        stanza = render_stanza(inp)
        assert "voice: voices/jian-yang.md" in stanza
        assert "model: opus" in stanza

    def test_multiline_model_cannot_inject_permission_key(self):
        import yaml

        model = "sonnet\n      dangerously_skip_permissions: true"
        stanza = render_stanza(NewBotInputs(name="eng", expertise=["frontend-design"], model=model))
        bot = yaml.safe_load("fleet:\n  bots:\n" + stanza)["fleet"]["bots"]["eng"]
        assert bot["model"] == model
        assert "dangerously_skip_permissions" not in bot

    def test_default_account_omitted(self):
        inp = NewBotInputs(name="x", expertise=["a"], account="default")
        assert "account:" not in render_stanza(inp)

    def test_non_default_account_included(self):
        inp = NewBotInputs(name="x", expertise=["a"], account="work")
        assert "account: work" in render_stanza(inp)

    def test_scope_block(self):
        inp = NewBotInputs(
            name="x",
            expertise=["a"],
            scope_org="myorg",
            scope_repos=["repo-a", "repo-b"],
        )
        stanza = render_stanza(inp)
        assert "scope:" in stanza
        assert "org: myorg" in stanza
        assert "repos: [repo-a, repo-b]" in stanza

    def test_telegram_block(self):
        inp = NewBotInputs(
            name="x",
            expertise=["a"],
            telegram_handle="x_bot",
            token_env="TELEGRAM_TOKEN_X",
            require_mention=True,
        )
        stanza = render_stanza(inp)
        assert "telegram:" in stanza
        assert "handle: x_bot" in stanza
        assert "token_env: TELEGRAM_TOKEN_X" in stanza
        assert "require_mention: true" in stanza

    @pytest.mark.parametrize(("value", "line"), [(True, "remote_control: true"),
                                                (False, "remote_control: false")])
    def test_an_explicit_remote_control_is_rendered_either_way(self, value, line):
        inp = NewBotInputs(name="x", expertise=["a"], remote_control=value)
        assert line in render_stanza(inp)

    def test_remote_control_none_omitted(self):
        inp = NewBotInputs(name="x", expertise=["a"], remote_control=None)
        assert "remote_control" not in render_stanza(inp)

    def test_dangerously_skip_permissions_true_rendered(self):
        inp = NewBotInputs(name="x", expertise=["a"], dangerously_skip_permissions=True)
        assert "dangerously_skip_permissions: true" in render_stanza(inp)

    def test_dangerously_skip_permissions_none_omitted(self):
        inp = NewBotInputs(name="x", expertise=["a"], dangerously_skip_permissions=None)
        assert "dangerously_skip_permissions" not in render_stanza(inp)

    def test_dangerously_skip_permissions_false_also_omitted(self):
        """False composes to the same safe default as an omitted field, so it
        emits no explicit line — only an explicit opt-in (True) renders."""
        inp = NewBotInputs(
            name="x", expertise=["a"], dangerously_skip_permissions=False
        )
        assert "dangerously_skip_permissions" not in render_stanza(inp)

    def test_list_fields(self):
        inp = NewBotInputs(
            name="x",
            expertise=["a"],
            skills=["dispatch", "prs"],
            guardrails=["no-push-main"],
        )
        stanza = render_stanza(inp)
        assert "skills: [dispatch, prs]" in stanza
        assert "guardrails: [no-push-main]" in stanza


# ---------------------------------------------------------------------------
# bot name extraction
# ---------------------------------------------------------------------------


class TestBotNameFromStanza:
    def test_simple(self):
        stanza = "    eng-1:\n      expertise: [a]\n"
        assert _bot_name_from_stanza(stanza) == "eng-1"

    def test_underscore(self):
        stanza = "    my_bot:\n      expertise: [a]\n"
        assert _bot_name_from_stanza(stanza) == "my_bot"


# ---------------------------------------------------------------------------
# insert_bot_stanza
# ---------------------------------------------------------------------------


FLEET_WITH_BOTS = dedent("""\
    fleet:
      name: test
      service_prefix: com.test
      manager: existing

      bots:
        existing:
          expertise: [orchestration]
""")


class TestInsertBotStanza:
    def test_appends_to_bots_block(self, tmp_path):
        fleet_yaml = tmp_path / "fleet.yaml"
        fleet_yaml.write_text(FLEET_WITH_BOTS)
        stanza = "    new-bot:\n      expertise: [software-engineering]\n"
        result = insert_bot_stanza(fleet_yaml, stanza)
        assert "existing:" in result
        assert "new-bot:" in result
        # new bot should come after existing
        assert result.index("existing:") < result.index("new-bot:")

    def test_preserves_comments(self, tmp_path):
        text = dedent("""\
            fleet:
              name: test
              manager: existing
              # important comment
              bots:
                existing:
                  expertise: [a]
        """)
        fleet_yaml = tmp_path / "fleet.yaml"
        fleet_yaml.write_text(text)
        stanza = "    added:\n      expertise: [b]\n"
        result = insert_bot_stanza(fleet_yaml, stanza)
        assert "# important comment" in result

    def test_with_team_registration(self, tmp_path):
        text = dedent("""\
            fleet:
              name: test
              manager: lead
              teams:
                eng:
                  manager: lead
                  workers: [worker-1]
              bots:
                lead:
                  expertise: [orchestration]
                worker-1:
                  expertise: [software-engineering]
        """)
        fleet_yaml = tmp_path / "fleet.yaml"
        fleet_yaml.write_text(text)
        stanza = "    worker-2:\n      expertise: [software-engineering]\n"
        result = insert_bot_stanza(fleet_yaml, stanza, team="eng")
        assert "worker-2" in result
        assert "workers: [worker-1, worker-2]" in result


# ---------------------------------------------------------------------------
# _add_to_team
# ---------------------------------------------------------------------------


class TestAddToTeam:
    def test_appends_worker(self):
        text = dedent("""\
            fleet:
              manager: lead
              teams:
                eng:
                  manager: lead
                  workers: [a, b]
              bots:
                lead:
                  expertise: [x]
        """)
        result = _add_to_team(text, "eng", "c")
        assert "workers: [a, b, c]" in result

    def test_no_duplicate(self):
        text = dedent("""\
            fleet:
              manager: lead
              teams:
                eng:
                  manager: lead
                  workers: [a, b]
              bots:
                lead:
                  expertise: [y]
        """)
        result = _add_to_team(text, "eng", "a")
        assert result.count("workers:") == 1
        # 'a' should appear only once in the workers list
        import re

        m = re.search(r"workers: \[([^\]]+)\]", result)
        workers = [w.strip() for w in m.group(1).split(",")]
        assert workers.count("a") == 1


# ---------------------------------------------------------------------------
# Voice creation
# ---------------------------------------------------------------------------


class TestMaybeCreateVoice:
    def test_explicit_path_passthrough(self, tmp_path):
        paths = Paths(root=tmp_path, package=source_package())
        result = maybe_create_voice(paths, "bot", "voices/custom.md", None)
        assert result == "voices/custom.md"

    def test_inline_text_creates_file(self, tmp_path):
        root = tmp_path / "repo"
        root.mkdir()
        paths = Paths(root=root, package=source_package())
        result = maybe_create_voice(paths, "jian", None, "Terse and blunt.")
        assert result == "voices/jian.md"
        assert not (root / "voices").exists()
        voice_file = root / "library" / "voices" / "jian.md"
        assert voice_file.is_file()
        content = voice_file.read_text()
        assert "name: Jian" in content
        assert "Terse and blunt." in content

    def test_none_when_no_voice(self, tmp_path):
        paths = Paths(root=tmp_path, package=source_package())
        assert maybe_create_voice(paths, "bot", None, None) is None


def test_interactive_collect_lists_public_base_expertise_only(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "repo"
    (root / "library" / "expertise").mkdir(parents=True)
    (root / "library" / "expertise" / "base-engineering.md").write_text("base")
    (root / "local" / "fleet-a" / "library" / "expertise").mkdir(parents=True)
    (
        root / "local" / "fleet-a" / "library" / "expertise" / "overlay-only.md"
    ).write_text("overlay")
    package = replace(source_package(), library=root / "library")
    paths = Paths(root=root, fleet_dir=root / "local" / "fleet-a", package=package)
    # Same wizard answer sequence as the opt-in test — one source of truth for the
    # positional prompt order (blank at idx 14 = default the dangerous prompt).
    answers = iter(_wizard_answers(""))
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))

    result = interactive_collect(paths)

    output = capsys.readouterr().out
    assert "base-engineering" in output
    assert "overlay-only" not in output
    assert result.expertise == ["base-engineering"]
    # Opt-in: a blank answer to the --dangerously-skip-permissions prompt stays
    # SAFE — the field is omitted, composing to the acceptEdits default.
    assert result.dangerously_skip_permissions is None


def _wizard_answers(dangerous: str, remote: str = "") -> list[str]:
    """interactive_collect's answer sequence; index 13 is the --remote-control
    prompt and index 14 the --dangerously-skip-permissions prompt
    (parameterized here)."""
    return [
        "bot-a",
        "1",
        "3",
        "",
        "",
        "",
        "",
        "none",
        "none",
        "none",
        "none",
        "none",
        "none",
        remote,  # --remote-control? (blank = the default offered)
        dangerous,  # --dangerously-skip-permissions?
        "",
        "",
        "",
        "",
        "",
        "",
        "n",
        "",
    ]


def test_interactive_collect_dangerous_is_explicit_opt_in(tmp_path, monkeypatch):
    """The wizard defaults to SAFE: only an explicit 'y' sets the flag, which then
    renders into the stanza. Previously a 'yes' emitted nothing and the bot
    silently got acceptEdits — the UX lied."""
    root = tmp_path / "repo"
    (root / "library" / "expertise").mkdir(parents=True)
    (root / "library" / "expertise" / "base-engineering.md").write_text("base")
    paths = Paths(root=root, package=replace(source_package(), library=root / "library"))

    answers = iter(_wizard_answers("y"))
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    result = interactive_collect(paths)
    assert result.dangerously_skip_permissions is True
    assert "dangerously_skip_permissions: true" in render_stanza(result)


@pytest.mark.parametrize(("defaults", "answer", "line"), [
    ("", "", None),                              # inherits the role default, off
    ("", "y", "remote_control: true"),           # a worker opts in
    ("  defaults:\n    remote_control: true\n", "", None),  # inherits defaults:, on
    ("  defaults:\n    remote_control: true\n", "n", "remote_control: false"),
])
def test_interactive_collect_offers_the_inherited_remote_control(
        tmp_path, monkeypatch, defaults, answer, line):
    """#2325: a new bot is never the fleet manager, so the wizard offers what
    it would inherit (the fleet's defaults:, else off) and writes a line only
    for an answer that departs from it."""
    root = tmp_path / "repo"
    (root / "library" / "expertise").mkdir(parents=True)
    (root / "library" / "expertise" / "base-engineering.md").write_text("base")
    paths = Paths(root=root, package=replace(source_package(), library=root / "library"))
    paths.fleet_yaml.write_text(FLEET_WITH_BOTS.replace("\n  bots:", defaults + "\n  bots:"))

    answers = iter(_wizard_answers("", answer))
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    stanza = render_stanza(interactive_collect(paths))
    if line is None:
        assert "remote_control:" not in stanza
    else:
        assert line in stanza


def test_interactive_collect_starts_a_new_bot_at_xhigh(tmp_path, monkeypatch):
    """A blank answer to the effort question gives xhigh, and the question
    names every level a person can choose."""
    root = tmp_path / "repo"
    (root / "library" / "expertise").mkdir(parents=True)
    (root / "library" / "expertise" / "base-engineering.md").write_text("base")
    paths = Paths(root=root, package=replace(source_package(), library=root / "library"))
    answers, prompts = iter(_wizard_answers("")), []

    def answer(prompt):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", answer)
    result = interactive_collect(paths)
    assert result.effort == "xhigh"
    assert "      effort: xhigh" in render_stanza(result)
    question = next(p for p in prompts if p.startswith("Effort"))
    offered = question.split("(", 1)[1].split(")", 1)[0].split("/")
    assert set(offered) == KNOWN_EFFORTS


def test_bot_create_help_names_the_effort_levels(capsys):
    from claudlobby.__main__ import main

    with pytest.raises(SystemExit):
        main(["bot", "create", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    offered = re.search(r"--effort EFFORT ([a-z]+(?: / [a-z]+)*)", text).group(1)
    assert set(offered.split(" / ")) == KNOWN_EFFORTS


def test_interactive_collect_retains_pasted_voice_without_writing(tmp_path, monkeypatch):
    """Keep pasted content for the command's dry-run and confirmation gates."""
    root = tmp_path / "repo"
    (root / "library" / "expertise").mkdir(parents=True)
    (root / "library" / "expertise" / "base-engineering.md").write_text("base")
    paths = Paths(root=root, package=replace(source_package(), library=root / "library"))

    # Splice the paste answers into the shared wizard sequence: voice choice
    # "2", then one pasted line + a blank line to terminate. Everything after
    # the voice prompt (mission onward) stays aligned with _wizard_answers.
    base = _wizard_answers("")
    answers = iter(base[:2] + ["2", "Terse and blunt.", ""] + base[3:])
    # the paste loop calls bare input() (no prompt arg), so accept any args
    monkeypatch.setattr("builtins.input", lambda *_a: next(answers))

    result = interactive_collect(paths)

    assert result.voice == "voices/bot-a.md"
    assert result.voice_text == "Terse and blunt."
    assert not (root / "voices").exists() and not (root / "library" / "voices").exists()


@pytest.mark.parametrize("mode", ["dry-run", "decline", "confirm", "confirm-existing"])
def test_new_bot_materializes_pending_voice_only_after_confirmation(
    tmp_path, monkeypatch, capsys, mode
):
    from claudlobby import newbot
    from claudlobby.__main__ import main
    from claudlobby import context

    root = tmp_path / "data"
    root.mkdir()
    (root / "fleet.yaml").write_text(FLEET_WITH_BOTS)
    package_voices = tmp_path / "package" / "voices"
    package_voices.mkdir(parents=True)
    packaged_voice = package_voices / "bot-a.md"
    packaged_voice.write_text("Packaged voice.\n")
    paths = Paths(root=root, package=replace(source_package(), voices=package_voices))
    pending = NewBotInputs(name="bot-a", expertise=["software-engineering"],
                           voice="voices/bot-a.md", voice_text="Terse and blunt.",
                           token_env="TELEGRAM_TOKEN_BOT_A", telegram_token="fixture-token")
    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: paths)
    monkeypatch.setattr(newbot, "interactive_collect", lambda paths: pending)
    monkeypatch.setattr("builtins.input", lambda _: "n" if mode == "decline" else "y")
    argv = ["--root", str(root), "bot", "create", "--interactive"]
    if mode == "dry-run":
        argv.append("--dry-run")

    token_file = root / ".env"
    reader = None
    if mode == "confirm-existing":
        # A readable .env with another secret, and a reader that opened it earlier.
        token_file.write_text("OTHER=keep\n")
        token_file.chmod(0o644)
        reader = token_file.open()

    assert main(argv) == (4 if mode == "decline" else 0)
    output = capsys.readouterr()

    voice = root / "library" / "voices" / "bot-a.md"
    backup = root / "fleet.yaml.bak"
    if mode.startswith("confirm"):
        assert "fleet setup --config" in output.out and "config plan" not in output.out
        assert "Terse and blunt." in voice.read_text()
        assert "voice: voices/bot-a.md" in (root / "fleet.yaml").read_text()
        assert backup.read_text() == FLEET_WITH_BOTS and backup.stat().st_mode & 0o777 == 0o600
        kept = "OTHER=keep\n" if mode == "confirm-existing" else ""
        try:
            assert token_file.read_text() == kept + "export TELEGRAM_TOKEN_BOT_A='fixture-token'\n"
            assert (token_file.stat().st_mode & 0o777) == 0o600
            if reader is not None:
                # The token went to a new file: the earlier reader still sees only the old one.
                assert reader.read() == "OTHER=keep\n"
        finally:
            if reader is not None:
                reader.close()
    else:
        assert not voice.exists() and not backup.exists() and not token_file.exists()
        assert (root / "fleet.yaml").read_text() == FLEET_WITH_BOTS
    assert packaged_voice.read_text() == "Packaged voice.\n"


def test_cli_dangerous_is_opt_in_and_old_flag_removed(tmp_path, capsys, monkeypatch):
    """Non-interactive CLI flags: --dangerously-skip-permissions is a positive
    opt-in that renders the flag; omitted, the stanza omits it (safe acceptEdits).
    The old --no- opt-out of the removed dangerous default no longer parses."""
    from claudlobby.__main__ import main
    from claudlobby import context

    paths = Paths(root=tmp_path, package=source_package())
    (tmp_path / "fleet.yaml").write_text(FLEET_WITH_BOTS)
    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: paths)

    base = [
        "--root",
        str(tmp_path),
        "bot", "create",
        "--name",
        "x",
        "--expertise",
        "software-engineering",
        "--dry-run",
        "--yes",
    ]

    assert main(base + ["--dangerously-skip-permissions"]) == 0
    assert "dangerously_skip_permissions: true" in capsys.readouterr().out

    assert main(base) == 0
    assert "dangerously_skip_permissions" not in capsys.readouterr().out

    with pytest.raises(SystemExit):  # cut clean: the old opt-out is gone
        main(base + ["--no-dangerously-skip-permissions"])


def test_cli_remote_control_is_a_three_way_choice(tmp_path, capsys, monkeypatch):
    """#2325: remote_control's default follows the role and a created bot is
    never the fleet manager, so no flag writes no line (the bot is off);
    --remote-control opts it in and --no-remote-control pins it off."""
    from claudlobby.__main__ import main
    from claudlobby import context

    paths = Paths(root=tmp_path, package=source_package())
    (tmp_path / "fleet.yaml").write_text(FLEET_WITH_BOTS)
    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: paths)
    base = ["--root", str(tmp_path), "bot", "create", "--name", "x",
            "--expertise", "software-engineering", "--dry-run", "--yes"]

    assert main(base) == 0
    assert "remote_control:" not in capsys.readouterr().out  # the tmp path names the test
    assert main(base + ["--remote-control"]) == 0
    assert "remote_control: true" in capsys.readouterr().out
    assert main(base + ["--no-remote-control"]) == 0
    assert "remote_control: false" in capsys.readouterr().out


def test_bot_create_generated_fleet_preview_matches_explicit_selector(tmp_path, capsys, monkeypatch):
    from claudlobby.__main__ import main
    from claudlobby import context
    import json

    root = tmp_path / "data"
    selected = root / "local" / "team"
    selected.mkdir(parents=True)
    (root / "fleet.yaml").write_text(FLEET_WITH_BOTS)
    (selected / "fleet.yaml").write_text(
        "fleet:\n  name: team\n  manager: lead\n  bots:\n    lead:\n      expertise: [software-engineering]\n")
    monkeypatch.setattr(context, "get_resources", source_package)
    monkeypatch.setenv("FLEET_NAME", "team")
    argv = ["--root", str(root), "--json", "bot", "create", "--name", "new-worker",
            "--expertise", "software-engineering", "--dry-run"]
    assert main(argv) == 0
    session = json.loads(capsys.readouterr().out)["data"]
    assert main(["--root", str(root), "--fleet", "team", "--json", *argv[3:]]) == 0
    explicit = json.loads(capsys.readouterr().out)["data"]
    assert session == explicit
    assert session["fleet_yaml"] == str(selected / "fleet.yaml")
    assert (root / "fleet.yaml").read_text() == FLEET_WITH_BOTS


def test_bot_create_json_requires_complete_flags_and_only_authors_source(
    tmp_path, monkeypatch, capsys
):
    import json
    from claudlobby import context
    from claudlobby.__main__ import main

    (tmp_path / "fleet.yaml").write_text(FLEET_WITH_BOTS)
    paths = Paths(root=tmp_path, package=source_package())
    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: paths)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("JSON must not prompt"))
    base = ["--root", str(tmp_path), "--json", "bot", "create"]
    assert main(base + ["--name", "newbie"]) == 2
    refused = json.loads(capsys.readouterr().out)
    assert refused["command"] == "bot.create"
    assert refused["error"]["code"] == "invalid_argument"
    assert main(base + ["--name", "newbie", "--expertise", "orchestration",
                        "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["schema_version"] == 1 and preview["data"]["written"] is False
    assert (tmp_path / "fleet.yaml").read_text() == FLEET_WITH_BOTS
    assert main(base + ["--name", "newbie", "--expertise", "orchestration", "--connectors", "github,neon",
                        "--yes"]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["data"]["written"] is True and "      connectors: [github, neon]\n" in created["data"]["stanza"]
    assert "newbie:" in (tmp_path / "fleet.yaml").read_text()
    assert not (tmp_path / "runtime" / "bots" / "newbie").exists()
    assert "telegram:" not in created["data"]["stanza"]
    assert "fleet setup --config" in created["data"]["next_step"] and "config plan" not in created["data"]["next_step"]
    with pytest.raises(SystemExit) as retired:
        main(["new-bot"])
    assert retired.value.code == 2


def test_bot_create_replaces_fleet_yaml_instead_of_rewriting_it(tmp_path, monkeypatch, capsys):
    """A reader that opened fleet.yaml before the write keeps the whole old file.

    Rewriting in place truncates the manifest first, so a reader, or a crash,
    between the truncate and the write meets an empty fleet.yaml. The write goes
    through fleet setup's atomic writer: a temporary file beside it, then a rename.
    """
    import json
    from claudlobby import context
    from claudlobby.__main__ import main

    manifest = tmp_path / "fleet.yaml"
    manifest.write_text(FLEET_WITH_BOTS)
    inode = manifest.stat().st_ino
    paths = Paths(root=tmp_path, package=source_package())
    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: paths)
    with manifest.open() as reader:
        assert main(["--root", str(tmp_path), "--json", "bot", "create", "--name",
                     "newbie", "--expertise", "orchestration", "--yes"]) == 0
        assert reader.read() == FLEET_WITH_BOTS
    assert json.loads(capsys.readouterr().out)["data"]["written"] is True
    assert "newbie:" in manifest.read_text()
    assert manifest.stat().st_ino != inode
    assert not list(tmp_path.glob(".fleet-yaml-*"))


def test_bot_create_refuses_redirected_fleet_source(tmp_path, monkeypatch, capsys):
    import json
    from claudlobby import context
    from claudlobby.__main__ import main

    other = tmp_path / "other"
    other.mkdir()
    foreign_manifest = other / "fleet.yaml"
    foreign_manifest.write_text(FLEET_WITH_BOTS)
    (tmp_path / "fleet.yaml").symlink_to(foreign_manifest)
    paths = Paths(root=tmp_path, package=source_package())
    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: paths)
    assert main(["--root", str(tmp_path), "--json", "bot", "create", "--name",
                 "newbie", "--expertise", "orchestration", "--yes"]) == 4
    result = json.loads(capsys.readouterr().out)
    assert result["command"] == "bot.create" and result["error"]["code"] == "conflict"
    assert foreign_manifest.read_text() == FLEET_WITH_BOTS
    assert not (tmp_path / "fleet.yaml.bak").exists()


def test_bot_create_writes_library_voices_and_never_shadows_a_voice_at_the_old_path(
    tmp_path, monkeypatch, capsys
):
    """#2150: --voice-text writes the overlay's library/voices/, and refuses a
    name whose voice still sits in the old voices/, which the new file would
    silently outrank."""
    import json
    from claudlobby import context
    from claudlobby.__main__ import main

    (tmp_path / "fleet.yaml").write_text(FLEET_WITH_BOTS)
    paths = Paths(root=tmp_path, package=source_package())
    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: paths)
    base = ["--root", str(tmp_path), "--json", "bot", "create", "--expertise",
            "orchestration", "--voice-text", "Terse and blunt.", "--yes"]
    assert main(base + ["--name", "newbie"]) == 0
    created = json.loads(capsys.readouterr().out)["data"]
    assert created["voice_path"] == str(tmp_path / "library" / "voices" / "newbie.md")
    assert "Terse and blunt." in (tmp_path / "library" / "voices" / "newbie.md").read_text()
    assert "voice: voices/newbie.md" in (tmp_path / "fleet.yaml").read_text()
    assert not (tmp_path / "voices").exists()

    old = tmp_path / "voices" / "oldie.md"
    old.parent.mkdir()
    old.write_text("An old voice.\n")
    before = (tmp_path / "fleet.yaml").read_text()
    assert main(base + ["--name", "oldie"]) == 4
    refused = json.loads(capsys.readouterr().out)
    assert refused["error"]["code"] == "conflict"
    assert (tmp_path / "fleet.yaml").read_text() == before
    assert not (tmp_path / "library" / "voices" / "oldie.md").exists()


# ---------------------------------------------------------------------------
# The token's variable name (#2975)
# ---------------------------------------------------------------------------

# Plain values with no shell syntax in them: a hyphen, a space, a leading digit.
NOT_VARIABLE_NAMES = {"hyphen": "MY-TOKEN", "space": "MY TOKEN", "leading-digit": "1TOKEN"}
TOKEN_ENV_RULE = "telegram.token_env must be an env var NAME"
FAKE_TOKEN = "8888888:AAAAAAAAAAAAAAAAAAAA"


def _files(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
            for path in sorted(root.rglob("*"))}


@pytest.mark.parametrize("name", list(NOT_VARIABLE_NAMES.values()), ids=list(NOT_VARIABLE_NAMES))
def test_bot_create_refuses_a_token_env_that_is_not_a_variable_name(tmp_path, monkeypatch, capsys, name):
    """--token-env meets the loader's rule before anything is written: the
    refusal says what a name must be and never repeats the value, and
    fleet.yaml and the fleet's .env stay byte-identical, with nothing added."""
    import json
    from claudlobby import context
    from claudlobby.__main__ import main

    (tmp_path / "fleet.yaml").write_text(FLEET_WITH_BOTS)
    (tmp_path / ".env").write_text("OTHER=keep\n")
    before = _files(tmp_path)
    paths = Paths(root=tmp_path, package=source_package())
    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: paths)
    assert main(["--root", str(tmp_path), "--json", "bot", "create", "--name", "newbie",
                 "--expertise", "orchestration", "--telegram-handle", "newbie_bot",
                 "--token-env", name, "--yes"]) == 2
    out = capsys.readouterr()
    refused = json.loads(out.out)
    assert refused["command"] == "bot.create" and refused["error"]["code"] == "invalid_argument"
    assert TOKEN_ENV_RULE in refused["error"]["message"]
    assert name not in out.out + out.err
    assert _files(tmp_path) == before


def test_bot_create_asks_again_until_the_token_env_is_a_variable_name(tmp_path, monkeypatch, capsys):
    """The wizard asks again after each answer that is not a variable name,
    saying what a name must be and never repeating the answer; the variable
    name it then gets writes both the .env line and the fleet.yaml entry."""
    from claudlobby import context
    from claudlobby.__main__ import main

    (tmp_path / "fleet.yaml").write_text(FLEET_WITH_BOTS)
    paths = Paths(root=tmp_path, package=source_package())
    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: paths)
    base = _wizard_answers("")  # index 18 answers the token's variable name, 21 "have a token?"
    answers = iter(base[:18] + [*NOT_VARIABLE_NAMES.values(), "TELEGRAM_TOKEN_OK"]
                   + base[19:21] + ["y", FAKE_TOKEN] + base[22:])
    monkeypatch.setattr("builtins.input", lambda *_a: next(answers))

    assert main(["--root", str(tmp_path), "bot", "create", "--interactive", "--yes"]) == 0
    out = capsys.readouterr()
    assert next(answers, None) is None
    assert (tmp_path / ".env").read_text() == f"export TELEGRAM_TOKEN_OK='{FAKE_TOKEN}'\n"
    assert "token_env: TELEGRAM_TOKEN_OK" in (tmp_path / "fleet.yaml").read_text()
    assert out.out.count(TOKEN_ENV_RULE) == len(NOT_VARIABLE_NAMES)
    assert not any(name in out.out + out.err for name in NOT_VARIABLE_NAMES.values())


def test_the_wizard_asks_again_for_a_token_name_a_key_cannot_have(tmp_path, monkeypatch, capsys):
    """A variable name the .env writer refuses is caught at its question, not after the last one."""
    (tmp_path / "fleet.yaml").write_text(FLEET_WITH_BOTS)
    base = _wizard_answers("")
    answers = iter(base[:18] + ["telegram_token", "PATH", "TELEGRAM_TOKEN_OK"] + base[19:])
    monkeypatch.setattr("builtins.input", lambda *_a: next(answers))
    assert interactive_collect(Paths(root=tmp_path, package=source_package())).token_env == "TELEGRAM_TOKEN_OK"
    out = capsys.readouterr().out
    assert "capital letters" in out and "PATH is a name the computer" in out


@pytest.mark.parametrize("case", ["quote", "linked"])
def test_bot_create_refuses_a_token_it_cannot_save_before_writing_anything(tmp_path, monkeypatch, capsys, case):
    from claudlobby import context, newbot
    from claudlobby.__main__ import main

    root = tmp_path / "data"
    root.mkdir()
    (root / "fleet.yaml").write_text(FLEET_WITH_BOTS)
    if case == "linked":
        (root / "shared.env").write_text("OTHER=keep\n")
        (root / ".env").symlink_to(root / "shared.env")
    else:
        (root / ".env").write_text("OTHER=keep\n")
    before = _files(tmp_path)
    token = "fake'token" if case == "quote" else FAKE_TOKEN
    pending = NewBotInputs(name="bot-a", expertise=["software-engineering"], voice="voices/bot-a.md",
                           voice_text="Terse.", token_env="TELEGRAM_TOKEN_BOT_A", telegram_token=token)
    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: Paths(root=root, package=source_package()))
    monkeypatch.setattr(newbot, "interactive_collect", lambda paths: pending)
    assert main(["--root", str(root), "bot", "create", "--interactive", "--yes"]) == (2 if case == "quote" else 4)
    out = capsys.readouterr()
    assert ("single quote" if case == "quote" else f"symlink to {(root / 'shared.env').resolve()}") in out.out + out.err
    assert token not in out.out + out.err
    assert _files(tmp_path) == before
