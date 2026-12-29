"""What a row of `event list` says in its plain text about what happened. Every event here is made up."""

import re
import subprocess
import sys

import pytest

from claudlobby.commands import events
from tests.plane_fixtures import F, _env, _scene
from tests.test_plane_events_door import _land

#: A column is `name=value` pieces: a value is bare, or quoted and closed. A last "…" says pieces were left out.
_PIECE = r'(?:"(?:[^"\\]|\\.)*"|[^ ="]+)=(?:"(?:[^"\\]|\\.)*"|[^ "]+)'
_WHOLE = re.compile(rf"{_PIECE}(?: {_PIECE})*(?: …)?")


def _item(data, *, source="lifecycle", truncated=False):
    return {"event_id": "ev_1", "fleet": "demo", "occurred_at": "2030-01-01T10:00:00Z", "bot": "scout",
            "type": "made_up", "source": source, "severity": "notice", "data": data, "detail_truncated": truncated,
            "match": None}


def _columns(data, **more):
    return events._line(_item(data, **more), False).split("\t")


def _account(data):
    columns = _columns(data)
    return columns[5] if len(columns) > 5 else None


def test_the_reason_comes_first_and_lists_of_texts_stand_before_the_numbers():
    assert _account({"count": 3, "paths": ["a.py", "b.py"], "screen": "hit the limit", "ready": True,
                     "state": "waiting", "reason": "late"}) == (
        'reason=late state=waiting screen="hit the limit" ready=true paths="a.py, b.py" count=3')


def test_a_duration_comes_straight_after_the_words_said_first():
    """The field names are those three events are written with; the values are made up."""
    epoch, task, claim = 1900000000, "wi_" + "0" * 32, "asg_" + "0" * 32
    stuck = {"last_tool_call_epoch": epoch, "last_no_turn_epoch": epoch, "observed_since_epoch": epoch,
             "spawn_epoch": epoch, "elapsed_seconds": 5400}
    late = {"dispatched_at": epoch, "expected_by": epoch, "elapsed_seconds": 5400,
            "assignment_id": claim, "task_id": task}
    dirty = {"repo": "demo", "dirty_files": 2, "dirty_tracked": 1, "dirty_untracked": 1,
             "paths": [" M src/example.py", "?? notes.md"], "paths_shown": 2, "paths_total": 2,
             "unchanged_for_s": 5400}
    assert _account(stuck).startswith(f"elapsed_seconds=5400 last_tool_call_epoch={epoch} ")
    assert _account(late) == f"elapsed_seconds=5400 assignment_id={claim} task_id={task} …"
    assert _account(dirty).startswith(
        'unchanged_for_s=5400 repo=demo paths="M src/example.py, ?? notes.md" dirty_files=2 ')
    assert _account({"count": 2, "screen": "busy", "wait_s": 5, "reason": "late"}) == (
        "reason=late wait_s=5 screen=busy count=2")


def test_other_lists_and_objects_are_a_size_and_come_last():
    assert _account({"context": {"a": 1, "b": 2}, "rows": [{"a": 1}], "none_yet": [], "count": 3,
                     "request_id": "r-1", "note": None, "who": ""}) == (
        "count=3 context={2 keys} rows=[1 item] none_yet=[0 items]")


@pytest.mark.parametrize("data", [{}, {"request_id": "r-1", "note": None}])
def test_an_event_with_nothing_to_tell_has_five_columns(data):
    assert len(_columns(data)) == 5


def test_a_cut_record_says_so():
    assert _columns({}, truncated=True)[5:] == ["(truncated)"]


def test_names_values_and_the_source_are_shown_without_breaks_or_hidden_characters():
    columns = _columns({"wh" + chr(0x200B) + "ere": "line one\n\tline" + chr(0x202E) + " two", "a name": "k=v"},
                       source="cron\n" + chr(0x200B) + "job")
    assert columns[4:] == ["cron job", 'where="line one line two" "a name"="k=v"']


def test_the_home_folder_is_shown_as_a_tilde(monkeypatch):
    monkeypatch.setenv("HOME", "/srv/example")
    assert _account({"handoff": "/srv/example/notes/a.md", "other": "/srv/example2/x"}) == (
        "handoff=~/notes/a.md other=/srv/example2/x")


def test_a_list_of_texts_shows_its_first_entries_and_how_many_more():
    paths = [f"M src/module_{at}.py" for at in range(10)]
    assert _account({"repo": "demo", "paths": paths}) == (
        'repo=demo paths="M src/module_0.py, M src/module_1.py, 8 more"')
    assert _account({"repo": "demo", "paths": ["x" * 100, "b"]}) == f'repo=demo paths="{"x" * 51}…, 1 more"'


