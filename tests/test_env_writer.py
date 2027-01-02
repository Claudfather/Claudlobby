"""The one writer of .env files (claudlobby/dotenv.py), against documentation/env-file-grammar.md.

Every key here is made up. A failed comparison never prints one: these values protect nothing.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import random
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import types
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from claudlobby import boot, composer, context, dotenv
from claudlobby.command_result import CommandFailure
from claudlobby.dotenv import read, remove_key, set_key, set_key_file, set_keys
from claudlobby.known_values import HEADLESS_TRIM_VARS
from tests.conftest import constructed_env

REPO = Path(__file__).resolve().parent.parent
PACKAGE = REPO / "claudlobby"
SCRIPTS = PACKAGE / "_runtime_scripts"
LIB_COMMON = SCRIPTS / "lib-common.sh"

OLD = "fake-old-key"
NEW = "fake-new-key"
SAVED = f"export KEY='{NEW}'\n".encode()
#: The four characters a shell parser may refuse outside the written form.
SHELL_CHARACTERS = {"substitution": "$(touch pwned)", "backtick": "`touch pwned`", "pipe": "|tee pwned", "semicolon": ";touch pwned"}


def _env(tmp_path: Path, content: bytes | str = f"export KEY='{OLD}'\n") -> Path:
    path = tmp_path / ".env"
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    path.chmod(0o600)
    return path


def _names(folder: Path) -> list[str]:
    return sorted(item.name for item in folder.iterdir())


def _refusal(call, *args, **kwargs) -> str:
    with pytest.raises(CommandFailure) as caught:
        call(*args, **kwargs)
    return f"{caught.value} {caught.value.error.hint}"


# --- what a change touches ---------------------------------------------------

ODD = b"# KEY=not this one\n\n  indented words\nKEY_TWO=2\nMY_KEY=3\n# export KEY=<value>\nLATIN=caf\xe9\nNEL=a\xc2\x85b\r\n"


@pytest.mark.parametrize("old", [
    b"export KEY='fake-old-key'\n", b"KEY=fake-old-key\n", b'  export  KEY = "fake old key"\n', b"KEY=fake$old\\`key;\n",
    b'KEY = "FAKEBASE64=="\n', b"KEY= 'FAKEPART=fake'\n", b"KEY=https://h/?a=1&b=2 # x && y\n",
    b"KEY=\n", b"KEY=fake-old-key # rotated in March\n", b"KEY=fake-old-key\r\n", b"KEY=<your-token>\n",
    b"KEY=https://h/db?a=1&b=2&orgId=3\n", b"KEY= fake-old-key\n",
], ids=["written", "no-export", "spaced", "shell-characters", "quoted-base64", "quoted-name", "address-and-comment", "empty", "comment", "carriage-return", "placeholder", "address",
        "space"])
def test_a_key_is_replaced_in_place_and_no_other_byte_changes(tmp_path, old):
    env = _env(tmp_path, b"FIRST=1\n" + old + ODD + b"LAST=no newline")
    set_key(env, "KEY", NEW)
    assert env.read_bytes() == b"FIRST=1\n" + SAVED + ODD + b"LAST=no newline"
    remove_key(env, "KEY")
    assert env.read_bytes() == b"FIRST=1\n" + ODD + b"LAST=no newline"


def test_duplicate_lines_become_one_where_the_first_was(tmp_path):
    env = _env(tmp_path, b"KEY=a\nB=2\nexport KEY=b\nC=3\nKEY='c'")
    set_key(env, "KEY", NEW)
    assert env.read_bytes() == SAVED + b"B=2\nC=3\n"
    env.write_bytes(b"KEY=a\nB=2\nexport KEY=b")
    remove_key(env, "KEY")
    assert env.read_bytes() == b"B=2\n"


@pytest.mark.parametrize("before", [None, b"", b"A=1\n", b"A=1", ODD], ids=["no-file", "empty", "newline", "no-newline", "odd"])
def test_a_new_key_goes_last_and_can_be_taken_out_again(tmp_path, before):
    env = tmp_path / ".env"
    if before is not None:
        env.write_bytes(before)
    set_key(env, "KEY", NEW)
    kept = before or b""
    kept += b"" if not kept or kept.endswith(b"\n") else b"\n"
    assert env.read_bytes() == kept + SAVED
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    remove_key(env, "KEY")
    assert env.read_bytes() == kept


def test_several_keys_land_in_one_step(tmp_path, monkeypatch):
    env = _env(tmp_path, f"# team\nexport KEY='{OLD}'\nA=1\n KEY = fake\nEMPTY=fake")
    renames, checks, rename = [], [], os.replace

    def replace(source, target):
        renames.append(target)
        rename(source, target)

    monkeypatch.setattr(os, "replace", replace)
    set_keys(env, {"SECOND": "fake-second", "KEY": NEW, "EMPTY": ""}, last_check=lambda: checks.append(env.read_bytes()))
    assert env.read_text() == f"# team\nexport KEY='{NEW}'\nA=1\nexport EMPTY=''\nexport SECOND='fake-second'\n"
    assert len(renames) == 1 and len(checks) == 1 and OLD.encode() in checks[0]


@pytest.mark.parametrize("values, says", [
    ({"KEY": NEW, "SECOND": "fake\nfake"}, "the value for SECOND holds something other than plain printable characters"),
    ({"KEY": NEW, "SECOND": "it's fake"}, "the value for SECOND holds a single quote"),
    ({"KEY": NEW, "PATH": "/fake"}, "PATH"),
    ({"KEY": NEW, "THIRD": "fake-third"}, "line 5 of "),  # the row in the file, not in what the first name leaves of it
    ({"THIRD": "fake-third", "KEY": NEW}, "line 5 of "),
])
def test_one_key_that_cannot_be_written_leaves_every_key_as_it_was(tmp_path, values, says):
    env = _env(tmp_path, "KEY=fake\nA=1\nKEY=fake\nB=2\nTHIRD=fake; true\n")
    before = env.read_bytes()
    for only in (True, False):
        message = _refusal(set_keys, env, values, check_only=only)
        assert says in message and "fake" not in message.replace(str(env), "")
    assert env.read_bytes() == before


def test_removing_what_is_not_there_changes_nothing(tmp_path):
    env = _env(tmp_path, ODD)
    node = env.stat()
    remove_key(env, "KEY")
    assert env.read_bytes() == ODD and env.stat().st_ino == node.st_ino
    remove_key(tmp_path / "absent.env", "KEY")
    assert not (tmp_path / "absent.env").exists()


def test_saving_the_same_key_again_only_makes_the_file_private(tmp_path):
    env = _env(tmp_path, SAVED)
    env.chmod(0o644)
    node = env.stat()
    set_key(env, "KEY", NEW)
    assert env.read_bytes() == SAVED
    assert env.stat().st_ino == node.st_ino and stat.S_IMODE(env.stat().st_mode) == 0o600


# --- the file is read as a shell reads it -------------------------------------

READ_ALL = """
cd "$1"
for name in *.*; do
    (
        set -a
        . "./$name" >/dev/null 2>&1 </dev/null
        printf '%s\\0' "$name" "${KEY-<unset>}" "${OTHER-<unset>}" "${THIRD-<unset>}" >&3
    )
