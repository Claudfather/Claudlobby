"""The four guards that read their request with jq answer the same without it, byte for byte.

Each row runs the real hook twice, with a PATH that holds jq and one that does not. The two functions of
lib-common.sh that record are stand-ins, which write down what a guard records.
"""
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest

from tests.conftest import constructed_env

SCRIPTS = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts"
TEXT = "a \"quoted\" 'word'\nune ligne é, 日本 😀 \\n \t\x7f"
GITHUB = "mcp__github__add_issue_comment"
DENIED = '"permissionDecision":"deny"'


def _bash(command):
    return {"tool_name": "Bash", "tool_input": {"command": command}}


@pytest.fixture(scope="module")
def desk(tmp_path_factory):
    desk = tmp_path_factory.mktemp("desk")
    for name in ("vault-git-guard.sh", "vault-git-decide.py", "signal-guard.sh", "signal-decide.py",
                 "credential-echo-guard.sh", "credential-echo-decide.py", "gh-mention-guard.sh", "mention-rewrite.py",
                 "guard-json.py", "supervisor.sh"):
        shutil.copy(SCRIPTS / name, desk)
    (desk / "lib-common.sh").write_text((SCRIPTS / "lib-common.sh").read_text() +
                                        'emit_script_error() { printf "error %s\\n" "$4" >> "$RECORDED"; }\n'
                                        'emit_fleet_event() { printf "event %s %s\\n" "$1" "$3" >> "$RECORDED"; }\n')
    host = desk / "runtime" / "_host"
    host.mkdir(parents=True)
    (host / "bot-handles").write_text("vera\n")
    for folder in ("with-jq", "without-jq"):
        tools = desk / folder
        tools.mkdir()
        for tool in ("cat", "dirname", "rm", "sed", "tr", "uname", *["jq"] * (folder == "with-jq")):
            (tools / tool).symlink_to(shutil.which(tool))
        # On a Mac, mktemp puts a folder in the account's own temporary folder, whatever TMPDIR says.
        (tools / "mktemp").write_text(f'#!/bin/bash\nexec {shutil.which("mktemp")} -d "$TMPDIR/tmp.XXXXXX"\n')
        (tools / "mktemp").chmod(0o755)
        (tools / "python3").write_text(f'#!/bin/bash\nexec "{sys.executable}" "$@"\n')
        (tools / "python3").chmod(0o755)
    return desk


def _answers(desk, guard, request, **settings):
    """What the guard prints and what it records, with jq and without."""
    for folder in ("with-jq", "without-jq"):
        recorded = desk / f"recorded-{folder}"
        recorded.write_text("")
        scratch = desk / f"scratch-{folder}"
        scratch.mkdir(exist_ok=True)
        done = subprocess.run(
            [shutil.which("bash"), str(desk / f"{guard}-guard.sh")], capture_output=True, timeout=60,
            input=request if isinstance(request, bytes) else json.dumps(request).encode(),
            env=constructed_env(PATH=str(desk / folder), RECORDED=str(recorded), TMPDIR=str(scratch),
                                CLAUDRON_VAULT_PATH=str(desk / "vault"), CLAUDLOBBY_ROOT=str(desk), **settings))
        assert done.returncode == 0 and list(scratch.iterdir()) == []
        yield done.stdout.decode(), recorded.read_text()


@pytest.mark.parametrize("guard, request_, printed, recorded", [
    ("vault-git", {**_bash("git rebase main # " + TEXT), "cwd": "the vault"}, DENIED, "event vault_guard_denied"),
    ("vault-git", {**_bash(f"git --{'é' * 3_000} checkout main"), "cwd": "the vault"}, DENIED, "event vault_guard_denied"),
    ("vault-git", {**_bash("git status"), "cwd": "the vault"}, "", ""),
    ("vault-git", _bash('cd "$SOMEWHERE" && git rebase main'), "", "event vault_guard_unresolved"),
    ("signal", _bash(f"echo {shlex.quote(TEXT)}; pkill worker"), DENIED, 'event signal_guard_refused {"kinds":['),
    ("signal", _bash("kill $!"), "", ""),
    ("credential-echo", _bash(f"echo {shlex.quote(TEXT)}; neonctl --help"), DENIED, 'event credential_echo_refused {"row":'),
    ("credential-echo", _bash("neonctl 'open"), "", 'event credential_echo_unparsed {"detail":'),
    ("credential-echo", _bash("git config -l"), "", ""),
    ("gh-mention", {"tool_name": GITHUB, "tool_input": {
        "issue_number": 7, "draft": False, "labels": [], "title": None, "body": f"thanks @vera {TEXT}"}}, "`vera`", ""),
    ("gh-mention", {"tool_name": GITHUB, "tool_input": {"issue_number": 7, "body": f"a@b.example {TEXT}"}}, "", ""),
    ("signal", b'{"tool_name": "Bash", "tool_input": {"timeout": %s, "command": "pkill x"}}' % (b"9" * 5_000), DENIED,
     "event signal_guard_refused"),
    ("signal", b'{"tool_name": "Bash", "tool_input": {"command": "pkill', "", "error unparseable hook payload"),
], ids=lambda value: value if isinstance(value, str) and value.isidentifier() else "")
def test_a_guard_answers_and_records_the_same_without_jq(desk, guard, request_, printed, recorded):
    if isinstance(request_, dict) and "cwd" in request_:
        request_ = {**request_, "cwd": str(desk / "vault")}
    (answer, noted), (answer_without, noted_without) = _answers(desk, guard, request_)
    assert answer_without == answer
    assert printed in answer and bool(printed) == bool(answer)
    assert recorded in noted and bool(recorded) == bool(noted)
    # Without jq it says so too, and that the guard is not off: last, so that the answer never waits for it.
    rest, said = noted_without[:len(noted)], noted_without[len(noted):]
    assert rest == noted and said.startswith("error jq not available") and "does not switch it off" in said


@pytest.mark.parametrize("guard, request_, printed", [
    ("vault-git", _bash("git rebase main"), DENIED), ("signal", _bash("pkill worker"), DENIED),
    ("credential-echo", _bash("neonctl --help"), DENIED),
    ("gh-mention", {"tool_name": GITHUB, "tool_input": {"issue_number": 7, "body": "thanks @vera"}}, "`vera`")])
def test_a_bots_python_settings_change_nothing_for_a_guard(desk, tmp_path, guard, request_, printed):
    for module in ("argparse", "json", "re", "shlex"):
        (tmp_path / f"{module}.py").write_text("raise SystemExit(9)\n")
    request_ = {**request_, "cwd": str(desk / "vault")}
    assert all(printed in answer for answer, _ in _answers(desk, guard, request_, PYTHONPATH=str(tmp_path)))
    assert not (desk / "__pycache__").exists()
