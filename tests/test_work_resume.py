"""A turn a restart cut off gets one recovery prompt.

One flag answers "is a turn open": data/.turn-open, created by turn-marker.sh on a
prompt (tests/test_turn_marker.py) and by bot-vitals.sh on every PreToolUse, and
removed by turn-marker.sh when the turn ends, and by a submitted `bot interrupt`
(tests/test_bot_operations.py). start-bot.sh reads it before a session starts:
found at a resumed start, it writes data/.interrupted (as it does for a last turn
Claude refused for its sign-in, data/.signed-out), and keepalive's first idle
tick that typed nothing else removes that marker and types one fixed prompt
(work_resume_prompt). A send refused before anything was typed puts the marker
back; any other failure raises the FLEET ALERT work_resume_failed, and nothing
tries again. keepalive's compaction reads the same flag
(tests/test_keepalive_compact.py, test 3).

The keepalive cases drive the REAL keepalive.sh tick through the compaction
test's rig (a tmux stub serving real Claude Code frames, plane rows caught by a
stand-in for emit_fleet_event); the one with a held delivery uses the later
press's rig, a real tmux server. The start cases run start-bot.sh's own block.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from tests.test_keepalive_compact import Rig, _frame
from tests.test_usage_limit_hook import LIMIT, _payload, _prompt, _run

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "claudlobby/_runtime_scripts"
START_BOT = LIB / "start-bot.sh"

PROMPT = (
    "Recovery check: a restart cut off your last turn. Before you continue, check what was "
    "in flight: a command that may not have finished, a change left half made, a message you "
    "meant to send. For anything with an effect outside this machine, check whether it "
    "already happened before doing it again. Then carry on. If you cannot tell whether "
    "something happened, say so in your next report, or to the operator in your channel if "
    "you have no manager."
)

#: What turn-marker.sh notes at the end of a turn that left work running in the background (tests/test_turn_marker.py),
#: and the line that a restart then owes the bot.
NOTE = 'background\n2\nshell "run the new tests"; monitor "watch the pull request\'s jobs"\n'
CUT_PROMPT = (
    "Recovery check: a restart ended your session while work you had put in the background was still running: "
    'shell "run the new tests"; monitor "watch the pull request\'s jobs". '
    "It may not have finished, and no notice of its end will come."
)

REFUSED_PROMPT = PROMPT.replace("a restart cut off your last turn", "Claude refused your sign-in during your last turn")


# --- bot-vitals.sh: a tool call opens the turn ---------------------------------------

def _vitals(bot_dir: Path, event: str, tmp_path: Path) -> subprocess.CompletedProcess:
    payload = ('{"session_id":"00000000-0000-4000-8000-000000000000","hook_event_name":"%s",'
               '"tool_name":"Bash","tool_input":{"command":"ls"}}' % event)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "BOT_DIR": str(bot_dir),
           "BOT_ID": "b1", "PLANE_EMIT_DISABLED": "1", "CLAUDLOBBY_ROOT": str(tmp_path)}
    return subprocess.run(["bash", str(LIB / "bot-vitals.sh")], input=payload, capture_output=True,
                          text=True, env=env, timeout=60)


def test_a_pre_tool_use_opens_the_turn_and_a_post_tool_use_does_not(tmp_path):
    bot = tmp_path / "bot"
    (bot / "data").mkdir(parents=True)
    r = _vitals(bot, "PostToolUse", tmp_path)
    assert (r.returncode, r.stdout) == (0, "")
    assert not (bot / "data/.turn-open").exists()
    r = _vitals(bot, "PreToolUse", tmp_path)
    assert (r.returncode, r.stdout) == (0, "")
    assert (bot / "data/.turn-open").exists()


def test_a_tool_call_without_data_writes_no_flag(tmp_path):
    bot = tmp_path / "bot"
    bot.mkdir()
    r = _vitals(bot, "PreToolUse", tmp_path)
    assert (r.returncode, r.stdout) == (0, "")
    assert sorted(p.name for p in bot.iterdir()) == []


# --- start-bot.sh: the flag is read before the new session exists ---------------------

def _start_block() -> str:
    source = START_BOT.read_text()
    begin = source.index("# A turn a restart cut off.")
    end = source.index('rm -f "$BOT_DIR/data/.turn-open" 2>/dev/null || true\n', begin)
    return source[begin:end] + 'rm -f "$BOT_DIR/data/.turn-open" 2>/dev/null || true\n'


def _start(bot: Path, mode: str) -> None:
    script = f'set -Eeuo pipefail\n. "{LIB}/lib-common.sh"\ntrap \'printf "ERR\\n" >&2\' ERR\n' + _start_block()
    r = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True, timeout=30,
                       env={"PATH": "/usr/bin:/bin", "BOT_DIR": str(bot), "_native_mode": mode})
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


@pytest.fixture
def bot(tmp_path):
    (tmp_path / "data").mkdir()
    return tmp_path


def _data(bot: Path) -> list[str]:
    return sorted(p.name for p in (bot / "data").iterdir())


def test_a_resumed_start_with_a_turn_open_owes_one_prompt(bot):
    (bot / "data/.turn-open").touch()
    _start(bot, "resume")
    assert _data(bot) == [".interrupted"]


def test_a_resumed_start_with_no_turn_open_owes_nothing(bot):
    _start(bot, "resume")
    assert _data(bot) == []


def test_a_resumed_start_keeps_a_prompt_still_owed(bot):
    """A start that cut nothing off leaves the prompt an earlier start owed."""
    (bot / "data/.interrupted").touch()
    _start(bot, "resume")
    assert _data(bot) == [".interrupted"]


@pytest.mark.parametrize("owed", [False, True])
def test_a_fresh_start_owes_nothing_and_drops_the_flag(bot, owed):
    (bot / "data/.turn-open").touch()
    if owed:
        (bot / "data/.interrupted").touch()
    _start(bot, "fresh")
    assert _data(bot) == []


# --- the last turn had ended, and work it had put in the background still ran (#3433)

def _left_running(bot: Path, note: str = NOTE) -> Path:
    path = bot / "data/.turn-tasks"
    path.write_text(note)
    path.chmod(0o600)
    return path


def test_a_resumed_start_that_ended_background_work_owes_a_line(bot):
    _left_running(bot)
    _start(bot, "resume")
    assert _data(bot) == [".interrupted"] and _owed(bot) == NOTE
    assert (bot / "data/.interrupted").stat().st_mode & 0o777 == 0o600
    _start(bot, "resume")
    assert _owed(bot) == NOTE, "still owed after one more restart"


@pytest.mark.parametrize("before, owed", [(".turn-open", ""), (".interrupted", "")])
def test_a_turn_cut_off_is_owed_as_that(bot, before, owed):
    _left_running(bot)
    (bot / "data" / before).touch()
    _start(bot, "resume")
    assert _data(bot) == [".interrupted"] and _owed(bot) == owed


def test_a_refused_message_is_owed_as_that_whatever_ran_in_the_background(bot):
    _refuse(bot)
    _left_running(bot)
    _start(bot, "resume")
    assert _owed(bot) == "signed-out\n" and not (bot / "data/.turn-tasks").exists()


@pytest.mark.parametrize("later", [".turn-input", ".last-tool-call"])
def test_a_note_from_before_the_last_turn_owes_nothing(bot, later):
    """That turn was cancelled, so it wrote no note of its own, and what ran before it may have ended since."""
    os.utime(_left_running(bot), (1, 1))
    (bot / "data" / later).touch()
    _start(bot, "resume")
    assert _data(bot) == [later]


def test_a_fresh_start_owes_no_line_for_background_work(bot):
    _left_running(bot)
    _start(bot, "fresh")
    assert _data(bot) == []


@pytest.mark.parametrize("mode", ["resume", "fresh"])
@pytest.mark.parametrize("how", ["folder", "empty", "read only"])
def test_no_note_can_stop_a_start(bot, how, mode):
    if how == "folder":
        (bot / "data/.turn-tasks").mkdir()
    else:
        _left_running(bot, "" if how == "empty" else NOTE)
    if how == "read only":
        (bot / "data").chmod(0o500)
    try:
        _start(bot, mode)
    finally:
        (bot / "data").chmod(0o700)
    assert not (bot / "data/.interrupted").exists()


REFUSED = _payload("StopFailure", error="authentication_failed")


def _refuse(bot: Path, payload: str = REFUSED) -> None:
    """A message reaches the session, and Claude refuses the sign-in."""
    _prompt(bot)
    _run(bot, payload)
    assert (bot / "data/.signed-out").is_file()
    (bot / "data/.turn-open").unlink(missing_ok=True)


def _owed(bot: Path) -> str | None:
    marker = bot / "data/.interrupted"
    return marker.read_text() if marker.exists() else None


def test_a_refused_message_is_owed_even_before_keepalive_has_looked(bot):
    _refuse(bot)
    _start(bot, "resume")
    assert _owed(bot) == "signed-out\n"


def test_after_clear_the_same_message_refused_again_is_owed_once(bot):
    """/clear starts another conversation in the same session."""
    _refuse(bot)
    _refuse(bot, REFUSED.replace("00000000-0000", "11111111-1111"))
    _start(bot, "resume")
    assert _owed(bot) == "signed-out\n"


@pytest.mark.parametrize("refused_first", [False, True])
def test_a_bot_at_its_limit_is_owed_nothing(bot, refused_first):
    if refused_first:
        _refuse(bot)
        os.utime(bot / "data/.signed-out", (1, 1))
    _prompt(bot)
    _run(bot, LIMIT)
    (bot / "data/.turn-open").unlink(missing_ok=True)
    assert (bot / "data/.usage-limit").is_file()
    _start(bot, "resume")
    assert _owed(bot) is None


def test_a_tool_call_since_the_refusal_owes_nothing(bot):
    _refuse(bot)
    os.utime(bot / "data/.signed-out", (1, 1))
    (bot / "data/.last-tool-call").touch()
    _start(bot, "resume")
    assert _owed(bot) is None


@pytest.mark.parametrize("before", [None, ""])
def test_a_turn_cut_off_and_refused_is_owed_as_cut_off(bot, before):
    """One marker, and a turn that succeeds later does not drop it. So is one owed from an earlier start."""
    _refuse(bot)
    if before is None:
        (bot / "data/.turn-open").touch()
    else:
        (bot / "data/.interrupted").touch()
    _start(bot, "resume")
    assert _owed(bot) == ""


def test_a_fresh_start_drops_what_a_refusal_owed_for_good(bot):
    """The next resumed start resumes the new conversation, which was refused nothing."""
    _refuse(bot)
    _start(bot, "resume")
    _start(bot, "fresh")
    assert _owed(bot) is None
    os.utime(bot / "data/.signed-out", (1, 1))
    (bot / "data/.spawn").touch()
    _start(bot, "resume")
    assert _owed(bot) is None
    _refuse(bot)  # and now it was
    _start(bot, "resume")
    assert _owed(bot) == "signed-out\n"


@pytest.mark.parametrize("mode", ["resume", "fresh"])
@pytest.mark.parametrize("turn_open", [False, True])
@pytest.mark.parametrize("name, how", [(".signed-out", "folder"), (".signed-out", "unreadable"), (".interrupted", "folder"),
                                       (".interrupted", "unreadable"), (".last-tool-call", "folder"), ("", "unreadable"),
                                       ("", "read only")])
def test_no_marker_can_stop_a_start(bot, name, how, turn_open, mode):
    """_start itself fails on any error, message or ERR trap."""
    _refuse(bot)
    if turn_open:
        (bot / "data/.turn-open").touch()
    path = bot / "data" / name
    if how == "folder":
        path.unlink(missing_ok=True)
        path.mkdir()
    else:
        if name:
            path.touch()
        path.chmod(0o500 if how == "read only" else 0)
    try:
        _start(bot, mode)
    finally:
        if path.exists():
            path.chmod(0o700)


def test_a_start_without_data_writes_nothing(tmp_path):
    _start(tmp_path, "resume")
    assert sorted(p.name for p in tmp_path.iterdir()) == []


def test_the_start_reads_the_flag_after_the_old_session_and_before_the_new_one():
    """No hook of the new session can touch the flag before it is read: the new
    claude is spawned only later, and the old session is killed just before."""
    source = START_BOT.read_text()
    block = source.index(_start_block())
    assert source.index('_native_mode _native_detail <<<"$_native_launch"') < block
    assert source.index('kill-session -t "$TMUX_SESSION"') < block
    assert block < source.index('bot_session_spawn "$TMUX_SOCKET" "$TMUX_SESSION" "$_session_command"')
    assert source.count('bot_session_spawn "$TMUX_SOCKET"') == 1


# --- keepalive.sh: one prompt on the first idle tick ----------------------------------

@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    r.env["PANE_SEND_CHUNK_BYTES"] = "4000"   # the whole prompt in one keystroke the stub can log
    r.show("idle-before-turn", on_submit="running-turn")
    return r


def _owe(rig: Rig) -> None:
    (rig.data / ".interrupted").touch()


def _prompts(rig: Rig) -> int:
    return sum(1 for k in rig.keys() if k == "TEXT " + PROMPT)


def _resume_log(rig: Rig) -> list[str]:
    p = rig.bot / "keepalive.log"
    return [l for l in (p.read_text().splitlines() if p.exists() else []) if " RESUME-PROMPT " in l]


def test_the_prompt_is_the_plans_text_with_no_time_in_it():
    assert f'_WORK_RESUME_PROMPT="{PROMPT}"' in (LIB / "keepalive.sh").read_text()
    assert not re.search(r"\d", PROMPT + CUT_PROMPT)


def test_an_idle_bot_owed_a_prompt_gets_it_once(rig):
    _owe(rig)
    rig.tick()
    assert rig.keys() == ["TEXT " + PROMPT, "KEY Enter"]
    assert not (rig.data / ".interrupted").exists()
    [row] = rig.rows("work_resume_prompt")
    assert row["data"] == {"outcome": "submitted"}
    assert rig.rows("work_resume_failed") == []
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    assert _prompts(rig) == 1 and len(rig.rows("work_resume_prompt")) == 1


@pytest.mark.parametrize("still_refused", [True, False])
def test_a_prompt_owed_for_a_refusal_is_dropped_once_a_turn_has_succeeded(rig, still_refused):
    (rig.data / ".interrupted").write_text("signed-out\n")
    if still_refused:
        (rig.data / ".signed-out").write_text("1\n")
    rig.tick()
    rig.tick()
    assert rig.keys() == (["TEXT " + REFUSED_PROMPT, "KEY Enter"] if still_refused else [])
    assert not (rig.data / ".interrupted").exists()
    assert rig.rows("work_resume_failed") == []


def test_a_prompt_put_back_keeps_what_it_is_owed_for(rig):
    (rig.data / ".interrupted").write_text("signed-out\n")
    (rig.data / ".signed-out").write_text("1\n")
    rig.queue(_frame("idle-before-turn"), _frame("running-turn"))
    rig.tick()
    assert rig.keys() == [] and (rig.data / ".interrupted").read_text() == "signed-out"
    (rig.data / ".signed-out").unlink()
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    assert rig.keys() == [] and not (rig.data / ".interrupted").exists()


def test_a_bot_whose_background_work_a_restart_ended_is_told_once(rig):
    """The line holds facts alone: what to do about them is the bot's to decide. The names stay out of the record."""
    (rig.data / ".interrupted").write_text(NOTE)
    rig.tick()
    assert rig.keys() == ["TEXT " + CUT_PROMPT, "KEY Enter"]
    assert not (rig.data / ".interrupted").exists()
    [row] = rig.rows("work_resume_prompt")
    assert row["data"] == {"outcome": "submitted", "owed": "background", "jobs": 2}
    assert rig.rows("work_resume_failed") == [] and "run the new tests" not in "".join(_resume_log(rig))
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    assert rig.keys().count("KEY Enter") == 1 and len(rig.rows("work_resume_prompt")) == 1


