"""turn-marker.sh (#1053): the bot's own record of when input last reached its
session (data/.turn-input), when its last turn ended (data/.turn-ended), and
whether a turn is open (data/.turn-open: created on a prompt, removed at the
turn's end).

Payloads take the shape Claude Code 2.1.319 sent this hook in a headless run:
compact JSON, its keys in that order, identifiers and paths faked. These tests
pin what writes the markers; keepalive's and start-bot.sh's tests pin what
reads them.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from textwrap import dedent

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "claudlobby/_runtime_scripts/turn-marker.sh"
COMMAND = "$CLAUDLOBBY_NATIVE_DIR/turn-marker.sh"
MARKERS = {"UserPromptSubmit": ".turn-input", "Stop": ".turn-ended", "StopFailure": ".turn-ended"}
# What each event leaves in an empty data/: a prompt also opens the turn flag.
LEAVES = {"UserPromptSubmit": [".turn-input", ".turn-open"], "Stop": [".turn-ended"],
          "StopFailure": [".turn-ended"]}
# The one line each writes: after a StopFailure also the error _extra's payload names (#3126).
LINES = {"UserPromptSubmit": "UserPromptSubmit\n", "Stop": "Stop\n", "StopFailure": "StopFailure server_error\n"}
# The event key as a prompt might quote it; JSON escapes its quotes in transit.
QUOTED = '"hook_event_name":"Stop"'
# Exit 0 with empty stdout and stderr, on every path: a UserPromptSubmit hook's
# stdout joins the prompt on every bot and its exit 2 blocks the prompt; a Stop
# hook's exit 2 keeps the turn going.
CLEAN = (0, "", "")


def _payload(event: str, *, compact: bool = True, **extra) -> str:
    p = {
        "session_id": "00000000-0000-4000-8000-000000000000",
        "transcript_path": "/tmp/harness/transcript.jsonl",
        "cwd": "/tmp/harness",
        "prompt_id": "00000000-0000-4000-8000-000000000001",
        "permission_mode": "default",
        **({"effort": {"level": "medium"}} if event == "Stop" else {}),
        "hook_event_name": event,
        **extra,
    }
    return json.dumps(p, separators=(",", ":")) if compact else json.dumps(p)


def _extra(event: str) -> dict:
    if event == "UserPromptSubmit":
        return {"prompt": "hello"}
    if event == "StopFailure":
        return {"error": "server_error", "last_assistant_message": "API Error: 529"}
    return {
        "stop_hook_active": False,
        "last_assistant_message": "Done.",
        "background_tasks": [],
        "session_crons": [],
    }


def _run(env_bot_dir: str | None, payload: str, cwd: Path | None = None):
    env = {"PATH": "/usr/bin:/bin"}
    if env_bot_dir is not None:
        env["BOT_DIR"] = env_bot_dir
    r = subprocess.run(
        ["bash", str(HOOK)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
        timeout=30,
    )
    return r.returncode, r.stdout, r.stderr


def _names(d: Path) -> list[str]:
    return sorted(p.name for p in d.iterdir())


@pytest.fixture
def bot(tmp_path):
    (tmp_path / "data").mkdir()
    return tmp_path


@pytest.mark.parametrize("event", sorted(MARKERS))
def test_each_event_stamps_its_own_marker(bot, event):
    assert _run(str(bot), _payload(event, **_extra(event))) == CLEAN
    assert _names(bot / "data") == LEAVES[event]
    assert (bot / "data" / MARKERS[event]).read_text() == LINES[event]


@pytest.mark.parametrize("event", ["Stop", "StopFailure"])
def test_a_turn_end_removes_the_turn_flag_after_stamping_its_end(bot, event):
    data = bot / "data"
    (data / ".turn-open").touch()
    assert _run(str(bot), _payload(event, **_extra(event))) == CLEAN
    assert _names(data) == [".turn-ended"]
    assert (data / ".turn-ended").read_text() == LINES[event]


def test_the_flag_follows_each_turn(bot):
    """Open at a prompt, gone at its end, open again at the next prompt."""
    flag = bot / "data" / ".turn-open"
    for event, is_open in (("UserPromptSubmit", True), ("Stop", False),
                           ("UserPromptSubmit", True), ("StopFailure", False)):
        assert _run(str(bot), _payload(event, **_extra(event))) == CLEAN
        assert flag.exists() is is_open, event


# --- what still runs in the background when a turn ends (#3433) ----------------------

SHELL = {"id": "b1", "type": "shell", "status": "running", "description": "run the new tests",
         "command": "TOKEN=made-up-key pytest tests/test_one.py"}
MONITOR = {"id": "b2", "type": "monitor", "status": "running", "description": "watch the pull request's jobs",
           "command": "watch.sh 12"}


def _ends(bot, tasks, event="Stop"):
    """The turn ends with this list, and what the bot's note then says, None without one."""
    assert _run(str(bot), _payload(event, **{**_extra(event), "background_tasks": tasks})) == CLEAN
    assert (bot / "data/.turn-ended").exists()
    note = bot / "data/.turn-tasks"
    return note.read_text() if note.exists() else None


