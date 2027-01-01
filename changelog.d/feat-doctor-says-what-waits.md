### Added — `host doctor` says which changes wait in the shared notes, and that a vault is on a side branch (#1650)

For a vault that syncs through git, the `claudron-loop` line now warns when changes have been in no commit for a day or
more. It says how many there are, how old the oldest file is, and what to run. When somebody left the vault on another
branch than the one it syncs on, where `claudron sync` refuses, the line warns, names both branches and gives the
command that goes back. Notes kept on one computer, without a remote, get neither.
