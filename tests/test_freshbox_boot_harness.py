"""#644 P4 real-boot gate — synthetic streams plus an opt-in real boot.

The real boot is gated (Fork F4(c) / Risk R4). Gating follows the
repo's in-suite idiom (there is no workflow_dispatch/schedule precedent): the
test skips unless explicitly opted in via FRESHBOX_REALBOOT=1 AND the heavy deps
(claude binary, real auth, jq) are present. So a normal `pytest` run — including
per-PR CI, which has no provisioned credentials — skips it cleanly and visibly,
while the nightly/manual gated job runs `FRESHBOX_REALBOOT=1 pytest -k
freshbox_boot`. Mirrors tests/test_validate_harness.py: run the harness, assert
rc 0, and assert the scenario markers appear so a silent skip cannot masquerade
as a pass.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from tests.conftest import REALBOOT_HOST_CREDS, _write_exec, constructed_env, realboot_skip_reason

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS = REPO_ROOT / "harness" / "freshbox-boot-gate.sh"

# Shared real-boot dep contract (claude, jq, claudron, host auth) lives in
# conftest.realboot_skip_reason so it cannot drift between harness wrappers.
_skip_reason = realboot_skip_reason("FRESHBOX_REALBOOT")

MARKERS = (
    "composer emits an active CLAUDE_CONFIG_DIR",
    "composed settings.local.json carries the skip-flags",
    "no user-tier settings.json skip-flags seeded",
    "composed settings carry the three claudron session-loop hooks",
    "composed settings carry the four narrow claudron verb grants",
    "no Bash(claudron *) wildcard in composed settings",
    "vault-wired bot cannot run claudron promote",
    "reaches a clean (non-error) result",
    "composed settings.local.json honored",
    "the bot ran a tool and returned the probe token",
    "SessionStart injected the recall brief",
    "no auth wall",
    "no onboarding/trust wizard",
    "zero permission prompts",
    "transcript tool-set ⊆ composed allow-list",
    "trust-seed teeth",
)


def _settings():
    return {
        "skipAutoPermissionPrompt": True,
        "skipDangerousModePermissionPrompt": True,
        "hooks": {
            event: [{"hooks": [{"command": f"claudron hook {name}"}]}]
            for event, name in (("SessionStart", "session-start"), ("PreCompact", "pre-compact"),
                                ("SessionEnd", "session-end"))
        },
        "permissions": {"allow": ["Read", "Bash(cat *)", "Bash(claudron lookup *)",
                                  "Bash(claudron recall *)", "Bash(claudron capture *)",
                                  "Bash(claudron status *)"]},
    }


def _tools(*names):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": name} for name in names
    ]}}


_RESULT = {"type": "result", "is_error": False, "result": "FRESHBOX_OK_7F3A2B\nRECALL_OK_5C1D9E"}
_ADVISORY = "Ignoring 7 permissions.allow entries"


def _replay(tmp_path, *stream, control=_ADVISORY, settings=None, user_tier=False, failures=()):
    """Drive the shipping gate with private stand-ins at both effect boundaries."""
    (tmp_path / "empty").touch()
    (tmp_path / "settings").write_text(json.dumps(settings if settings is not None else _settings()))
    (tmp_path / "seeded").write_text("".join(
        (row if isinstance(row, str) else json.dumps(row)) + "\n" for row in stream
    ))
    (tmp_path / "control").write_text(control + "\n" + json.dumps(_RESULT) + "\n")
    _write_exec(tmp_path / "claudron", "#!/bin/sh\nexit 99\n")
    _write_exec(tmp_path / "timeout", '#!/bin/sh\nshift\nexec "$@"\n')
    _write_exec(tmp_path / "python", """#!/bin/sh
set -eu
bot="$CLAUDLOBBY_ROOT/runtime/bots/fbgate"
mkdir -p "$bot/.claude"
printf 'CLAUDE_CONFIG_DIR="%s"\\n' "$CLAUDLOBBY_ROOT/fbconfig" > "$bot/bot.conf"
cp "$FIXTURE/settings" "$bot/.claude/settings.local.json"
if [ "$USER_TIER" = 1 ]; then touch "$CLAUDLOBBY_ROOT/fbconfig/settings.json"; fi
""")
    _write_exec(tmp_path / "claude", """#!/bin/sh