def _named(*names, count=None):
    return f"background\n{count or len(names)}\n{'; '.join(names)}\n"


def test_a_turns_end_notes_what_still_runs_in_the_background(bot):
    """Its kind and the bot's own words, for the bot's owner alone. Never the command: it can hold a key."""
    named = _named('shell "run the new tests"', 'monitor "watch the pull request\'s jobs"')
    assert _ends(bot, [SHELL, MONITOR]) == named
    note = (bot / "data/.turn-tasks").stat()
    assert note.st_mode & 0o777 == 0o600
    # keepalive drops a note that is older than the end of a turn.
    assert note.st_mtime_ns >= (bot / "data/.turn-ended").stat().st_mtime_ns


@pytest.mark.parametrize("payload", [
    _payload("Stop", **{**_extra("Stop"), "background_tasks": [SHELL]}, compact=False),
    _payload("Stop", last_assistant_message='"background_tasks":[] and ü', background_tasks=[SHELL]),
])
def test_the_list_is_read_by_its_own_key(bot, payload):
    assert _run(str(bot), payload) == CLEAN
    assert (bot / "data/.turn-tasks").read_text() == _named('shell "run the new tests"')


@pytest.mark.parametrize("ends", [
    lambda bot: _ends(bot, []),
    lambda bot: _ends(bot, [SHELL], event="StopFailure"),
    lambda bot: _run(str(bot), _payload("Stop")),
])
def test_the_next_turns_end_takes_the_note_away(bot, ends):
    """Nothing runs any more, or the turn ended on an error, or on a Claude Code that gives no list."""
    assert _ends(bot, [SHELL])
    ends(bot)
    assert _names(bot / "data") == [".turn-ended"]


def test_a_prompt_leaves_the_note(bot):
    assert _ends(bot, [SHELL])
    assert _run(str(bot), _payload("UserPromptSubmit", **_extra("UserPromptSubmit"))) == CLEAN
    assert _names(bot / "data") == [".turn-ended", ".turn-input", ".turn-open", ".turn-tasks"]


@pytest.mark.parametrize("described, shown", [
    ('say "yes"\nand\tgo  on', "say 'yes' and go on"),
    ("\x1b[31mred\x07", "[31mred"),
    ("x" * 80, "x" * 80),
    ("x" * 81, "x" * 79 + "…"),
])
def test_a_description_is_one_short_line(bot, described, shown):
    assert _ends(bot, [{**SHELL, "description": described}]) == _named(f'shell "{shown}"')


