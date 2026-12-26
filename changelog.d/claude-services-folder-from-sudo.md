### Fixed — A command typed through `sudo -iu` reaches the account's services

On Linux, `sudo -iu ACCOUNT claudlobby …` gives the account no `XDG_RUNTIME_DIR`, so a command that asks its service
manager, such as `fleet stop` or `host supervision failed`, answered "Failed to connect to bus". The installed command now
fills it in from `/run/user/UID` when that folder is there and belongs to the account. A value that is set stays.
