# tests/test_emails_library.py
"""The /emails skill reads sent mail before it proposes a reply (#2600)."""

from pathlib import Path

SKILLS = Path(__file__).resolve().parent.parent / "library" / "skills"
ANSWERED = ("An inbound email is answered when sent mail has a message dated after it, "
            "in its thread or to its sender.")


def _flat(skill: str) -> str:
    return " ".join((SKILLS / skill / "SKILL.md").read_text().split())


def test_sent_mail_is_checked_before_a_reply_is_proposed():
    emails = _flat("emails")
    assert ANSWERED in emails and ANSWERED in _flat("triage")  # one rule in both skills
    for words in ("## Reply check", "search `in:sent to:<sender>`", "a draft is not sent mail",
                  "Answered, waiting on them", "sent mail was not checked"):
        assert words in emails
    assert "run the Reply check" in emails.split("## Instructions")[1]