def test_no_more_than_three_are_named(bot):
    tasks = [{**SHELL, "description": f"job {number}"} for number in range(5)]
    assert _ends(bot, tasks[:3]) == _named(*[f'shell "job {number}"' for number in range(3)])
    assert _ends(bot, tasks) == _named(*[f'shell "job {number}"' for number in range(3)], "and 2 more", count=5)


@pytest.mark.parametrize("kind", ["subagent", "workflow", "cloud session", "MCP task", "teammate", "something new"])
def test_only_a_command_and_a_monitor_are_noted(bot, kind):
    """A helper's own tool calls leave the marks of an open turn, and a workflow can go on by itself."""
    other = {**SHELL, "type": kind}
    assert _ends(bot, [other]) is None
    assert _ends(bot, [other, MONITOR, other]) == _named('monitor "watch the pull request\'s jobs"')


LONG = 'pytest  -q -k "one or two"\n  tests/test_one.py \\\n  tests/test_two.py'


@pytest.mark.parametrize("job", [
    {}, {"description": ""}, {"description": " \n"}, {"description": None}, {"description": 7},
    {"description": "\ud83d"},
    {"command": "watch.sh 12", "description": "watch.sh 12"},
    {"command": LONG, "description": LONG},
    {"command": LONG, "description": " ".join(LONG.split())},
    {"command": LONG, "description": 'pytest -q -k "one or two" tests/te…'},
    {"command": LONG, "description": 'pytest  -q -k "one or two"\n ...'},
    {"command": LONG, "description": 'pytest -q -k "one or two"'},
    {"command": "watch.sh 12", "description": "watch.sh 12 (persistent)"},
    {"command": None, "description": "watch.sh 12"},
])
@pytest.mark.parametrize("kind", ["shell", "monitor"])
def test_a_job_without_a_description_of_its_own_is_named_by_its_kind(bot, kind, job):
    bare = {key: SHELL[key] for key in ("id", "status", "command")}
    assert _ends(bot, [{**bare, "type": kind, **job}, MONITOR]) == _named(
        f"{kind} (no description)", 'monitor "watch the pull request\'s jobs"')


FILES = ("pytest -q " + " ".join(f"tests/test_{number}.py" for number in range(100, 200)))[:1500]


def _cut(text, head, tail=0):
    """``text`` as Claude Code cuts a long one: its mark at the end, or before the last ``tail`` characters."""
    return f"{text[:head]}… [+{len(text) - head - tail} chars]{text[len(text) - tail:]}"


@pytest.mark.parametrize("command", [FILES, FILES[:1000], _cut(FILES, 980), _cut(FILES, 480, 500)],
                         ids=["whole", "cut without a mark", "cut at its end", "cut in the middle"])
@pytest.mark.parametrize("described", [_cut(FILES, 986), _cut(FILES, 500, 480)],
                         ids=["cut at its end", "cut in the middle"])
@pytest.mark.parametrize("kind", ["shell", "monitor"])
def test_a_text_that_was_cut_is_compared_up_to_the_cut(bot, kind, described, command):
    job = {**SHELL, "type": kind, "description": described, "command": command}
    assert _ends(bot, [job]) == _named(f"{kind} (no description)")


def test_a_monitor_that_runs_no_command_is_named_by_its_description(bot):
    """It listens to a server, say. A shell always has a command: without one in the list, only its kind is named."""
    monitor, shell = ({key: job[key] for key in job if key != "command"} for job in (MONITOR, SHELL))
    assert _ends(bot, [monitor, shell, {**monitor, "description": ""}]) == _named(
        'monitor "watch the pull request\'s jobs"', "shell (no description)", "monitor (no description)")


@pytest.mark.parametrize("command, described, shown", [
    ("make docs", "build with make docs...", "build with make docs..."),
    (FILES, _cut("run every file; " * 90, 986), ("run every file; " * 5)[:79] + "…"),
])
def test_a_description_of_its_own_is_shown(bot, command, described, shown):
    job = {**SHELL, "command": command, "description": described}
    assert _ends(bot, [job]) == _named(f'shell "{shown}"')


