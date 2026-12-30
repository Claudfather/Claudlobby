"""Read-only checks for freshbox-boot-gate.sh (#3070).

The driver calls settings before the first boot, transcript after it, and trust
after the control. Each line is a yes/no and a label for harness_check. A check
failure is a row. Unreadable evidence stops the driver with a nonzero exit.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ADVISORY = re.compile(r"has not been trusted|Ignoring [0-9]+ permissions", re.I)
DENIAL = re.compile(r"permission|not allowed|requires approval|denied", re.I)


def _allow(settings: dict) -> list[str]:
    return settings.get("permissions", {}).get("allow") or []


def settings_checks(settings_path: str, user_path: str) -> list[tuple[str, bool]]:
    raw = Path(settings_path).read_text(encoding="utf-8")
    settings = json.loads(raw)
    commands = " ".join(
        hook.get("command", "")
        for event in ("SessionStart", "PreCompact", "SessionEnd")
        for group in settings.get("hooks", {}).get(event, [])
        for hook in group.get("hooks", [])
    )
    allow = _allow(settings)
    return [
        ("composed settings.local.json carries the skip-flags",
         settings.get("skipAutoPermissionPrompt") is True
         and settings.get("skipDangerousModePermissionPrompt") is True),
        ("no user-tier settings.json skip-flags seeded (isolates the project-tier flags)",
         not Path(user_path).is_file()),
        ("composed settings carry the three claudron session-loop hooks",
         all(f"hook {name}" in commands for name in ("session-start", "pre-compact", "session-end"))),
        ("composed settings carry the four narrow claudron verb grants",
         all(f"Bash(claudron {verb} *)" in allow for verb in ("lookup", "recall", "capture", "status"))),
        ("no Bash(claudron *) wildcard in composed settings", "bash(claudron *)" not in raw.lower()),
        ("vault-wired bot cannot run claudron promote (no promote grant, no wildcard)",
         not any(rule in ("Bash", "Bash(claudron *)") or re.search(r"claudron +promote", rule)
                 for rule in allow)),
    ]


def transcript_checks(settings_path: str, stream_path: str, rc: str, timeout: str,
                      probe: str, recall: str) -> list[tuple[str, bool]]:
    raw = Path(stream_path).read_text(encoding="utf-8")
    tools = set()
    clean = saw_probe = saw_recall = denied = False
    for line in raw.split("\n"):
        # Untrusted-workspace and other banners are bare prose. Check those
        # against the raw stream, but only take tool and result evidence from JSON.
        if not line.startswith("{"):
            continue
        row = json.loads(line)
        role = row.get("type")
        if role == "result":
            # The last result decides completion. Any result can carry a token.
            clean = row.get("is_error") is False
            reply = row.get("result") or ""
            saw_probe |= probe in reply
            saw_recall |= recall in reply
        elif role in ("assistant", "user"):
            # As in jq's .content[]?, inspect values of objects as well as arrays.
            content = row.get("message", {}).get("content") or []
            blocks = content.values() if isinstance(content, dict) else content
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if role == "assistant" and block.get("type") == "tool_use":
                    tools.add(block["name"])
                if (role == "user" and block.get("type") == "tool_result"
                        and block.get("is_error") is True and DENIAL.search(str(block.get("content")))):
                    denied = True

    allow = _allow(json.loads(Path(settings_path).read_text(encoding="utf-8")))
    used = sorted(tools)
    uncovered = [name for name in used
                 if not any(rule == name or rule.startswith(name + "(") for rule in allow)]
    detail = " ".join(used) or "none"
    if uncovered:
        detail += " uncovered: " + " ".join(uncovered)
    return [
        (f"reaches a clean (non-error) result on the fresh CONFIG_DIR (rc={rc}, no hang within {timeout}s)",
         clean),
        ("composed settings.local.json honored — no untrusted-workspace advisory (allows + skip-flags active)",
         not ADVISORY.search(raw)),
        ("the bot ran a tool and returned the probe token (operates end-to-end on the fresh config)",
         "Bash" in tools and saw_probe),
        ("SessionStart injected the recall brief (CONVENTIONS sentinel observed in the reply)", saw_recall),
        ("no auth wall (credential drop authenticated the fresh dir)",
         not re.search(r"not logged in|please run /login|invalid api key", raw, re.I)),
        ("no onboarding/trust wizard (trust seed cleared it)",
         not re.search(r"choose the text style|hasTrustDialog|do you trust this folder", raw, re.I)),
        ("zero permission prompts / missing-perm failures (skip-flags + allow-list held)", not denied),
        (f"transcript tool-set ⊆ composed allow-list (used:{detail})", not uncovered),
    ]


def trust_checks(seeded_path: str, control_path: str) -> list[tuple[str, bool]]:
    seeded = Path(seeded_path).read_text(encoding="utf-8")
    control = Path(control_path).read_text(encoding="utf-8")
    return [
        ("trust-seed teeth: no-trust boot drops the whole composed settings.local.json "
         "(untrusted advisory present only without the seed)",
         bool(ADVISORY.search(control)) and not ADVISORY.search(seeded)),
    ]


if __name__ == "__main__":
    checks = {"settings": settings_checks, "transcript": transcript_checks, "trust": trust_checks}
    for label, passed in checks[sys.argv[1]](*sys.argv[2:]):
        # Never let a tool name in the stream add a second verdict line.
        print("yes" if passed else "no", " ".join(label.splitlines()), sep="\t")
