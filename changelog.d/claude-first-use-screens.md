### Changed — a start that meets Claude's first-use screens says so at once

Until a person has opened Claude Code once on an account, it opens with two screens, the text style and then its
security notes, also after `claude auth login`. A bot's window can be the first to show them, and only a person gets
past them. A window can also ask "Trust this folder?", when the bot's folder isn't entered as trusted, or "Trust this
repository?", when it lies in a git repository. Such a start used to wait to its limit, minutes for each bot, and then
end in `native refusal (3)`.

- `bot start`, `bot restart` and a host update now name the screen at once, with what a person does: open `claude` once
  in a terminal on this computer, on the account the bot uses, keep the text style and press Enter past the security
  notes. For the question about the folder a new start is mostly enough, since a start enters the folder as trusted. If
  Claude asks again, a person opens it once in the bot's folder and answers Yes.
- After that, `host update continue` starts the bots again that still wait there, and `bot start BOT` does it for one bot.
  Before, both left such a bot as it was.
- `bot status` has the state `first_use` for such a bot, with the same words, and its JSON has `first_use`.
- Nothing is typed into such a window: the start-up prompt and messages are refused, with the reason.