@pytest.mark.parametrize("tasks", [
    [{}], [["shell"]], [{**SHELL, "type": ["shell"]}], {"one": SHELL}, "shell", None])
def test_a_list_in_another_form_is_no_note_and_no_error(bot, tasks):
    assert _ends(bot, [SHELL])
    assert _ends(bot, tasks) is None


def test_an_input_cut_short_is_no_note_and_no_error(bot):
    payload = _payload("Stop", background_tasks=[SHELL])
    assert _run(str(bot), payload[:-4]) == CLEAN
    assert _names(bot / "data") == [".turn-ended"]


def test_without_a_python_the_turn_ends_as_ever(bot, tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("cat", "rm"):
        (tools / name).symlink_to(shutil.which(name))
    r = subprocess.run([shutil.which("bash"), str(HOOK)], input=_payload("Stop", background_tasks=[SHELL]), text=True,
                       capture_output=True, env={"PATH": str(tools), "BOT_DIR": str(bot)}, timeout=30)
    assert (r.returncode, r.stdout, r.stderr) == CLEAN and _names(bot / "data") == [".turn-ended"]


@pytest.mark.parametrize("event", ["SessionStart", "PreToolUse", "PostToolUse", "SubagentStop",
                                   "PreCompact", "Notification"])
def test_any_other_event_leaves_the_turn_flag(bot, event):
    (bot / "data" / ".turn-open").touch()
    assert _run(str(bot), _payload(event, message="see " + QUOTED)) == CLEAN
    assert _names(bot / "data") == [".turn-open"]


def test_an_event_moves_only_its_own_marker(bot):
    data = bot / "data"
    for name in (".turn-input", ".turn-ended"):
        (data / name).write_text("old\n")
        os.utime(data / name, (1_000_000_000, 1_000_000_000))
    assert _run(str(bot), _payload("Stop", **_extra("Stop"))) == CLEAN
    assert (data / ".turn-ended").stat().st_mtime > time.time() - 60
    assert (data / ".turn-ended").read_text() == "Stop\n"
    assert (data / ".turn-input").stat().st_mtime == 1_000_000_000
    assert (data / ".turn-input").read_text() == "old\n"


def test_a_payload_with_spaces_after_its_colons_stamps_too(bot):
    assert _run(str(bot), _payload("UserPromptSubmit", compact=False, prompt="hi")) == CLEAN
    assert _names(bot / "data") == [".turn-input", ".turn-open"]


def test_the_payload_is_read_whole(bot):
    """The key after a 300 KB prompt still counts: nothing assumes it comes first."""
    p = json.dumps({"prompt": "x" * 300_000, "hook_event_name": "UserPromptSubmit"},
                   separators=(",", ":"))
    assert _run(str(bot), p) == CLEAN
    assert (bot / "data/.turn-input").read_text() == "UserPromptSubmit\n"


def test_a_prompt_quoting_another_event_is_read_by_its_own_key(bot):
    p = json.dumps({"prompt": "see " + QUOTED, "hook_event_name": "UserPromptSubmit"},
                   separators=(",", ":"))
    assert _run(str(bot), p) == CLEAN
    assert _names(bot / "data") == [".turn-input", ".turn-open"]


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "not json",
        "[]",
        "{}",
        _payload("SessionStart", source="startup"),
        _payload("PreToolUse", tool_name="Bash"),
        _payload("PostToolUse", tool_name="Bash"),
        _payload("SubagentStop", stop_hook_active=False),
        _payload("PreCompact", trigger="manual"),
        _payload("Notification", message="see " + QUOTED),
        json.dumps({"message": QUOTED, "hook_event_name": "Notification"}, separators=(",", ":")),
    ],
)
def test_any_other_event_stamps_nothing(bot, payload):
    assert _run(str(bot), payload) == CLEAN
    assert _names(bot / "data") == []