def test_a_line_about_background_work_that_is_put_back_stays_whole_and_private(rig):
    (rig.data / ".interrupted").write_text(NOTE)
    rig.queue(_frame("idle-before-turn"), _frame("running-turn"))
    rig.tick()
    assert rig.keys() == []
    assert (rig.data / ".interrupted").stat().st_mode & 0o777 == 0o600
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    assert rig.keys() == ["TEXT " + CUT_PROMPT, "KEY Enter"]


def _turn_ended(rig: Rig, after_s: int) -> None:
    """A turn's end, this long after the marker was left."""
    ended = (rig.data / ".interrupted").stat().st_mtime_ns + after_s * 10**9
    (rig.data / ".turn-ended").write_text("Stop\n")
    os.utime(rig.data / ".turn-ended", ns=(ended, ended))


@pytest.mark.parametrize("owed, after_s, sent", [
    (NOTE, 5, []), (NOTE, -5, [CUT_PROMPT]), (NOTE, 0, [CUT_PROMPT]), ("", 5, [PROMPT])])
def test_a_turn_since_the_restart_drops_only_a_line_about_background_work(rig, owed, after_s, sent):
    """The bot has worked since the restart, and may have started the same job again."""
    (rig.data / ".interrupted").write_text(owed)
    _turn_ended(rig, after_s)
    rig.tick()
    assert [key for key in rig.keys() if key.startswith("TEXT ")] == ["TEXT " + text for text in sent]
    assert not (rig.data / ".interrupted").exists() and rig.rows("work_resume_failed") == []
    assert len(rig.rows("work_resume_prompt")) == len(sent)
    [line] = _resume_log(rig)
    assert ("not needed" in line) == (not sent) and "run the new tests" not in line


