### Fixed — The Mac SSH door no longer refuses every call on a tailnet with many peers

The SSH door reads this computer's own Tailscale identity from `tailscale status --json`, whose output is capped at 64 KiB. With its whole peer list, a tailnet of roughly thirty or more devices passed the cap, and every pairing, session, setup and sign-in call over SSH was refused. It now asks for `--peers=false`, since only the computer's own entry is read.

### Fixed — Claude sign-in reads a cursor move to column 0 as column 1

A cursor position with an empty or zero column (`ESC [ ;H`, `ESC [ r;0 H`) put the sign-in screen model at column -1, so the next character either failed the attempt or overwrote the end of its row. It now means column 1, as an empty or zero row already did.

### Changed — A bot's start log says when its folder's trust was not seeded

When the Claude profile or its config file is a link, or which config file to use is ambiguous, folder trust is left unseeded rather than guessed, and Claude may then ask to trust the folder. The start log now says so instead of staying silent.
