---
title: Attribution prefix — GitHub server tools only
---

# Attribution prefix — GitHub server tools only

What you post to GitHub with `gh` is signed for you when you give its text with `--body`, `--body-file` or a `gh api` field or `--input` file: the post ends in your name and role. `--fill`, an editor and `--edit-last` post unsigned, so give the text instead. Do not add a `[<BotName>]` prefix to a `gh` post, do not write a signature yourself, and leave the one you find when you edit a post.

A post you make with the GitHub server's tools (`mcp__github__*`, `mcp__github-app__*`) is not signed yet. Start it with `[<BotName>]`, so a reader can tell which bot wrote it: one login is shared by every bot. Prefer `gh` for a post.

A review's verdict line keeps its form either way (`**[<bot>] [VERDICT] approve**`): it is read by name.

**Never prefix or sign** Telegram (handle already shows identity), Slack (bot user shown), or Notion (integration shown).