def test_a_line_put_back_while_a_turn_runs_is_dropped_at_its_end(rig):
    (rig.data / ".interrupted").write_text(NOTE)
    rig.queue(_frame("idle-before-turn"), _frame("running-turn"))
    rig.tick()
    assert (rig.data / ".interrupted").read_text().split() == NOTE.split()
    _turn_ended(rig, 5)
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    assert rig.keys() == [] and not (rig.data / ".interrupted").exists()


def test_a_line_about_background_work_that_is_not_sent_is_one_fleet_alert(rig):
    (rig.data / ".interrupted").write_text(NOTE)
    (rig.stub_dir / "fault").write_text("fail " + CUT_PROMPT)
    rig.tick()
    assert not (rig.data / ".interrupted").exists() and rig.rows("work_resume_prompt") == []
    [alert] = rig.rows("work_resume_failed")
    reason = alert["data"]["reason"]
    assert alert["data"]["bots"] == ["b1"]
    assert reason.startswith("b1: a restart ended its session while work it had put in the background was still running, "
                             "and keepalive could not send")
    assert "Nothing retries" in reason and "run the new tests" not in reason


@pytest.mark.parametrize("note", ["background\n", "background\n2\n", "background\ntwo\nshell \"a\"\n",
                                  "background\n1\nshell \"a\"\nshell \"b\"\n"])
