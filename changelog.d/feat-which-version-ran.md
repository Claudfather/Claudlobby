### Added — `host update history`: which version of Claudlobby was on this computer at a given time (#2811)

`claudlobby host update history` lists the versions that this computer had, the newest first, each with its time and with what
put it there: the installation, an update or a change by hand. `--as-of TIME` names the one version that was there then. It
says when an update was at work at that time, so that some bots were not back yet, and when that is not on record. A time
before the record starts is refused, as `task list --as-of` refuses it.

It reads Git's own log of the installation and what the updater keeps. It changes nothing and also answers when the Plane is
down or the updater's record can't be read. `--json` has the same for scripts.
