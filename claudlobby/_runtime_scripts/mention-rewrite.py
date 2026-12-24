#!/usr/bin/env python3
"""Rewrite `@handle` out of GitHub-bound text so a bot cannot notify a stranger.

Consumed by ``claudlobby/_runtime_scripts/gh-mention-guard.sh`` (#1019), for the GitHub server's
tools, and by ``claudlobby/github_signature.py``, for everything a bot sends with
``gh``. Standalone stdlib, no imports from claudlobby — the ``dispatch-overdue.py`` precedent — because a fence-and-
inline-span parser inside a security control needs real unit tests, and `sed`
cannot carry the invariant below legibly.

WHY ANY OF THIS EXISTS
    A bot wrote `@vera` in a PR comment. GitHub resolved it to a
    real person with no connection to this project, and emailed her. She asked
    us to stop. Every one of the fleet's bot names is a real account, and the
    harm is not limited to bot names: `Botfather` is a real user, and
    it appears in our issues only because we documented Telegram's BotFather.
    The class is "any @word we write that happens to be a real handle", which
    is unbounded and grows without us doing anything.

THE RULE
    1. A composed bot name is ALWAYS rewritten. It cannot be allowlisted.
    2. Any other handle is rewritten UNLESS explicitly allowlisted.

    (1) is a deny-override and it beats (2) deliberately. Without it, someone
    eventually adds a bot's name to the allowlist meaning *our* bot, and
    silently re-arms the original bug.

────────────────────────────────────────────────────────────────────────────
THE INVARIANT — read this before editing the parser
────────────────────────────────────────────────────────────────────────────
    WHEN UNCERTAIN WHETHER TEXT IS INSIDE CODE, REWRITE IT.

Never the other way. This is the rule that decides which way to break the
parser, and it is not an implementation detail.

Why skipping code is legitimate at all: GitHub does not linkify mentions inside
fenced blocks or inline spans. That is the entire reason `` `vera` `` is a fix
rather than a cosmetic change. So a mention inside GENUINE code is already
harmless and rewriting it would only corrupt a code sample.

Why the uncertainty must resolve toward rewriting: the dangerous direction is
the parser WRONGLY believing something is code. Then a live mention passes
through untouched and emails a stranger — and "we only ever rewrite, never
block" does nothing to bound that, because the harm is the thing we failed to
do. Costs, plainly:

    wrongly rewrote real code  →  a corrupted sample in a comment.
                                  Visible, harmless, fixable by a human.
    wrongly skipped real prose →  a stranger gets an email.
                                  Not visible to us, and not undoable.

So: an unterminated fence does NOT open a code region. An unmatched backtick
does NOT open an inline span. Anything the parser cannot resolve is prose.
"""

from __future__ import annotations

import json
import os
import re
import sys

# GitHub's own handle grammar: 1-39 chars, alphanumeric and hyphens, no leading
# or trailing hyphen. Narrower than \w+ on purpose — `body=@-` and
# `user@example.com` must not read as mentions.
_HANDLE = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?"

# MATCH UNLESS CLEARLY INSIDE A WORD — a denylist, deliberately not an allowlist.
#
# This was an ALLOWLIST (`(?<![^\s(\[{"'])`): the `@` matched only after
# whitespace, a bracket, a paren or a quote. It therefore covered the RARE
# positions and missed the UNIVERSAL ones. Measured against the shipped
# rewriter, these all escaped: `**` `*` `_` `__` `~~` `>` `-` `#` `|` `` ` ``
# `/` `:` — i.e. bold, italic, strikethrough, blockquote, bullet, heading,
# table cell. House style opens every verdict with `**`, every bullet with `-`
# and every table cell with `|`, so the guard missed nearly everything it was
# written for. It emailed a real GitHub user twice (#1019, #1329); the second
# replied on the PR to say we had the wrong person.
#
# The fix is an INVERSION, not a longer allowlist. Adding the markdown
# characters one at a time is the same defect with more entries, and it fails
# again on the next character nobody enumerated. The safe direction is to match
# unless an alphanumeric precedes, which preserves the real intent —
# `user@example.com` and `-F body=@-` stay untouched.
#
# THE DENYLIST IS ALPHANUMERIC ONLY, and `_`/`-` are excluded on evidence:
# including them re-broke `_@bot_` (markdown italic) and `-@bot`, while buying
# nothing, because `my-email@bot` and `snake_case@bot` are already blocked by
# the alphanumeric immediately before the `@`.
#
# THE TRAILING ANCHOR IS A SECOND, INDEPENDENT DEFECT. It was `\b`, which fails
# when the handle is followed by `_` — there is no word boundary between `a` and
# `_`, so `_@bot_` stayed unmatched even after the lookbehind was fixed. A
# lookahead for handle-continuation characters says "the handle ends here"
# without depending on what counts as a word character.
#
# BACKTICK IS NOT THIS PATTERN'S JOB. A `` ` `` before a mention is decided by
# the fence/span parser below, on whether the span actually CLOSES — a character
# test cannot see the closing tick. Under this pattern a lone backtick that
# never closes now correctly REWRITES, and a closed span is correctly left
# alone; that behaviour moved here from the lookbehind, where it never belonged.
_MENTION = re.compile(rf"(?<![A-Za-z0-9])@({_HANDLE})(?![A-Za-z0-9-])")