def test_a_damaged_note_types_nothing(rig, note):
    (rig.data / ".interrupted").write_text(note)
    rig.tick()
    assert rig.keys() == [] and not (rig.data / ".interrupted").exists()
    assert rig.rows("work_resume_prompt") == rig.rows("work_resume_failed") == []
    [line] = _resume_log(rig)
    assert "cannot be read" in line


def test_a_bot_owed_nothing_gets_no_prompt(rig):
    rig.tick()
    assert rig.keys() == [] and rig.rows("work_resume_prompt") == []


@pytest.mark.parametrize("name", ["running-turn", "running-four-subagents", "held-box", "typed"])
def test_a_bot_that_is_not_idle_keeps_its_prompt_for_an_idle_tick(rig, name):
    _owe(rig)
    rig.show(name)
    rig.tick()
    assert rig.keys() == [] and (rig.data / ".interrupted").exists()
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    assert _prompts(rig) == 1 and not (rig.data / ".interrupted").exists()


def test_a_recent_tool_call_keeps_the_prompt_for_an_idle_tick(rig):
    _owe(rig)
    rig.markers(tool=int(time.time()) - 5)   # BUSY by the marker, whatever the pane shows
    rig.tick()
    assert rig.keys() == [] and (rig.data / ".interrupted").exists()