set -eu
if [ "$1" = --version ]; then echo 1.2.3; exit 0; fi
if [ -f "$CLAUDE_CONFIG_DIR/.claude.json" ]; then cat "$FIXTURE/seeded"; else cat "$FIXTURE/control"; fi
""")
    result = subprocess.run(
        ["bash", str(HARNESS)], capture_output=True, text=True, timeout=30,
        env=constructed_env(PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
                            CLAUDE_BIN=tmp_path / "claude", CLAUDLOBBY_CLI=tmp_path / "python",
                            CLAUDLOBBY_REALBOOT_HOST_CREDS=tmp_path / "empty", FIXTURE=tmp_path,
                            USER_TIER=int(user_tier)),
    )
    out = result.stdout + result.stderr
    assert result.returncode == int(bool(failures)), out
    for marker in MARKERS:
        verdict = "FAIL" if marker in failures else "PASS"
        assert f"  {verdict}  {marker}" in out, out
    assert f"freshbox-boot-gate: {len(MARKERS) - len(failures)} passed, {len(failures)} failed" in out
    return out


def test_mixed_stream_accepts_midstream_bash_scoped_and_bare_tools(tmp_path):
    out = _replay(tmp_path, "banner: permission denied", _tools("Read", "Bash", "Read"), _RESULT)
    assert "(used:Bash Read)" in out


def test_missing_hooks_grants_and_skip_flags_and_user_tier(tmp_path):
    settings = _settings()
    del settings["hooks"]["PreCompact"]
    settings["permissions"]["allow"].remove("Bash(claudron status *)")
    settings["permissions"]["allow"].append("Bash(claudron *)")
    settings["skipAutoPermissionPrompt"] = False
    _replay(tmp_path, _tools("Bash"), _RESULT, settings=settings, user_tier=True, failures=(
        "composed settings.local.json carries the skip-flags",
        "no user-tier settings.json skip-flags seeded",
        "composed settings carry the three claudron session-loop hooks",
        "composed settings carry the four narrow claudron verb grants",
        "no Bash(claudron *) wildcard in composed settings",
        "vault-wired bot cannot run claudron promote",
    ))


@pytest.mark.parametrize("grant", ["Bash", "Bash(claudron  promote *)"])
def test_promote_grant_detected_independently_of_wildcard(tmp_path, grant):
    settings = _settings()
    settings["permissions"]["allow"].append(grant)
    _replay(tmp_path, _tools("Bash"), _RESULT, settings=settings,
            failures=("vault-wired bot cannot run claudron promote",))


def test_trust_requires_advisory_only_on_control(tmp_path):
    _replay(tmp_path, "This workspace HAS NOT BEEN TRUSTED", _tools("Bash"), _RESULT,
            failures=("composed settings.local.json honored", "trust-seed teeth"))


def test_both_booting_cleanly_does_not_prove_trust(tmp_path):
    _replay(tmp_path, _tools("Bash"), _RESULT, control="", failures=("trust-seed teeth",))


@pytest.mark.parametrize(("tool", "reply", "failure"), [
    ("Bash", "FRESHBOX_OK_7F3A2B", "SessionStart injected the recall brief"),
    ("Bash", "RECALL_OK_5C1D9E", "the bot ran a tool and returned the probe token"),
    ("Read", _RESULT["result"], "the bot ran a tool and returned the probe token"),
])
def test_each_probe_requires_its_own_evidence(tmp_path, tool, reply, failure):
    _replay(tmp_path, _tools(tool), dict(_RESULT, result=reply), failures=(failure,))


def test_object_content_cannot_hide_a_denial_or_uncovered_tool(tmp_path):
    denied = {"type": "user", "message": {"content": {
        "a": {"type": "tool_result", "is_error": True, "content": "Requires approval"},
    }}}
    write = {"type": "assistant", "message": {"content": {
        "b": {"type": "tool_use", "name": "Write"},
    }}}
    _replay(tmp_path, _tools("Bash"), write, denied, _RESULT, failures=(
        "zero permission prompts", "transcript tool-set ⊆ composed allow-list",
    ))


def test_earlier_denial_uncovered_tool_and_last_result_error(tmp_path):
    denied = {"type": "user", "message": {"content": [
        {"type": "tool_result", "is_error": True, "content": [{"text": "Requires approval"}]}
    ]}}
    out = _replay(tmp_path, _tools("Write", "Bash", "Write"), denied, _RESULT,
                  {"type": "result", "is_error": True}, failures=(
                      "reaches a clean (non-error) result",
                      "zero permission prompts",
                      "transcript tool-set ⊆ composed allow-list",
                  ))
    assert "(used:Bash Write uncovered: Write)" in out


def test_prose_and_echoed_tokens_cannot_stand_in_for_a_result(tmp_path):
    out = _replay(tmp_path, "Please run /login", "Do you trust this folder?", _RESULT["result"],
                  failures=("reaches a clean (non-error) result",
                            "the bot ran a tool and returned the probe token",
                            "SessionStart injected the recall brief",
                            "no auth wall", "no onboarding/trust wizard"))
    assert "(used:none)" in out


def test_realboot_wrapper_keeps_checked_auth_path_with_private_home(monkeypatch, tmp_path):
    class Captured(Exception):
        pass

    def capture(_argv, **kwargs):
        assert kwargs["env"]["HOME"] == str(tmp_path)
        assert kwargs["env"]["CLAUDLOBBY_REALBOOT_HOST_CREDS"] == str(REALBOOT_HOST_CREDS)
        raise Captured

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(subprocess, "run", capture)
    with pytest.raises(Captured):
        test_freshbox_boot_gate()


@pytest.mark.skipif(bool(_skip_reason), reason=_skip_reason)
def test_freshbox_boot_gate():
    env = {**os.environ, "CLAUDLOBBY_SRC": str(REPO_ROOT),
           "CLAUDLOBBY_REALBOOT_HOST_CREDS": str(REALBOOT_HOST_CREDS)}
    result = subprocess.run(
        ["bash", str(HARNESS)],
        capture_output=True,
        text=True,
        timeout=600,
        env=env,
    )
    out = result.stdout + result.stderr
    assert result.returncode == 0, f"real-boot gate failed:\n{out}"
    # Every scenario name must appear — a silent skip must not read as a pass.
    for marker in MARKERS:
        assert marker in out, f"missing scenario marker {marker!r}:\n{out}"