def test_how_many_more_counts_from_the_total_an_event_states():
    assert _account({"repo": "demo", "paths": ["a.py", "b.py"], "paths_total": 40}) == (
        'repo=demo paths="a.py, b.py, 38 more" paths_total=40')
    paths = [f"M src/module_{at}.py" for at in range(10)]
    assert _account({"repo": "demo", "paths": paths, "paths_total": 40}).startswith(
        'repo=demo paths="M src/module_0.py, M src/module_1.py, 38 more" ')


def test_a_text_is_cut_to_sixty_and_a_lone_field_may_use_the_column():
    assert _account({"reason": "x" * 300, "state": "on"}) == f"reason={'x' * 59}… state=on"
    assert _account({"reason": "x" * 300}) == f"reason={'x' * 112}…"


def test_the_sentence_of_an_alert_gets_the_column_and_other_lists_of_bots_are_shown():
    says = "w1 was started, but " + "x" * 200
    assert _account({"reason": says, "bots": ["w1"]}) == _account({"reason": says})
    assert _account({"reason": "late", "bots": ["w1", "w2"], "key": "K"}) == 'reason=late key=K bots="w1, w2"'


def test_the_mark_of_a_row_that_names_the_bot_takes_no_room_from_its_data():
    data = {"reason": "w1 was started, but " + "x" * 200, "bots": ["w1"]}
    named = _item(data) | {"type": "start_cut_off", "match": "names"}
    assert events._line(named, False, bot="w1").split("\t")[5] == f"(names w1) {_account(data)}"


@pytest.mark.parametrize("length", range(40, 140, 3))
def test_a_cut_never_leaves_an_open_quote(length):
    said = ('say "hi" \\ ' * 30)[:length]
    for data in ({"reason": said}, {"reason": said, "error": said, "screen": said},
                 {"a long name " * 9: said, "paths": [said, said]}, {"one": "y" * 50, "two": "y" * 50, "three": said}):
        told = _account(data)
        assert len(told) <= 120 and _WHOLE.fullmatch(told), told


def test_what_is_shaped_like_a_key_is_masked_before_the_cut():
    key = "ghp_" + "x" * 30
    told = _account({"reason": "x " * 25 + key, "state": "on"})
    assert "ghp_" not in told and "[redacted]" in told, told
    assert _account({"paths": [f"set {key}"]}) == 'paths="set [redacted]"'
    assert _columns({}, source=key)[4] == "[redacted]"


def test_an_ordinary_file_name_stays_whole():
    paths = ["?? notes/fix-disk-alert-on-a-full-disk.md", "?? task-list-for-the-next-week.md"]
    assert _account({"paths": paths}) == f'paths="{", ".join(paths)}"'


@pytest.mark.parametrize("before", ["", "key ", 'key "', "key='", "key=", "key:", "/v1/keys/"])
def test_a_key_is_still_masked_where_no_letter_or_digit_stands_before_it(before):
    key = "sk-" + "x" * 30
    told = _account({"screen": before + key})
    assert key not in told and "[redacted]" in told, told


def test_a_compactions_token_counts_stay_readable():
    assert _account({"pre_tokens": 1234, "post_tokens": 56}) == "pre_tokens=1234 post_tokens=56"


def test_a_text_in_a_field_named_like_a_secret_is_masked_however_short():
    assert _account({"api_key": "abc", "Secret": "d", "PASSWORD": "e", "token_list": ["f", "g"],
                     "token_count": 7, "secret_set": True}) == (
        "api_key=[redacted] Secret=[redacted] PASSWORD=[redacted] secret_set=true token_list=[redacted] token_count=7")


def test_json_reads_never_load_the_masker(tmp_path):
    root, *_ = _scene(tmp_path)
    _land(root, "w1", "session_missing", "2030-01-01T10:00:00Z", {"session": "w1"})
    code = ("import sys\nfrom claudlobby.__main__ import main\ncode = main(sys.argv[1:])\n"
            "print('masker', 'claudlobby.git_update' in sys.modules)\nsys.exit(code)\n")

    def said(*form):
        done = subprocess.run([sys.executable, "-c", code, "--root", str(root), "--fleet", F, *form, "event", "list"],
                              capture_output=True, text=True, timeout=180, env=_env(root))
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout.splitlines()

    assert said("--json")[-1] == "masker False"
    plain = said()
    assert plain[-1] == "masker True" and plain[0].split("\t")[-1] == "session=w1", plain
