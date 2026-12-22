### Changed — which `.env` lines a key's change leaves alone (#3401)

Saving or removing a key leaves a `.env` line alone when it sets another name too, such as `KEY=a&&OTHER=b`, and the message gives the line's number and the other name. An address with parameters, such as `KEY=https://example.com/?a=1&b=2`, is still one value. The text of a here-document may hold `<`.

More names that a shell keeps for itself cannot name a key: `COLUMNS`, `DIRSTACK`, `ERRNO`, `FUNCNEST`, `HISTCHARS`, `HISTSIZE`, `KEYBOARD_HACK`, `KEYTIMEOUT`, `LINES`, `LISTMAX`, `MAILCHECK`, `RANDOM`, `SAVEHIST`, `SHLVL`, `TRY_BLOCK_ERROR`, `TRY_BLOCK_INTERRUPT`, `USERNAME`, `WATCH`, `ZSH_EVAL_CONTEXT` and `ZSH_SUBSHELL`.

The launch checks a `.env` line byte by byte, so a line with a byte that is not UTF-8 is read, or refused for `;`, `|`, a backtick or `$(`, in the same way in every locale.
