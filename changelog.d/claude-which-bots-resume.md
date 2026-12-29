### Fixed — `host doctor --switches` names the bots that go on by themselves after a usage limit (#4153)

`keepalive-limit-resume` is set for one bot at a time, in its own `env:`, and the table looked only at the shared `.env`
files. It showed "off" while a bot had it on, and "on" for a value in a shared file that reaches no bot. It now names
the bots that have it, in the table and in `--json` (`bots`). A value in a shared file is pointed out as one that does
nothing. Without a team the row stays "unknown".
