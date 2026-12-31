### Fixed — a finished bot no longer counts as in the middle of a step because of a cut-off line on its screen

`step` in `presence` and on the cards that stop or start a team takes a line that ends in "…" for a running turn when
a sign stands before it. The end of a cut-off tool message, a line that begins with "│", counted too. It stays on the
screen after the turn, so the bot read `cant_tell` until something else pushed it off, and a page went on calling the
bot working for minutes. Lines that begin with a frame, a bar or the sign of a tool's output no longer count. Claude's
own line of a running turn still does.
