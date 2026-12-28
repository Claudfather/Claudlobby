"""What tg-post.sh says of Telegram's reply: a refused send is named by a fixed phrase, on standard error and as the
JSON on standard output. The real script runs with a stand-in curl; nothing goes over the network."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.conftest import _write_exec, constructed_env

SCRIPT = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts/tg-post.sh"
PART = "x" * 34
ADDRESS = f"https://api.telegram.org/bot8888888:{PART}/sendMessage"
NOT_JSON = "the answer was not Telegram's JSON, "

#: Answers with $REPLY, then, as curl does, with what -w asks for, unless the test gives no status.
CURL = """#!/bin/bash
said=""
while [ $# -gt 0 ]; do [ "$1" = -w ] && said="$2"; shift; done
/bin/cat "$REPLY"
[ -z "$STATUS" ] || printf '%s' "${said//'%{http_code}'/$STATUS}"
exit "$ENDS"
"""


def _post(tmp_path, reply, *, status="502", ends=0, path=None, curl=CURL):
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    _write_exec(bin_ / "curl", curl)
    (tmp_path / "reply").write_text(reply, encoding="utf-8")
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), "a made-up post"], capture_output=True, text=True, timeout=60,
        env=constructed_env(HOME=tmp_path / "home", PATH=path or f"{bin_}{os.pathsep}{os.environ['PATH']}",
                            CLAUDLOBBY_ROOT=tmp_path / "root", TELEGRAM_BOT_TOKEN=f"8888888:{PART}",
                            TELEGRAM_GROUP_CHAT_ID="-1001234567890", REPLY=tmp_path / "reply", STATUS=status,
                            ENDS=ends))


def _refused(ran, words):
    """A refused send: exit 3, one line on standard error, and the same words as JSON on standard output."""
    assert ran.returncode == 3, ran.stderr
    ok = json.loads(ran.stdout)["ok"]
    assert json.loads(ran.stdout) == {"ok": ok, "error": words}
    line = f"tg-post: send REJECTED — message NOT delivered (ok={'false' if ok is False else '<none>'}; error: {words})"
    assert line in ran.stderr.splitlines()
    assert "x" * 8 not in ran.stdout + ran.stderr


@pytest.mark.parametrize("reply", [
    f"<html>\n<p>No way to {ADDRESS}</p>\n</html>\n",
    json.dumps(f"No way to {ADDRESS}"),
    json.dumps([ADDRESS]),
    '{"ok": false, "description": "Not Found"} ' + ADDRESS,
    "gone",
    "",
], ids=["page", "text", "list", "text-behind-an-object", "word", "empty"])
def test_a_reply_that_is_no_json_object_is_named_by_its_size_and_status(tmp_path, reply):
    _refused(_post(tmp_path, reply), f"{NOT_JSON}{len(reply)} characters, HTTP 502")


@pytest.mark.parametrize("reply", [
    "{}", '{"message": "made up"}', '{"ok": "no", "description": 5}', '{"description": " "}',
], ids=["empty", "other-names", "other-kinds", "blank"])
def test_an_object_with_neither_ok_nor_a_description_is_named_by_its_size_and_status(tmp_path, reply):
    _refused(_post(tmp_path, reply), f"{NOT_JSON}{len(reply)} characters, HTTP 502")


@pytest.mark.parametrize("status, tail", [("404", ", HTTP 404"), ("", "")], ids=["status", "no-status"])
def test_a_status_is_never_read_from_a_reply_that_ends_in_digits(tmp_path, status, tail):
    reply = "Error\n502"
    _refused(_post(tmp_path, reply, status=status), f"{NOT_JSON}{len(reply)} characters{tail}")


@pytest.mark.parametrize("description, words", [
    ("Not Found", "Not Found"),
    (f"No way to {ADDRESS}", "No way to https://api.telegram.org/bot8888888:[token]/sendMessage"),
    (f"No way to bot8888888%3A{PART}/x", "No way to bot8888888%3A[token]/x"),
    (f"No way to bot8888888:{PART[:20]}", "No way to bot8888888:[token]"),
    ("two\n lines\tand \x1b[1mmore", "two lines and [1mmore"),
    ("word " * 2000, "word " * 39 + "word…"),
    ("w" * 3990 + PART, "w" * 199 + "…"),
], ids=["plain", "address", "quoted-address", "cut-address", "lines", "long", "address-far-behind"])
def test_a_description_is_one_short_line(tmp_path, description, words):
    _refused(_post(tmp_path, json.dumps({"ok": False, "description": description}), status="400"), words)


@pytest.mark.parametrize("reply", ['{"ok": "no", "description": "Not Found"}', '{"description": "Not Found"}'],
                         ids=["another-kind", "missing"])
def test_only_true_and_false_are_shown_as_ok(tmp_path, reply):
    ran = _post(tmp_path, reply)
    _refused(ran, "Not Found")
    assert json.loads(ran.stdout)["ok"] is None


@pytest.mark.parametrize("status, tail", [("400", ", HTTP 400"), ("", "")], ids=["status", "no-status"])
@pytest.mark.parametrize("reply", [
    '{"ok": false}', '{"ok": false, "description": " "}', '{"ok": false, "description": 5}',
], ids=["none", "blank", "another-kind"])
def test_a_refusal_without_a_description_is_named_by_its_status(tmp_path, reply, status, tail):
    _refused(_post(tmp_path, reply, status=status), f"the answer gave no reason{tail}")


@pytest.mark.parametrize("message_id, shown", [(42, 42), (ADDRESS, None)], ids=["number", "text"])
def test_an_accepted_send_shows_the_number_of_its_message(tmp_path, message_id, shown):
    ran = _post(tmp_path, json.dumps({"ok": True, "result": {"message_id": message_id}}), status="200")
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout == json.dumps({"ok": True, "msg_id": shown}, indent=2) + "\n"


def test_a_call_that_fails_is_named_by_the_exit_of_curl(tmp_path):
    _refused(_post(tmp_path, f"part of {ADDRESS}", status="000", ends=28), "no answer, curl exit 28")


@pytest.mark.parametrize("line", [ADDRESS, "7" * 4000], ids=["words", "digits"])
def test_a_very_long_page_is_read_only_in_part(tmp_path, line):
    whole = tmp_path / "whole"
    curl = (f"#!/bin/bash\nprintf '\\n\\036'\nyes '{line}' | tr -d '\\n' | head -c 30000000\n"
            f'[ "${{PIPESTATUS[2]}}" != 0 ] || : > "{whole}"\n')
    _refused(_post(tmp_path, "", curl=curl), f"{NOT_JSON}longer than 64 KB")
    assert not whole.exists()


@pytest.mark.parametrize("length, words", [
    (65527, "65527 characters, HTTP 502"), (65530, "longer than 64 KB"), (65532, "longer than 64 KB"),
    (65533, "longer than 64 KB"),
], ids=["65527", "65530", "65532", "65533"])
def test_a_page_near_the_limit_is_read_whole_or_named_as_longer(tmp_path, length, words):
    _refused(_post(tmp_path, "w" * length), f"{NOT_JSON}{words}")


def _everything(tmp_path, *without):
    """A PATH on which every program notes its arguments and then runs, but for ``without``."""
    bin_ = tmp_path / "every"
    bin_.mkdir()
    places = dict.fromkeys([str(Path(shutil.which("jq")).parent), "/usr/bin", "/bin"])
    _write_exec(tmp_path / "note", (
        f'#!/bin/bash\nprintf "%s\\n" "${{0##*/}}" "$@" >> "{tmp_path}/started"\n'
        f'real=$(PATH="{os.pathsep.join(places)}" type -P "${{0##*/}}") && exec "$real" "$@"\n'))
    for name in {name for place in places for name in os.listdir(place)} - {"curl", *without}:
        (bin_ / name).symlink_to(tmp_path / "note")
    _write_exec(bin_ / "curl", CURL.replace("said=", f'printf "%s\\n" curl "$@" >> "{tmp_path}/started"\nsaid=', 1))
    return str(bin_)


@pytest.mark.parametrize("reply, exit_", [
    (json.dumps({"ok": False, "description": f"No way to {ADDRESS}"}), 3), (f"No way to {ADDRESS}", 3),
    ('{"ok": true, "result": {"message_id": 42}}', 0)], ids=["description", "page", "accepted"])
def test_the_arguments_of_every_started_program(tmp_path, reply, exit_):
    ran = _post(tmp_path, reply, path=_everything(tmp_path))
    assert ran.returncode == exit_, ran.stderr
    started = (tmp_path / "started").read_text(encoding="utf-8")
    assert {"curl", "jq", "head"} <= set(started.splitlines())
    assert "x" * 8 not in started


def test_a_missing_jq_is_named(tmp_path):
    ran = _post(tmp_path, json.dumps({"ok": False, "description": ADDRESS}), path=_everything(tmp_path, "jq"))
    _refused(ran, "the answer could not be read, jq did not run")
