### Added — an operator can hold new heavy runs for a while (#2160)

`claudlobby host hold set --reason TEXT --by NAME [--minutes N]` stops new heavy runs that ask the computer's
heavy-job slot, also from a bot in the middle of a long turn: the hook refuses them, a run that names its test
files too, and `heavy-slot.py run` refuses at exit 75. The refusal says only that a host hold stands and until
when. A run under way finishes and other commands run as before. The hold ends by itself, after 60 minutes unless
named and at most a day; `claudlobby host hold lift --by NAME` ends it early. Both commands refuse a bot session.
It holds whoever asks the slot: a bot with `heavy_slot: true`, and any `heavy-slot.py run`.
