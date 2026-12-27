### Added — the presence read says when input last reached a bot's open step

`GET /api/presence`, and the same read for a connected page, now has `step_input_at` for each bot: while its step is
open, the time that input last reached it, by the computer's clock, whoever or whatever it came from. A page can then say
that a bot is writing to somebody only when that person's message was there. It is null for a bot without an open step,
and when the time isn't known or can't be right. A computer that was not updated leaves it out. It comes from a mark the
bots' hooks already leave.