done
"""
SHELLS = [shell for shell in ("bash", "zsh", "dash") if shutil.which(shell)]


def _read_by(shell: str, folder: Path) -> dict[str, list[str]]:
    """What KEY, OTHER and THIRD are in a shell that sourced each file in ``folder``."""
    out = folder.with_name(f"{folder.name}-{shell}")
    subprocess.run([shell, "-c", f"exec 3>\"$2\"\n{READ_ALL}", "_", str(folder), str(out)], stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=constructed_env(LC_ALL="C"), timeout=300)
    fields = out.read_text().split("\0")[:-1]
    return {fields[at]: fields[at + 1:at + 4] for at in range(0, len(fields), 4)}


SAVED_WHOLE = {
    "below a value of several rows": "export OTHER='line1\nline2'\nKEY=old\nTHIRD=\"a\n$(echo \"b\")\" # it's\nKEY=older\n",
    "below a longer command": "OTHER=$(echo 'a\nb'; echo c)\nexport KEY=old\nTHIRD=`echo it`\n",
    "above a backslash": "KEY=old\nOTHER=b\\\nc\n",
    "in a comment": "# it's KEY=x \\\nOTHER=b # KEY=x; \\\n",
    "for a subshell": "(KEY=x)\nOTHER=c",
    "in another name": "MY_KEY=1\nKEY_TWO=2\nOTHER=KEY=x\n",
    "a lone semicolon": "KEY=old;\nOTHER=b\nexport KEY='old' ; # it's old\n",
    "one quoted value": "KEY=\"a;b $(echo c)\" # it's old\nKEY=a\\ b\\'\nOTHER='it'\\''s'\n",
    "a block beside it": "if true; then\n  OTHER=b\nfi\nKEY=old\n",
}


@pytest.mark.parametrize("shell", SHELLS)
def test_only_the_keys_own_rows_change(tmp_path, shell):
    folder = tmp_path / "files"
    folder.mkdir()
    for number, content in enumerate(SAVED_WHOLE.values()):
        for state in ("before", "set", "removed"):
            (folder / f"{number}.{state}").write_text(content)
        set_key(folder / f"{number}.set", "KEY", NEW)
        remove_key(folder / f"{number}.removed", "KEY")
    found = _read_by(shell, folder)
    for number, what in enumerate(SAVED_WHOLE):
        _, *others = found[f"{number}.before"]
        assert found[f"{number}.set"] == [NEW, *others], what
        assert found[f"{number}.removed"] == ["<unset>", *others], what
        assert "<unset>" not in others[:1], what  # the shell read the file


def test_every_line_the_guides_tell_people_to_write_is_accepted(tmp_path):
    examples = [REPO / ".env.example", REPO / ".env.seed.example"]
    shown = {line for guide in (*(REPO / "library" / "connectors").glob("*/guide.md"), *examples)
             for line in re.findall(r"^[ \t]*(?:# ?)?((?:export )?[A-Z_][A-Z0-9_]*=.*)$", guide.read_text(), re.M)
             if "$(" not in line}  # a command, not a line for a .env file
    assert "META_ACCESS_TOKEN=<your-long-lived-ads_read-token>" in shown and len(shown) > 30  # the search works
    for line in shown:
        name = line.removeprefix("export ").split("=")[0]
        env = _env(tmp_path, f"A=1\n{line}\nB=2\n")
        remove_key(env, name)
        assert env.read_text() == "A=1\nB=2\n", line
        if dotenv.name_refusal(name) is None:
            env = _env(tmp_path, f"A=1\n{line}\nB=2\n")
            set_key(env, name, NEW)
            assert env.read_text() == f"A=1\nexport {name}='{NEW}'\nB=2\n", line
    for example in examples:  # each line as `connector keys set` writes it, and the whole file, as somebody copies it
        rows = re.findall(r"^(?:#[ \t]*)?[ \t]*((?:export[ \t]+)?([A-Z][A-Z0-9_]*)=[' ]*(.*?)[' ]*)$", example.read_text(), re.M)
        assert rows and [line for line, *_ in rows] == [dotenv.key_line(name, value) for _, name, value in rows]
        env = _env(tmp_path, example.read_bytes())
        names = set(read(env)) | {"KEY"}
        for name in names:
            set_key(env, name, NEW)
        assert read(env) == dict.fromkeys(names, NEW)


def _is_refused(env: Path, call, row: int, *says: str) -> None:
    before = env.read_bytes()
    for only in (True, False):
        message = _refusal(call, check_only=only)
        assert f"line {row} of {env} " in message and "then run the command again" in message
        assert not [part for part in says if part not in message]
        assert "fake" not in message.replace(str(env), "")
    assert env.read_bytes() == before


@pytest.mark.parametrize("content, row", [
    # something else on its row
    ("A=1\nKEY=fake;OTHER=b\n", 2), ("export KEY=fake; . ./other.env\n", 1), ("KEY=fake;;\n", 1), ("KEY=fake fake\n", 1),
    ("A=1\nexport KEY=fake OTHER=b\n", 2), ("KEY=fake | cat\n", 1), ("KEY=`echo fake`\n", 1), ("KEY=$(echo fake)\n", 1),
    ("KEY=$(fake)\n", 1), ("KEY=(fake)OTHER=b\n", 1),
    # more than one row
    ("A=1\nKEY='fake\nfake'\n", 2), ("KEY=fake\\\nfake\n", 1), ("A=1\nKEY='fake\nOTHER=b\n", 2),
    # a row of another statement, or one that some shells take so
    ("OTHER='fake\nKEY=fake\n'\nKEY=fake\n", 2), ("OTHER=b\\\nKEY=fake\n", 2), ("OTHER=b &&\nKEY=fake\n", 2),
    ("OTHER=$(echo fake\nKEY=fake)\n", 2), ("export OTHER=\"${A:-it's}\"\nexport KEY=fake\n", 2),
    ("export OTHER=\"${A:-it's}\"\n\nexport \"KEY\"=fake\n", 3), ("A=1\ncat <<E\nKEY=fake\nE\n", 3),
    ("cat <<E\nfake < fake\nKEY=fake\nE\n", 3), ("OTHER=b\fKEY=fake\n", 1),
    # another way to change it
    ("export KEY=fake\nexport OTHER=b KEY=fake\n", 2), ("OTHER=b KEY=fake\nKEY=fake\n", 1), ("OTHER=b;KEY=fake\n", 1),
    ("KEY=fake\nKEY+=x\n", 2), ("export KEY=fake\n\nexport KEY+=x\n", 3), ("KEY=fake\nKEY[0]=x\n", 2),
    ("KEY=fake\ntrue && KEY=fake\n", 2), ("KEY=fake\ndeclare -x KEY=fake\n", 2), ("KEY=fake\nexport 'KEY=fake'\n", 2),
    ("KEY=fake\nexport $'KEY=fake'\n", 2), ("KEY=fake\nexport \"K\"EY=fake\\\n", 2),
    ("KEY=fake\necho KEY=fake\n", 2), ("KEY=fake\nunset KEY\n", 2), ("KEY=fake\nread -r OTHER KEY\n", 2),
    ("KEY=fake\nprintf -v KEY fake\n", 2), ("KEY=fake\nfor KEY in fake; do\n", 2), ("KEY=fake\n: \"${KEY:=fake}\"\n", 2),
    # inside a block
    ("if true; then KEY=fake; fi\n", 1), ("if false; then\n  KEY=fake\nfi\n", 2), ("f() {\n  KEY=fake\n}\n", 2),
    ("f(){\nKEY=fake\n}\n", 2), ("f () {\nKEY=fake\n}\n", 2), ("function f {\nKEY=fake\n}\n", 2), ("f()\n{\nKEY=fake\n}\n", 3),
])
def test_a_row_that_is_not_the_keys_own_line_is_named_and_left_alone(tmp_path, content, row):
    env = _env(tmp_path, content)
    for call in (lambda **only: set_key(env, "KEY", NEW, **only), lambda **only: remove_key(env, "KEY", **only)):
        _is_refused(env, call, row, "is not a plain KEY=VALUE line of its own")


@pytest.mark.parametrize("line, names", [
    ("KEY=fake&&OTHER=b", "OTHER"), ("KEY=fake||OTHER=b", "OTHER"), ("KEY=fake;OTHER=b", "OTHER"), ("KEY=fake&OTHER=b", "OTHER"),
    ("KEY=fake|OTHER=b", "OTHER"), ("export KEY='fake'&&export OTHER=b # both", "OTHER"), ("KEY= OTHER=b", "OTHER"),
    ("OTHER=(b)KEY=fake", "OTHER"), ("OTHER=(it\\'s)KEY='fake'", "OTHER"), ("export OTHER=b KEY=fake", "OTHER"), ("OTHER=b&&KEY=fake", "OTHER"), ("KEY=fake&&OTHER=b&&THIRD+=c", "OTHER and THIRD"),
    ("KEY=https://h/db?a=1&OTHER=b", "OTHER"), ("KEY=fake&&other=b", "another name"), ("KEY=fake&other=b", "another name"),
    ("KEY=https://h/?a=1&b=2&&other=b", "another name"), ("KEY=fake&&OTHER[0]=b", "OTHER"), ("KEY= FAKEBASE32==", "another name"),
    ("KEY=fake?&&other=b", "another name"), ("KEY=\"fake?\"&other=b", "another name"), ("KEY= FAKEBASE32=", "another name"),
])
def test_a_line_that_sets_another_name_too_is_kept_and_names_it(tmp_path, line, names):
    env = _env(tmp_path, f"A=1\n{line}\n")
    for call in (lambda **only: set_key(env, "KEY", NEW, **only), lambda **only: remove_key(env, "KEY", **only)):
        _is_refused(env, call, 2, f"it sets {names} too; nothing was changed", "give each name a line of its own")
        assert not re.search("delete|FAKE", _refusal(call))


@pytest.mark.parametrize("line", ["KEY=a&&OTHER=b", "KEY=a;OTHER=b", "KEY=a&OTHER=b", "KEY=a|OTHER=b", "KEY= OTHER=b", "KEY=(a)OTHER=b"])
def test_a_shell_does_read_another_name_from_such_a_line(tmp_path, line):
    """So a change that took the whole line would lose that name."""
    folder = tmp_path / "files"
    folder.mkdir()
    (folder / "0.line").write_text(line + "\n")
    found = {shell: _read_by(shell, folder).get("0.line", ["", ""])[1] for shell in SHELLS}
    only_zsh = "a|" in line or "(a)" in line
    assert "b" in found.values() or only_zsh and "zsh" not in SHELLS, found


def test_a_row_below_a_statement_that_goes_on_is_told_where_that_one_starts(tmp_path):
    env = _env(tmp_path, "A=1\nOTHER=\"${A:-it's}\"\nKEY=fake\n")
    assert f"line 3 of {env} has KEY in it" in (message := _refusal(remove_key, env, "KEY"))
    assert "(line 2 above it does not end before it)" in message


@pytest.mark.parametrize("content, row, left", [
    ("A=1\nexport OTHER=b\\", 2, "a backslash or an operator"), ("OTHER=b\\\n", 1, "a backslash or an operator"),
    ("OTHER=b ||\n", 1, "a backslash or an operator"), ("A=1\nOTHER='fake\nTHIRD=c\n", 2, "an open quote"),
    ("OTHER=\"fake\n", 1, "an open quote"), ("OTHER=\"${A:-it's}\"\n", 1, "an open quote"), ("OTHER=$(fake\n", 1, "an open bracket"),
    ("OTHER=${fake\n", 1, "an open bracket"), ("OTHER=(fake\n", 1, "an open bracket"), ("A=1\ncat <<E\nfake\nE\n", 2, "a here-document"),
    ("cat <<E\nfake < fake\nE\n", 1, "a here-document"),
])
def test_a_new_key_never_follows_a_line_that_is_not_finished(tmp_path, content, row, left):
    env = _env(tmp_path, content)
    _is_refused(env, lambda **only: set_key(env, "KEY", NEW, **only), row, f"is not finished: it has {left}", "or delete the line")
    remove_key(env, "KEY")  # nothing to add, so nothing to refuse
    assert env.read_text() == content


@pytest.mark.parametrize("many", [" ", "#", "${#", "?", " ?", "'", '"', "\\", "a"])
def test_a_long_line_for_the_key_is_read_without_a_wait(tmp_path, many):
    """Whether it can go or is refused."""
    env = _env(tmp_path, f"KEY={many * (200_000 // len(many))}x y\n")
    began = time.monotonic()
    with suppress(CommandFailure):
        remove_key(env, "KEY")
    assert time.monotonic() - began < 20


@pytest.mark.parametrize("line", [SAVED.decode(), ""], ids=["set", "removed"])
def test_a_result_that_still_sets_the_key_elsewhere_is_never_written(tmp_path, monkeypatch, line):
    """The last look at the new content, for a mistake in how the statements were told apart."""
    env = _env(tmp_path, "KEY=fake\n")
    monkeypatch.setattr(dotenv, "_statements", lambda text: iter([(1, "KEY", ["KEY"], ""), (1, "=fake\n", ["=fake"], "")]))
    message = _refusal(set_key, env, "KEY", NEW) if line else _refusal(remove_key, env, "KEY")
    assert f"{env} would still set KEY on another line; nothing was changed" in message
    assert env.read_text() == "KEY=fake\n" and _names(tmp_path) == [".env", ".env.lock"]


@pytest.mark.parametrize("strange", ["for reference see the wiki", "it is = strange", "fi", "}", ")", "{", "if", "<<<", "export",
                                     "!", "1=2", "\\", "=", "a'b'c\\'", "case x in", "\x0c", "OTHER=b &", "OTHER=(a", "it's", "export OTHER='f(x)KEY=1'",
                                     'OTHER="a\\"b)KEY=x"'])
def test_a_strange_line_never_stops_the_replacement_of_a_key_above_it(tmp_path, strange):
    env = _env(tmp_path, f"KEY=old\n{strange}\n")
    set_key(env, "KEY", NEW)
    assert env.read_text() == SAVED.decode() + strange + "\n"


@pytest.mark.parametrize("strange", ["for reference see the wiki", "it is = strange", "fi", "}", ")", "{", "if", "<<<", "export",
                                     "!", "1=2", "=", "case x in", "\x0c", "OTHER=b &", "echo KEY", "export KEY"])
def test_a_strange_line_that_ends_never_stops_a_new_key(tmp_path, strange):
    env = _env(tmp_path, strange + "\n")
    set_key(env, "KEY", NEW)
    set_key(env, "KEY", OLD)
    assert env.read_text() == f"{strange}\nexport KEY='{OLD}'\n"


ROWS = r"""
KEY=v|export KEY=v|  export  KEY='v w'|KEY="v;w" # note|KEY=|KEY=v;|KEY = v|KEY=v w|KEY+=v|export KEY+=v|KEY[0]=v
OTHER=b|export OTHER=b KEY=older|OTHER=b KEY=older|OTHER=b KEY=older true|KEY=older true|OTHER='a^KEY=x^b'
export OTHER="a^KEY=x^$(echo "KEY=y")"|OTHER=$(echo 'a^KEY=x^b'; KEY=z)|OTHER=`KEY=q; echo it`|echo KEY=x|# it's KEY=x|#
OTHER='it'\''s'|OTHER=$'it\'s^'|THIRD="it's"|if true; then|if false; then|fi|{|}|f() {|unset KEY|export KEY|declare KEY=d
export 'KEY=q'|export "KEY"=q|typeset -x KEY=t|(KEY=s)|THIRD=(a KEY=b)|THIRD=${A:-KEY=x}|! true|for A in 1 2; do|done
case x in|x) KEY=c ;;|x) A=1 ;;|esac|KEY='v|'|THIRD="|"|KEY=a\ b|THIRD=a\|OTHER=b # x \|A=#x|A=x#'y'|export A=1 B|true|false
KEY=v>/dev/null|A=1 KEY=2 export OTHER=q|A=1 export KEY=2|export OTHER="${A:-it's}"|THIRD=${A:-it's}|OTHER="${A:-'x y'}"
KEY=<tok>|KEY=h?a=1&b=2|KEY= old|KEY= THIRD=c|f(){|f () {|function g {|f|g|cat <<E^KEY=h^E|cat <<E^it's^E|OTHER=$(cat <<E^KEY=h it's^E^)
read KEY|for KEY in q; do|printf -v KEY q|: "${KEY:=d}"|: ${KEY=d}|OTHER=$(echo b # it's^)|OTHER="$(echo 'x y')"|THIRD=a<<b
cat <<E^a < b^E|cat <<E^<^KEY=h^E|cat <<E^<<^E|KEY=(a)OTHER=b|KEY=v&&OTHER=b|KEY=v&&OTHER=b|THIRD=(c)KEY=v|KEY="v"|THIRD=c
""".strip().replace("\n", "|").split("|")
JOINS = ["\n"] * 14 + ["; ", " ", " && ", " || ", "\\\n", "\n\n", " | ", " & ", "\r\n", "", ";", "&&", "||", "|", "&"]


def test_random_files_read_the_same_but_for_the_key(tmp_path):
    """Whatever the writer accepts, a real shell reads the new key, or none, and every other name as before."""
    chance, folder = random.Random(3401), tmp_path / "files"
    folder.mkdir()
    for number in range(600):
        content = "".join(chance.choice(ROWS).replace("^", "\n") + chance.choice(JOINS) for _ in range(chance.randrange(1, 7)))
        (folder / f"{number}.before").write_bytes(content.encode())
        (folder / f"{number}.probe").write_bytes(content.encode() + b"\nexport KEY=probe\n")
        for state, line in (("set", SAVED.decode()), ("removed", "")):
            try:
                changed = dotenv._with_line(content.encode(), "KEY", line, tmp_path / ".env")
            except CommandFailure:
                continue
            (folder / f"{number}.{state}").write_bytes(changed)
    for shell in SHELLS:
        found, compared = _read_by(shell, folder), 0
        for changed in (*folder.glob("*.set"), *folder.glob("*.removed")):
            number, state = changed.name.split(".")
            content, before = (folder / f"{number}.before").read_bytes(), found.get(f"{number}.before")
            if before is None or found.get(f"{number}.probe", [""])[0] != "probe" or shell == "dash" and b"$'" in content:
                continue  # the shell itself stops somewhere in that file, or does not know that quote
            compared += 1
            assert changed.name in found, (shell, state, content)
            value, *others = found[changed.name]
            assert others == before[1:], (shell, state, content)
            assert value == NEW if state == "set" else value in ("", "<unset>"), (shell, state, content)
        assert compared > 80, shell


# --- what is refused ---------------------------------------------------------


@pytest.mark.parametrize("value, says", [
    ("fake'secret", "single quote"), ("fake\nsecret", "printable"), ("fake\tsecret", "printable"),
    ("fakes\xe9cret", "printable"), ("fake\x7fsecret", "printable"), ("fake\0secret", "printable"),
], ids=["quote", "newline", "tab", "accent", "delete", "nul"])
def test_a_value_outside_the_grammar_is_refused_without_being_shown(tmp_path, value, says):
    env = _env(tmp_path)
    before = env.read_bytes()
    for only in (True, False):
        message = _refusal(set_key, env, "KEY", value, check_only=only)
        assert says in message and "KEY" in message
        assert "fake" not in message and "cret" not in message
    assert env.read_bytes() == before and _names(tmp_path) == [".env"]


@pytest.mark.parametrize("name", ["", "my_key", "9KEY", "MY-KEY", "KEY\n", "FOO;ls", "8888888:AAAAAAAAAAAAAAAAAAAA"],
                         ids=["empty", "lowercase", "digit", "hyphen", "newline", "semicolon", "a-token"])
def test_a_name_outside_the_grammar_is_refused_without_being_repeated(tmp_path, name):
    env = _env(tmp_path)
    for call in ((set_key, env, name, NEW), (remove_key, env, name), (set_key_file, tmp_path, "crew", name, b"x")):
        message = _refusal(*call)
        assert "capital letters" in message and (not name.strip() or name.strip() not in message)
    assert _names(tmp_path) == [".env"]


TAKEN_BY_A_SHELL = {"bash": "DIRSTACK RANDOM", "zsh": "COLUMNS ERRNO FUNCNEST HISTCHARS HISTSIZE KEYBOARD_HACK KEYTIMEOUT "
                                                  "LINES LISTMAX MAILCHECK RANDOM SAVEHIST SHLVL TRY_BLOCK_ERROR "
                                                  "TRY_BLOCK_INTERRUPT USERNAME WATCH ZSH_EVAL_CONTEXT ZSH_SUBSHELL"}


@pytest.mark.parametrize("shell", TAKEN_BY_A_SHELL)
def test_a_name_that_a_shell_keeps_for_itself_is_reserved(tmp_path, shell):
    """A session would not find the saved value under it."""
    for name in TAKEN_BY_A_SHELL[shell].split():
        assert name in _refusal(set_key, tmp_path / ".env", name, NEW, check_only=True)
        if not shutil.which(shell):
            continue
        found = subprocess.run([shell, "-c", f"export {name}='{NEW}'; env"], env=constructed_env(), capture_output=True, text=True)
        assert f"{name}={NEW}" not in found.stdout.splitlines(), name


def test_a_reserved_name_is_refused_and_can_be_removed(tmp_path):
    env = _env(tmp_path, "PATH=/nowhere\nKEY=1\n")
    for name in ("PATH", "HOME", "UID", "BOT_DIR", "FLEET_ROOT", "PROJECT_TIER_SHOP", "BRIEFING_SECTIONS_AM",
                 "CLAUDE_BIN", "_LIB_COMMON_LOADED", "_LC_TMPDIR", "SECONDS", "CLAUDLOBBY_FLEET"):
        assert name in _refusal(set_key, env, name, "x", check_only=True)
        assert name in _refusal(set_key, env, name, "x")
    assert env.read_text() == "PATH=/nowhere\nKEY=1\n"
    remove_key(env, "PATH")
    assert env.read_text() == "KEY=1\n"


def test_every_name_bot_conf_sets_is_reserved():
    """Read from the code that writes bot.conf, so a name added there and not here fails."""
    writers = (composer.compose_bot_conf, boot.bot_conf_lines, composer._bot_identity_lines,
               composer._fleet_identity_lines, composer._operating_policy_lines)
    code = "\n".join(line for owner in writers
                     for line in inspect.getsource(owner).splitlines() if not line.lstrip().startswith("#"))
    names = set(re.findall(r"""["'](?:export )?([A-Z][A-Z0-9_]*)=""", code)) | set(HEADLESS_TRIM_VARS)
    names |= set(re.findall(r'"([A-Z][A-Z0-9_]+)"', inspect.getsource(context.native_environment)))
    # bot.conf only repeats what a .env file says about these two.
    names -= {"PLANE_EMIT_DISABLED", "SESSION_RESUME_COMMAND"}
    assert len(names) > 50 and {"BOT_DIR", "FLEET_NAME", "MCP_TIMEOUT", "CLAUDLOBBY_CLI"} <= names  # the read works
    assert not {name for name in names if dotenv.name_refusal(name) is None}
    made = set(re.findall(r"([A-Z_]+_)\{", code))
    assert {"PROJECT_TIER_", "PROJECT_REPOS_", "BRIEFING_SECTIONS_", "MODEL_STRATEGY_"} <= made
    assert not {prefix for prefix in made if dotenv.name_refusal(prefix + "X") is None}


def test_every_program_and_place_the_launch_reads_is_reserved():
    """Read from the scripts a launch runs, so a name added there and not in dotenv.py fails."""
    code = "\n".join(line for script in ("start-bot.sh", "lib-common.sh", "runtime-admission.sh")
                     for line in (SCRIPTS / script).read_text().splitlines() if not line.lstrip().startswith("#"))
    names = {name for name in re.findall(r"\$\{?!?([A-Z_][A-Z0-9_]*)", code) if name.startswith("_") or
             re.search(r"(^|_)(BIN|CLI|CONF|DIR|FILE|HOME|LIB|PATH|PREFIXES|PYTHON|ROOT|SOCKET)$", name)}
    assert {"CLAUDE_BIN", "TMUX_BIN", "SYSCTL_BIN", "_LIB_COMMON_LOADED", "_LC_TMPDIR", "XDG_CACHE_HOME"} <= names  # the read works
    assert not {name for name in names if dotenv.name_refusal(name) is None}


def test_the_librarys_own_key_names_are_not_reserved():
    names = {name for source in (REPO / "library" / "connectors").glob("*/connector.yaml")
             for name in re.findall(r"\$\{([A-Z][A-Z0-9_]*)", source.read_text())}
    names |= set(re.findall(r"^#? ?export ([A-Z][A-Z0-9_]*)=", (REPO / ".env.example").read_text(), re.M))
    names -= {"FLEET_ROOT", "CLAUDLOBBY_ROOT", "BOT_DIR", "HOME", "TELEGRAM_GROUP_CHAT_ID"}  # places and settings, not keys
    assert "GITHUB_PAT" in names
    assert not {name for name in names | {"CLAUDE_CODE_OAUTH_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN_WORKER"}
                if dotenv.name_refusal(name)}


@pytest.mark.parametrize("only", [True, False], ids=["check-only", "for-real"])
def test_a_file_the_writer_may_not_replace_is_refused_and_untouched(tmp_path, monkeypatch, only):
    target = _env(tmp_path)
    folder = tmp_path / "bot"
    folder.mkdir()
    env = folder / ".env"
    env.symlink_to(target)
    message = _refusal(set_key, env, "KEY", NEW, check_only=only)
    assert f"{env} is a symlink to {target.resolve()}; left unchanged" in message
    assert f"make the change in {target.resolve()} yourself, or replace the link" in message
    assert env.is_symlink() and target.read_text() == f"export KEY='{OLD}'\n"
    env.unlink()
    os.link(target, env)
    assert "hard link" in (message := _refusal(set_key, env, "KEY", NEW, check_only=only)) and "a file of its own" in message
    assert env.samefile(target) and target.read_text() == f"export KEY='{OLD}'\n"
    env.unlink()
    env.mkdir()
    assert "not a regular file" in _refusal(set_key, env, "KEY", NEW, check_only=only)
    env.rmdir()
    assert "missing" in _refusal(set_key, folder / "gone" / ".env", "KEY", NEW, check_only=only)
    assert _names(folder) == []
    with monkeypatch.context() as patched:
        patched.setattr(os, "geteuid", lambda: os.getuid() + 1)
        assert "another account" in _refusal(set_key, target, "KEY", NEW, check_only=only)
    assert target.read_text() == f"export KEY='{OLD}'\n"


def _a_folder(lock):
    lock.mkdir()


def _a_link(lock):
    lock.symlink_to("elsewhere")


@pytest.mark.parametrize("make", [_a_folder, _a_link])
def test_a_lock_file_that_cannot_be_opened_is_named(tmp_path, make):
    env, lock = _env(tmp_path), tmp_path / ".env.lock"
    make(lock)
    for only in (True, False):
        for call in (lambda **k: set_key(env, "KEY", NEW, **k), lambda **k: remove_key(env, "KEY", **k)):
            message = _refusal(call, check_only=only)
            assert f"{lock} cannot be opened (" in message and ".env was not changed" in message
            assert "make it an empty file this account owns, or delete it" in message
    assert env.read_text() == f"export KEY='{OLD}'\n" and _names(tmp_path) == [".env", ".env.lock"]


def test_check_only_passes_and_changes_nothing(tmp_path):
    env = _env(tmp_path, "KEY=old\n")
    env.chmod(0o644)
    before = env.stat()
    set_key(env, "KEY", NEW, check_only=True)
    remove_key(env, "KEY", check_only=True)
    set_key(tmp_path / "new.env", "KEY", NEW, check_only=True)
    after = env.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_ctime_ns) == (before.st_ino, before.st_mtime_ns, before.st_ctime_ns)
    assert _names(tmp_path) == [".env"]


def test_the_last_check_runs_right_before_the_rename_and_can_stop_it(tmp_path):
    env = _env(tmp_path)
    seen = []

    def stop():
        copy, = tmp_path.glob(".env.tmp-*")
        assert copy.read_bytes() == SAVED and stat.S_IMODE(copy.stat().st_mode) == 0o600
        assert env.read_text() == f"export KEY='{OLD}'\n"
        assert subprocess.run([sys.executable, "-c", TRY_LOCK, str(tmp_path / ".env.lock")]).returncode == 7  # held
        seen.append("ran")
        raise PermissionError("not today")

    before = env.stat()
    with pytest.raises(PermissionError, match="not today"):
        set_key(env, "KEY", NEW, last_check=stop)
    assert seen == ["ran"] and env.read_text() == f"export KEY='{OLD}'\n"
    assert (env.stat().st_ino, env.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert _names(tmp_path) == [".env", ".env.lock"]
    set_key(env, "KEY", NEW, last_check=lambda: seen.append("passed"))
    assert seen == ["ran", "passed"] and env.read_bytes() == SAVED


def test_the_last_check_also_runs_when_the_line_is_already_there_and_never_in_a_check_only_call(tmp_path):
    env = _env(tmp_path, SAVED)

    def stop():
        raise PermissionError("not today")

    set_key(env, "KEY", NEW, check_only=True, last_check=stop)
    with pytest.raises(PermissionError):
        set_key(env, "KEY", NEW, last_check=stop)


def _edited(env):
    with env.open("ab") as stream:
        stream.write(b"MINE=1\n")


def _replaced(env):
    copy = env.with_name("mine")
    copy.write_text("MINE=1\n")
    copy.replace(env)


def _linked(env):
    env.rename(env.with_name("real"))
    env.symlink_to("real")


@pytest.mark.parametrize("change, says", [
    (_edited, "changed while it was being updated; nothing was saved run the command again"),
    (_replaced, "changed while it was being updated"), (Path.unlink, "changed while it was being updated"),
    (_linked, "is a symlink to"), (lambda env: os.link(env, env.with_name("second")), "hard link"),
], ids=["edited", "replaced", "deleted", "symlink", "hard-link"])
def test_a_file_that_changes_after_it_was_read_is_refused(tmp_path, change, says):
    """An editor saves the file between the writer's read and its rename."""
    env = _env(tmp_path)
    found = {}

    def save():
        change(env)
        found.update({name: (tmp_path / name).read_bytes() for name in _names(tmp_path) if ".tmp-" not in name})

    assert says in _refusal(set_key, env, "KEY", NEW, last_check=save)
    found[".env.lock"] = b""  # let go
    assert {name: (tmp_path / name).read_bytes() for name in _names(tmp_path)} == found
    assert env.is_symlink() == (change is _linked)


TRY_LOCK = """
import fcntl, sys
with open(sys.argv[1], "r+") as lock:
    try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: sys.exit(7)
"""


# --- one step ----------------------------------------------------------------


def _fail_write(monkeypatch):
    real = os.fdopen

    class Full:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stream.close()

        def write(self, content):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fdopen", lambda fd, *a, **k: Full(real(fd, *a, **k)))


def _fail_sync(monkeypatch):
    def fsync(fd):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(os, "fsync", fsync)


def _fail_read_back(monkeypatch):
    real = os.fsync

    def fsync(fd):
        real(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode):
            os.pwrite(fd, b"X", 0)  # the disk holds something else than what was written

    monkeypatch.setattr(os, "fsync", fsync)


def _fail_rename(monkeypatch):
    def replace(source, target):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(os, "replace", replace)


@pytest.mark.parametrize("fail", [_fail_write, _fail_sync, _fail_read_back, _fail_rename],
                         ids=["write", "sync", "read-back", "rename"])
def test_a_failed_replacement_leaves_the_old_key_and_nothing_else(tmp_path, monkeypatch, fail):
    env = _env(tmp_path, f"A=1\nexport KEY='{OLD}'\n")
    before = env.stat()
    with monkeypatch.context() as patched:
        fail(patched)
        with pytest.raises(OSError) as caught:
            set_key(env, "KEY", NEW)
    assert NEW not in str(caught.value) and OLD not in str(caught.value)
    assert env.read_text() == f"A=1\nexport KEY='{OLD}'\n"
    assert (env.stat().st_ino, env.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert _names(tmp_path) == [".env", ".env.lock"]
    assert (tmp_path / ".env.lock").read_bytes() == b""
    set_key(env, "KEY", NEW)  # and the next try works
    assert read(env) == {"A": "1", "KEY": NEW}


def test_a_folder_that_cannot_be_synced_is_reported_by_the_files_name(tmp_path, monkeypatch, caplog):
    env = _env(tmp_path)

    def fail(path):
        raise OSError(5, "Input/output error", str(path.parent))

    monkeypatch.setattr(dotenv, "_sync_parent", fail)
    set_key(env, "KEY", NEW)
    assert env.read_bytes() == SAVED
    assert [record.getMessage() for record in caplog.records] == [
        ".env: written, but its folder could not be synced: Input/output error"]


def _child(code: str, *args) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code, *map(str, args)], cwd=REPO, stdin=subprocess.PIPE,
                            env=constructed_env(PYTHONPATH=REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_a_writer_killed_before_the_rename_leaves_the_old_file_whole(tmp_path):
    env = _env(tmp_path)
    child = _child("""
import os, signal, sys
from pathlib import Path
from claudlobby.dotenv import set_key
os.replace = lambda *a: os.kill(os.getpid(), signal.SIGKILL)
set_key(Path(sys.argv[1]), "KEY", "fake-killed-key")
""", env)
    _, errors = child.communicate(timeout=60)
    assert child.returncode == -signal.SIGKILL, errors
    assert env.read_text() == f"export KEY='{OLD}'\n"
    leftover, = tmp_path.glob(".env.tmp-*")
    assert stat.S_IMODE(leftover.stat().st_mode) == 0o600
    set_key(env, "KEY", NEW)  # the dead writer's lock is free, and its leftover goes
    assert env.read_bytes() == SAVED
    assert _names(tmp_path) == [".env", ".env.lock"]


def test_only_the_writers_own_leftovers_are_removed(tmp_path):
    env = _env(tmp_path)
    for name in (".env.tmp-notes", ".env.tmp-my_notes", ".env.tmp-claudlobby-notes", ".env.tmp-claudlobby-ab12_xyz"):
        (tmp_path / name).write_text("kept")
    set_key(env, "KEY", NEW)
    assert _names(tmp_path) == [".env", ".env.lock", ".env.tmp-claudlobby-notes", ".env.tmp-my_notes", ".env.tmp-notes"]


@pytest.fixture
def stopped_writer(tmp_path):
    """A writer of ``.env`` that is stopped, as by Ctrl-Z, with the lock in its hand."""
    env = _env(tmp_path, "OTHER=b\n")
    child = _child("""
import sys
from pathlib import Path
from claudlobby.dotenv import edit
def change(before):
    print("ready", flush=True)
    sys.stdin.read()
    return before + b"THEIRS=1\\n"
edit(Path(sys.argv[1]), change)
""", env)
    assert child.stdout.readline() == "ready\n"
    child.send_signal(signal.SIGSTOP)
    yield env, child
    child.kill()
    child.communicate()


def _let_go(child):
    child.send_signal(signal.SIGCONT)
    _, errors = child.communicate(timeout=60)
    assert child.returncode == 0, errors


def test_a_wait_names_the_holder_once_and_can_be_ended(stopped_writer):
    env, child = stopped_writer
    heard = []

    def waiting(line):
        heard.append(line)
        if len(heard) == 3:
            raise InterruptedError("cancelled")

    for call in (lambda: set_key(env, "KEY", NEW, waiting=waiting), lambda: remove_key(env, "OTHER", waiting=waiting)):
        heard.clear()
        with pytest.raises(InterruptedError, match="cancelled"):
            call()
        assert heard == [f".env is being changed by process {child.pid}; waiting for it to finish", "", ""]
        assert env.read_text() == "OTHER=b\n" and _names(env.parent) == [".env", ".env.lock"]


def test_a_wait_ends_when_the_lock_is_let_go(stopped_writer, capsys, monkeypatch):
    env, child = stopped_writer
    heard = []

    def waiting(line):
        heard.append(line)
        if not line:
            _let_go(child)

    set_key(env, "KEY", NEW, waiting=waiting)
    assert len(heard) == 2 and env.read_bytes() == b"OTHER=b\nTHEIRS=1\n" + SAVED
    assert (env.parent / ".env.lock").read_bytes() == b"" and capsys.readouterr() == ("", "")


def test_a_wait_is_said_on_stderr_when_nobody_listens(stopped_writer, capsys, monkeypatch):
    env, child = stopped_writer
    # dotenv's own clock only: subprocess sleeps too, while it waits for the writer to exit.
    monkeypatch.setattr(dotenv, "time", types.SimpleNamespace(sleep=lambda seconds: _let_go(child)))
    set_key(env, "KEY", NEW)
    assert capsys.readouterr() == ("", f".env is being changed by process {child.pid}; waiting for it to finish\n")
    assert env.read_bytes() == b"OTHER=b\nTHEIRS=1\n" + SAVED


def test_writers_at_once_all_land(tmp_path):
    env = _env(tmp_path, "# kept\nKEY=old\n")
    children = [_child("""
import sys
from pathlib import Path
from claudlobby.dotenv import set_key
for turn in range(15):
    set_key(Path(sys.argv[1]), f"KEY_{sys.argv[2]}_{turn}", sys.argv[2])
    set_key(Path(sys.argv[1]), "KEY", sys.argv[2])
""", env, writer) for writer in range(4)]
    for child in children:
        _, errors = child.communicate(timeout=120)
        assert child.returncode == 0, errors
    saved = read(env)
    assert saved.pop("KEY") in {"0", "1", "2", "3"}
    assert saved == {f"KEY_{writer}_{turn}": str(writer) for writer in range(4) for turn in range(15)}
    assert env.read_text().startswith("# kept\nexport KEY='") and env.read_text().count("export KEY=") == 1


# --- every reader takes what was written -------------------------------------

LOCALES = ("C", "en_US.UTF-8", "C.UTF-8")  # bash keeps C for one the computer does not have
DUMP = "import json, os, sys; json.dump(dict(os.environ), open(sys.argv[1], 'w'))"


def _environment(tmp_path: Path, shell: str, script: str, *args, **env) -> dict[str, str]:
    """What a program started at the end of ``script`` finds in its environment."""
    out = tmp_path / f"{shell}.json"
    done = subprocess.run([shell, "-c", script + '\n"$PYTHON" -c "$DUMP" "$OUT"\n', "_", *map(str, args)], cwd=tmp_path,
                          env=constructed_env(PYTHON=sys.executable, DUMP=DUMP, OUT=out, **env),
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert "disallowed" not in done.stderr and "invalid" not in done.stderr
    return json.loads(out.read_text())


def test_every_value_in_the_grammar_reads_the_same_everywhere(tmp_path):
    letters = [chr(code) for code in range(0x20, 0x7F) if chr(code) != "'"]
    chance = random.Random(3401)
    values = ["", " ", "\\", '"', "#", "a # b", "~/x", "$HOME", "${HOME}", "!!", "=", "a=b", "export X=1", " both ends ",
              "".join(letters), *SHELL_CHARACTERS.values(), *letters]
    values += ["".join(chance.choices(letters, k=chance.randrange(1, 60))) for _ in range(60)]
    saved = {f"KEY_{number}": value for number, value in enumerate(values)}
    env = tmp_path / ".env"
    for name, value in saved.items():
        set_key(env, name, value)
    assert read(env) == saved
    launch = f'set -euo pipefail\n. "{LIB_COMMON}"\nparse_env_file "$1"'
    readers = {f"parse_env_file in {locale}": _environment(tmp_path, "bash", launch, env, LC_ALL=locale) for locale in LOCALES}
    readers |= {shell: _environment(tmp_path, shell, 'set -e\n. "$1"', env) for shell in SHELLS}
    for reader, found in readers.items():
        assert {name: found.get(name) for name in saved} == saved, reader
    assert not (tmp_path / "pwned").exists()


@pytest.mark.parametrize("locale", LOCALES)
@pytest.mark.parametrize("line", ["export KEY='a;b' # note", "export KEY=a;b", 'export KEY="a;b"', " export KEY='a;b'", "KEY='a;b'",
                                  "export key='a;b'", "export KEY='a;b' ", "export KEY='a''b;'", "export KEY='caf\u00e9;'",
                                  b"export KEY='caf\xe9;'", b"KEY=caf\xe9;touch pwned", b"KEY=caf\xe9`touch pwned`",
                                  b"KEY=caf\xe9$(touch pwned)", b"KEY=\xe9|tee pwned"])
def test_only_the_exact_form_is_taken_as_text_by_the_launch(tmp_path, line, locale):
    env = _env(tmp_path, line if isinstance(line, bytes) else line + "\n")
    done = subprocess.run(["bash", "-c", f'. "{LIB_COMMON}"; parse_env_file "$1"; printf "<%s>" "${{KEY-unset}}"', "_", str(env)],
                          env=constructed_env(LC_ALL=locale), capture_output=True, text=True, timeout=60)
    assert done.stdout == "<unset>" and "disallowed shell syntax" in done.stderr


@pytest.mark.parametrize("locale", LOCALES)
def test_a_value_with_a_byte_that_is_not_utf8_reaches_the_launch(tmp_path, locale):
    env = _env(tmp_path, b"KEY=\xe9a\xe9\n")
    done = subprocess.run(["bash", "-c", f'. "{LIB_COMMON}"; parse_env_file "$1"; printf "<%s>" "${{KEY-unset}}"', "_", str(env)],
                          env=constructed_env(LC_ALL=locale), capture_output=True, timeout=60)
    assert done.stdout == b"<\xe9a\xe9>" and b"parse_env_file" not in done.stderr


# --- the environment a bot gets ----------------------------------------------


def _start_bot_lines(first: str, last: str) -> str:
    lines = (SCRIPTS / "start-bot.sh").read_text().splitlines()
    start = lines.index(first)
    return "\n".join(lines[start:lines.index(last, start) + 1]) + "\n"


@pytest.mark.parametrize("shell", [shell for shell in SHELLS if shell != "dash"])  # the shells a session runs in
def test_a_saved_key_reaches_a_bot_through_every_level(tmp_path, shell):
    """From set_key to a program the bot's session starts, through the lines start-bot.sh itself runs."""
    home, root = tmp_path / "home", tmp_path / "root"
    fleet = root / "local" / "crew"
    bot = fleet / "runtime" / "bots" / "solo"
    bot.mkdir(parents=True)
    home.mkdir()
    (bot / "bot.conf").write_text(f"CLAUDLOBBY_ROOT='{root}'\nFLEET_ROOT='{fleet}'\nFLEET_NAME=crew\nBOT_DIR='{bot}'\n"
                                  "TELEGRAM_TOKEN_ENV_NAME=TELEGRAM_TOKEN_SOLO\n")
    levels = dict(zip((home, root, fleet, bot), SHELL_CHARACTERS.items()))
    keys = {}
    for folder, (character, text) in levels.items():
        keys[f"KEY_{character.upper()}"] = f"fake-{text}-key"
        set_key(folder / ".env", f"KEY_{character.upper()}", keys[f"KEY_{character.upper()}"])
        set_key(folder / ".env", "KEY_EVERYWHERE", f"{character}{text}")
    keys["KEY_EVERYWHERE"] = f"semicolon{SHELL_CHARACTERS['semicolon']}"  # the bot's own level wins
    keys["TELEGRAM_TOKEN_SOLO"] = "8888888:" + "".join(SHELL_CHARACTERS.values())
    set_key(fleet / ".env", "TELEGRAM_TOKEN_SOLO", keys["TELEGRAM_TOKEN_SOLO"])

    launch = 'set -euo pipefail\n. "$1"\nload_bot_conf "$2"\n' + _start_bot_lines("source_env_tiered", "source_env_tiered")
    launch += _start_bot_lines('BOT_ENV_FILE="$BOT_DIR/.tmux-env"', "TGTOKEOF")
    launcher = _environment(tmp_path, "bash", launch, LIB_COMMON, bot, HOME=home)
    session = _environment(tmp_path, shell, '. "$1"', bot / ".tmux-env", HOME=home)
    for found in (launcher, session):
        assert {name: found.get(name) for name in keys} == keys
    assert session["TELEGRAM_BOT_TOKEN"] == keys["TELEGRAM_TOKEN_SOLO"]
    assert not list(tmp_path.rglob("pwned"))


@pytest.mark.parametrize("shell", [shell for shell in SHELLS if shell != "dash"])
def test_a_line_that_stops_the_shell_leaves_a_key_below_it_to_a_less_specific_level(tmp_path, shell):
    """Why ``connector keys set`` names such a line only when another level has the key too
    (``connector_changes._unread``). start-bot.sh exports what its own reader takes, row by row,
    past the line. The session's shell then reads each level again and stops at it, so the last word is
    the less specific level's where that has the name, and otherwise the first reading stands."""
    home, root = tmp_path / "home", tmp_path / "root"
    fleet = root / "local" / "crew"
    bot = fleet / "runtime" / "bots" / "solo"
    bot.mkdir(parents=True)
    home.mkdir()
    (bot / "bot.conf").write_text(f"CLAUDLOBBY_ROOT='{root}'\nFLEET_ROOT='{fleet}'\nFLEET_NAME=crew\nBOT_DIR='{bot}'\n")
    _env(fleet, "OTHER=<your-token>\nexport ALONE='fleet'\nexport TWICE='fleet'\n")
    _env(home, "export TWICE='host'\n")
    launch = 'set -euo pipefail\n. "$1"\nload_bot_conf "$2"\n' + _start_bot_lines("source_env_tiered", "source_env_tiered")
    launch += _start_bot_lines('BOT_ENV_FILE="$BOT_DIR/.tmux-env"', "TGTOKEOF")
    launcher = _environment(tmp_path, "bash", launch, LIB_COMMON, bot, HOME=home)
    # A new tmux server starts with the launcher's environment.
    session = _environment(tmp_path, shell, '. "$1"', bot / ".tmux-env", HOME=home,
                           **{name: launcher[name] for name in ("ALONE", "TWICE")})
    assert (launcher["ALONE"], launcher["TWICE"]) == ("fleet", "fleet")
    assert (session["ALONE"], session["TWICE"]) == ("fleet", "host")


@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")
@pytest.mark.parametrize("shell", [shell for shell in SHELLS if shell != "dash"])
def test_a_start_in_a_tmux_server_that_was_still_running_gives_what_a_fresh_start_gives(tmp_path, shell):
    """A tmux server keeps the environment it was started with, so what the files say by now comes to its next session
    from that session's shell alone (#1664): the names and values of a fresh start, no more and no fewer."""
    home, root = tmp_path / "home", tmp_path / "root"
    fleet = root / "local" / "crew"
    bot = fleet / "runtime" / "bots" / "solo"
    bot.mkdir(parents=True)
    home.mkdir()
    (bot / "bot.conf").write_text(f"CLAUDLOBBY_ROOT='{root}'\nFLEET_ROOT='{fleet}'\nFLEET_NAME=crew\nBOT_DIR='{bot}'\n")
    launch = 'set -euo pipefail\n. "$1"\nload_bot_conf "$2"\n' + _start_bot_lines("source_env_tiered", "source_env_tiered")
    launch += _start_bot_lines('BOT_ENV_FILE="$BOT_DIR/.tmux-env"', "TGTOKEOF") + 'bot_tmux "$3" new-session -d -s "$4" "$5"\n'

    def start(server: str, session: str) -> dict[str, str]:
        out = tmp_path / f"{server}-{session}.json"
        dump = shlex.join([sys.executable, "-c", DUMP, f"{out}.part"])
        inside = f"{shlex.join(['.', str(bot / '.tmux-env')])}; {dump}; {shlex.join(['mv', f'{out}.part', str(out)])}; exec sleep 600"
        subprocess.run(["bash", "-c", launch, "_", str(LIB_COMMON), str(bot), server, session, shlex.join([shell, "-c", inside])],
                       env=env, check=True, capture_output=True, timeout=120)
        end = time.monotonic() + 120
        while not out.exists():
            assert time.monotonic() < end, f"no session in {server}"
            time.sleep(0.05)
        return {name: value for name, value in json.loads(out.read_text()).items() if name not in ("TMUX", "TMUX_PANE")}

    with TemporaryDirectory(dir="/tmp") as folder:  # a socket's path has to be short
        env = constructed_env(HOME=home, TMUX_TMPDIR=folder)
        try:
            _env(home, "KEPT=host\nCHANGED=before\n")
            assert start("old", "first")["CHANGED"] == "before"
            _env(home, "KEPT=host\nCHANGED=after\nEMPTY=full\nOVER=host\n")
            _env(root, "export WITH=export\nQUOTED=\"a b\"\n")
            _env(fleet, "SEVERAL='a;b|c'\nOVER=fleet\n")
            _env(bot, "EMPTY=\nBLANK=\nOVER=bot\n")
            again, fresh = start("old", "again"), start("new", "again")
        finally:
            for server in ("old", "new"):
                subprocess.run(["tmux", "-L", server, "kill-server"], env=env, capture_output=True, timeout=30)
    assert again == fresh
    wanted = {"KEPT": "host", "CHANGED": "after", "WITH": "export", "QUOTED": "a b", "SEVERAL": "a;b|c", "EMPTY": "", "BLANK": "",
              "OVER": "bot"}
    assert {name: fresh.get(name) for name in wanted} == wanted


# --- keys that are files -----------------------------------------------------


def test_a_key_file_is_private_and_each_save_has_its_own(tmp_path, monkeypatch):
    monkeypatch.setattr(dotenv, "datetime", types.SimpleNamespace(now=lambda: datetime(2026, 12, 24, 7, 15, 30)))
    body = b"-----BEGIN FAKE KEY-----\nit's \xff\n-----END FAKE KEY-----\n"
    old_umask = os.umask(0)
    try:
        path = set_key_file(tmp_path, "crew", "GITHUB_APP_KEY", body)
        mine = set_key_file(tmp_path, "crew", "GITHUB_APP_KEY", b"mine", bot="solo")
    finally:
        os.umask(old_umask)
    keys = tmp_path / "state" / "keys"
    one = "GITHUB_APP_KEY.2026-12-24-071530"
    assert path == keys / "crew" / one and mine == keys / "crew" / "solo" / one
    assert path.read_bytes() == body and mine.read_bytes() == b"mine"
    assert {stat.S_IMODE(folder.stat().st_mode) for folder in (keys, keys / "crew", keys / "crew" / "solo")} == {0o700}
    assert {stat.S_IMODE(saved.stat().st_mode) for saved in (path, mine)} == {0o600}
    with monkeypatch.context() as patched:
        patched.setattr(dotenv.os, "link", lambda *_a: (_ for _ in ()).throw(OSError("made up")))
        with pytest.raises(OSError):
            set_key_file(tmp_path, "crew", "GITHUB_APP_KEY", b"next")
    assert _names(path.parent) == [one, "solo"]
    (keys / "crew").chmod(0o755)
    (keys / "crew" / f"{one}-2").symlink_to(mine)  # what has the name stays as it is, whatever it is
    after = set_key_file(tmp_path, "crew", "GITHUB_APP_KEY", b"next")
    assert after == keys / "crew" / f"{one}-3" and after.read_bytes() == b"next" and stat.S_IMODE(after.stat().st_mode) == 0o600
    assert path.read_bytes() == body and mine.read_bytes() == b"mine" and stat.S_IMODE((keys / "crew").stat().st_mode) == 0o700


def test_a_key_file_never_leaves_its_folder(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    for fleet, bot in (("..", None), ("a/b", None), ("", None), ("crew", ".."), ("crew", "a/b")):
        assert "plain name" in _refusal(set_key_file, tmp_path, fleet, "KEY", b"x", bot=bot)
    (tmp_path / "state" / "keys").mkdir(parents=True)
    (tmp_path / "state" / "keys" / "crew").symlink_to(outside)
    assert "not a folder" in _refusal(set_key_file, tmp_path, "crew", "KEY", b"x") and _names(outside) == []


# --- there is one writer -----------------------------------------------------


def _calls(function: ast.AST):
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            called = node.func
            yield (called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", "")), node


def _writes(function: ast.AST) -> bool:
    """Whether a function writes, makes or moves a file itself."""
    for name, call in _calls(function):
        text = ast.unparse(call)
        if name in {"write_text", "write_bytes", "touch", "link", "symlink", "symlink_to", "hardlink_to", "rename", "copy",
                    "copy2", "copyfile", "move", "mkstemp", "NamedTemporaryFile", "_write_config"}:
            return True
        if name == "replace" and (text.startswith("os.") or len(call.args) == 1 and not call.keywords):
            return True
        if name == "open" and re.search(r"O_WRONLY|O_RDWR|O_CREAT|O_APPEND|(?:, |\(|mode=)'[^']*[wax+][^']*'", text):
            return True
    return False


def _functions():
    for source in sorted(PACKAGE.rglob("*.py")):
        if "_resources" in source.parts:
            continue
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield f"{source.relative_to(PACKAGE).as_posix()}:{node.name}", node


def test_only_these_functions_write_a_env_file():
    """A function that changes a .env file calls the writer; nothing else names one and writes a file."""
    through, private, others = set(), set(), set()
    for where, function in _functions():
        names = {name for name, _ in _calls(function)}
        if names & {"set_key", "set_keys", "remove_key"} or "dotenv.edit(" in ast.unparse(function):
            through.add(where)
        if "_write_config" in names:
            private.add(where)
        texts = {node.value for node in ast.walk(function) if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        attributes = {node.attr for node in ast.walk(function) if isinstance(node, ast.Attribute)}
        if (any(re.search(r"(^|/)\.env$", text) for text in texts) or attributes & {"env_file"}) and _writes(function):
            others.add(where)
    assert through == {
        "commands/scaffolding.py:cmd_new_bot",         # bot create: a Telegram token
        "composer.py:_scaffold_env_merge",             # a render: the empty lines of missing keys
        "canary_fixture.py:_env_tiers",                # the canary's made-up keys
        "plane/provider_signin.py:store_token",        # Claude's sign-in, the first one or a new one in its place
        "dotenv.py:set_key",                           # one name of `set_keys`
        "connector_changes.py:_set_change",            # connector keys set: could the file take the key, unasked
        "connector_changes.py:save",                   # the save itself, on the owner's yes
        "key_removal.py:begin_remove",                 # connector keys remove: could its lines be taken out, unasked
        "key_removal.py:remove",                       # the removal itself, on the owner's yes
    }
    assert private == {
        "dotenv.py:edit", "dotenv.py:set_key_file",
        "commands/scaffolding.py:cmd_new_bot", "commands/setup.py:_copy_config", "commands/setup.py:_restore_config",  # fleet.yaml
    }
    assert others == {
        "commands/scaffolding.py:cmd_new_bot",         # writes fleet.yaml, and .env through set_key
        "canary_fixture.py:_env_tiers",                # makes an empty file, then set_key
        "commands/owner_setup_consent.py:prepare_directories",  # makes an empty private file for a new computer
    }


def test_no_script_writes_a_env_file():
    writes = re.compile(r"""(>>?|\btee\b(?: -a)?|\bsed -i\b.*|\bmv\b.*|\bcp\b.*)\s*"?[^"\s]*\.env"?(\s|;|$)""")
    assert writes.search('printf x >> "$ROOT/.env"')  # the search works
    found = [f"{script.name}: {line.strip()}" for folder in (SCRIPTS, REPO / "library") for script in sorted(folder.rglob("*.sh"))
             for line in script.read_text().splitlines() if not line.lstrip().startswith("#") and writes.search(line)]
    assert not found