def test_the_alert_records_the_id_of_a_bot_that_goes_by_another_name(rig):
    rig.conf["BOT_NAME"] = "Nova"
    (rig.data / ".interrupted").write_text(NOTE)
    (rig.stub_dir / "fault").write_text("fail " + CUT_PROMPT)
    rig.tick()
    [alert] = rig.rows("work_resume_failed")
    assert alert["data"]["reason"].startswith("Nova: a restart ended") and alert["data"]["bots"] == ["b1"]


@pytest.mark.parametrize("refused", [False, True])
def test_a_prompt_not_sent_is_one_fleet_alert_and_never_retried(rig, refused):
    prompt = REFUSED_PROMPT if refused else PROMPT
    _owe(rig)
    if refused:
        (rig.data / ".interrupted").write_text("signed-out\n")
        (rig.data / ".signed-out").write_text("1\n")
    (rig.stub_dir / "fault").write_text("fail " + prompt)
    rig.tick()
    assert "KEY Enter" not in rig.keys()
    assert not (rig.data / ".interrupted").exists()
    assert rig.rows("work_resume_prompt") == []
    [alert] = rig.rows("work_resume_failed")
    reason = alert["data"]["reason"]
    why = "Claude refused its sign-in during" if refused else "a restart cut off"
    assert alert["data"]["bots"] == ["b1"]
    assert reason.startswith(f"b1: {why} its last turn") and "Nothing retries" in reason
    assert any("NOT sent" in l for l in _resume_log(rig))
    (rig.stub_dir / "fault").write_text("")
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    assert rig.keys().count("TEXT " + prompt) == 1   # the failed keystroke, logged once
    assert len(rig.rows("work_resume_failed")) == 1 and rig.rows("work_resume_prompt") == []