def test_a_closed_stdin_exits_0(bot):
    """No payload at all: cat fails, and the hook still prints nothing and exits 0."""
    r = subprocess.run(
        ["bash", "-c", 'exec bash "$0" <&-', str(HOOK)],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "BOT_DIR": str(bot)},
        timeout=30,
    )
    assert (r.returncode, r.stdout, r.stderr) == CLEAN
    assert _names(bot / "data") == []


def test_without_data_it_writes_nothing(tmp_path):
    assert _run(str(tmp_path), _payload("Stop", **_extra("Stop"))) == CLEAN
    assert _names(tmp_path) == []


@pytest.mark.parametrize("bot_dir", [None, "", "relative/bot"])
def test_without_an_absolute_bot_dir_it_writes_nowhere(tmp_path, bot_dir):
    # Writable data/ dirs where a cwd-relative write would land, each holding a
    # turn flag a cwd-relative turn end would remove.
    (tmp_path / "data").mkdir()
    (tmp_path / "relative/bot/data").mkdir(parents=True)
    for data in (tmp_path / "data", tmp_path / "relative/bot/data"):
        (data / ".turn-open").touch()
    for event in sorted(MARKERS):
        assert _run(bot_dir, _payload(event, **_extra(event)), cwd=tmp_path) == CLEAN
    assert _names(tmp_path / "data") == [".turn-open"]
    assert _names(tmp_path / "relative/bot/data") == [".turn-open"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into a read-only directory")
def test_a_read_only_data_dir_exits_0(bot):
    data = bot / "data"
    data.chmod(0o500)
    try:
        assert _run(str(bot), _payload("UserPromptSubmit", prompt="hi")) == CLEAN
    finally:
        data.chmod(0o700)
    assert _names(data) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes from a read-only directory")
def test_a_turn_end_in_a_read_only_data_dir_exits_0(bot):
    data = bot / "data"
    (data / ".turn-open").touch()
    data.chmod(0o500)
    try:
        assert _run(str(bot), _payload("Stop", **_extra("Stop"))) == CLEAN
    finally:
        data.chmod(0o700)
    assert _names(data) == [".turn-open"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into a read-only file")
def test_a_read_only_marker_exits_0(bot):
    marker = bot / "data/.turn-ended"
    marker.write_text("old\n")
    marker.chmod(0o400)
    assert _run(str(bot), _payload("Stop", **_extra("Stop"))) == CLEAN
    assert marker.read_text() == "old\n"


def test_every_bot_is_composed_with_it_on_the_three_turn_events(tmp_path):
    from claudlobby.composer import compose_settings_local
    from claudlobby.config import load_fleet
    from claudlobby.paths import Paths
    from tests.package_fixtures import git_package

    root = tmp_path / "claudlobby"
    (root / "library" / "expertise").mkdir(parents=True)
    (root / "library" / "expertise" / "eng.md").write_text("# Eng\n\nBuild.\n")
    for bot_id in ("lead", "worker"):
        (root / "runtime" / "bots" / bot_id).mkdir(parents=True)
    (root / "fleet.yaml").write_text(
        dedent(
            """\
            fleet:
              name: test-fleet
              manager: lead
              service_prefix: com.test
              bots:
                lead:
                  expertise: [eng]
                worker:
                  expertise: [eng]
            """
        )
    )
    fleet, _ = load_fleet(root / "fleet.yaml")
    paths = Paths(root=root, fleet_dir=root, package=git_package(root))
    for bot_id in ("lead", "worker"):  # the manager and a worker alike
        hooks = compose_settings_local(fleet.bots[bot_id], fleet, paths)["hooks"]
        found = {
            event: sum(h["command"] == COMMAND for group in groups for h in group["hooks"])
            for event, groups in hooks.items()
        }
        assert {e: n for e, n in found.items() if n} == {
            "UserPromptSubmit": 1,
            "Stop": 1,
            "StopFailure": 1,
        }, (bot_id, found)