# A fence line as CommonMark reads it: up to three spaces, then three or more of
# one character, then the rest of the line (an info string, or nothing on a close).
_FENCE = re.compile(r"([ ]{0,3})(`{3,}|~{3,})(.*)")
# Markdown's lines: they end at \n, \r\n or \r, never at the other breaks str.splitlines() knows.
_LINES = re.compile(r"[^\r\n]*(?:\r\n?|\n)|[^\r\n]+$")
# A URL run — never rewrite inside one; an @ there is userinfo, not a mention.
_URL = re.compile(r"\b(?:https?://|www\.)\S+")


def fences(text: str) -> tuple[list[tuple[int, int]], tuple[int, str] | None]:
    """(the character ranges of CLOSED fenced code blocks, the start of a block left
    open and the line that would close it, or None).

    Shared with the signer, which must not read a signature inside code as one and
    closes a block left open before it signs. A backtick fence whose info string
    holds a backtick is text, and a close is the same character, at least as long,
    with nothing after it but blanks, as on GitHub.
    """
    closed: list[tuple[int, int]] = []
    pos = opened = 0
    close = ""
    for line in _LINES.findall(text):
        m = _FENCE.match(line.rstrip("\r\n"))
        if close:
            if m and m.group(2).startswith(close.strip()) and not m.group(3).strip():
                closed.append((opened, pos + len(line)))
                close = ""
        elif m and not (m.group(2)[0] == "`" and "`" in m.group(3)):
            opened, close = pos, m.group(1) + m.group(2)
        pos += len(line)
    return closed, (opened, close) if close else None


def _fenced_regions(text: str) -> list[tuple[int, int]]:
    """Character ranges inside CLOSED fenced code blocks.

    An unterminated fence yields NOTHING — per the invariant, text after a fence
    that never closes is treated as prose and gets rewritten. A stray triple
    backtick in a PR body would otherwise hide every mention after it.
    """
    return fences(text)[0]


def _inline_regions(text: str, skip: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Character ranges inside PAIRED inline code spans, outside fenced blocks.

    An unmatched backtick opens nothing, same reasoning as above.
    """
    regions: list[tuple[int, int]] = []
    ticks = [
        m.start()
        for m in re.finditer(r"`", text)
        if not any(a <= m.start() < b for a, b in skip)
    ]
    for i in range(0, len(ticks) - 1, 2):
        regions.append((ticks[i], ticks[i + 1] + 1))
    # A trailing odd tick pairs with nothing and is deliberately ignored.
    return regions


def protected_regions(text: str) -> list[tuple[int, int]]:
    """Every range a mention inside is genuinely inert (or is a URL)."""
    fenced = _fenced_regions(text)
    return (
        fenced
        + _inline_regions(text, fenced)
        + [(m.start(), m.end()) for m in _URL.finditer(text)]
    )


# The text a GitHub write carries, by key: in an MCP tool's input, a ``gh api``
# field and a request document alike.
FIELDS = ("body", "title", "commit_title", "commit_message", "message", "comment")


def rewrite(text: str, bot_names: set[str], allowlist: set[str]) -> str:
    """Return *text* with each notifying ``@vera`` made ``\\`vera\\```."""
    if not text:
        return text
    lowered_bots = {n.lower() for n in bot_names}
    lowered_alw = {n.lower() for n in allowlist}
    guarded = protected_regions(text)

    def _sub(m: re.Match) -> str:
        if any(a <= m.start() < b for a, b in guarded):
            return m.group(0)
        handle = m.group(1)
        low = handle.lower()
        # Deny-override: a bot name is rewritten even if someone allowlisted it.
        if low not in lowered_bots and low in lowered_alw:
            return m.group(0)
        return f"`{handle}`"

    return _MENTION.sub(_sub, text)


def within(value, bot_names: set[str], allowlist: set[str], key: str = ""):
    """A decoded JSON value with every string under a key in FIELDS rewritten, at
    any depth: a review's ``comments`` carry bodies of their own."""
    if isinstance(value, dict):
        return {k: within(v, bot_names, allowlist, k) for k, v in value.items()}
    if isinstance(value, list):
        return [within(v, bot_names, allowlist, key) for v in value]
    if isinstance(value, str) and key in FIELDS:
        return rewrite(value, bot_names, allowlist)
    return value


def _load(path: str | None) -> set[str]:
    if not path:
        return set()
    try:
        with open(path, encoding="utf-8") as fh:
            return {ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")}
    except OSError:
        return set()


def lists() -> tuple[set[str], set[str], str]:
    """(the bot names, the allowlist, the file of bot names when it can't be read or ""):
    this computer's own two files, which an update composes from all its teams."""
    host = os.path.join("/", os.environ.get("CLAUDLOBBY_ROOT", ""), "runtime", "_host")
    bots = os.path.join(host, "bot-handles")
    return _load(bots), _load(os.path.join(host, "mention-allowlist")), "" if os.access(bots, os.R_OK) else bots


#: main()'s exit status without a list of bot names; gh-mention-guard.sh reads it.
NO_BOT_NAMES = 3


def main() -> int:
    """Read an MCP tool's input as JSON on stdin and print it rewritten."""
    bots, allowed, missing = lists()
    if missing:
        return NO_BOT_NAMES
    json.dump(within(json.loads(sys.stdin.buffer.read()), bots, allowed), sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