def test_a_send_refused_before_typing_puts_the_prompt_back_without_a_page(rig):
    """rc 4: the pane went busy between the tick's look and the send's, so nothing
    was typed and no attempt was used. The marker goes back, nothing pages, and a
    later idle tick sends the one prompt."""
    _owe(rig)
    rig.queue(_frame("idle-before-turn"), _frame("running-turn"))
    rig.tick()
    assert rig.keys() == []
    assert (rig.data / ".interrupted").exists()
    assert rig.rows("work_resume_prompt") == rig.rows("work_resume_failed") == []
    [line] = _resume_log(rig)
    assert "nothing typed" in line and "(rc 4)" in line and "put back" in line
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    assert rig.keys() == ["TEXT " + PROMPT, "KEY Enter"]
    assert not (rig.data / ".interrupted").exists()
    assert len(rig.rows("work_resume_prompt")) == 1 and rig.rows("work_resume_failed") == []


def test_two_overlapping_runs_send_one_prompt(rig):
    _owe(rig)
    rig.write_conf()
    runs = [subprocess.Popen(["bash", str(rig.lib / "keepalive.sh"), str(rig.bot)], env=rig.env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(2)]
    for p in runs:
        _out, err = p.communicate(timeout=120)
        assert p.returncode == 0, err
    assert _prompts(rig) == 1
    assert len(rig.rows("work_resume_prompt")) == 1 and rig.rows("work_resume_failed") == []


def test_a_tick_that_sends_the_prompt_types_no_compact(rig):
    _owe(rig)
    rig.request()
    rig.tick()
    assert rig.keys() == ["TEXT " + PROMPT, "KEY Enter"]
    assert rig.pending() and rig.compact_log() == []
    rig.show("idle-before-turn")
    rig.tick()                                    # the next idle tick compacts
    assert rig.keys()[-2:] == ["TEXT /compact", "KEY Enter"] and not rig.pending()


def test_a_tick_that_tries_a_reload_sends_no_prompt_until_the_next(rig):
    _owe(rig)
    (rig.data / ".reload-pending").touch()
    rig.show("idle-before-turn", on_submit="idle-before-turn")
    rig.tick()
    assert rig.keys() == ["TEXT /reload-plugins", "KEY Enter", "TEXT /reload-skills", "KEY Enter"]
    assert (rig.data / ".interrupted").exists()
    rig.tick()
    assert _prompts(rig) == 1 and not (rig.data / ".interrupted").exists()


# --- a tick that pressed a held delivery (#3041) sends no prompt until the next -------

def test_a_tick_that_presses_a_held_delivery_sends_no_prompt_until_the_next(tmp_path):
    from tests.test_keepalive_later_press import EMPTY, MSG, Rig as PressRig
    tmux = shutil.which("tmux")
    assert tmux, "the later press is tested on a real tmux"
    with TemporaryDirectory(prefix="kwr-", dir="/tmp") as sockets:
        press = PressRig(tmp_path, tmux, Path(sockets))
        try:
            press.start()
            press.look_twice()
            (press.data / ".interrupted").touch()
            press.tick()
            assert press.sent() == b"\r" and press.pressed() == [MSG]   # the press, alone
            assert (press.data / ".interrupted").exists()
            assert press.rows("work_resume_prompt") == press.rows("work_resume_failed") == []
            press.draw(EMPTY)
            press.tick()
            assert PROMPT.encode() in press.sent() and not (press.data / ".interrupted").exists()
            assert len(press.rows("work_resume_prompt") + press.rows("work_resume_failed")) == 1
        finally:
            press.stop()
