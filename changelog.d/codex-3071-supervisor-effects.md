Linux updates, job removal and canary cleanup now reload the systemd user manager through the Python supervisor adapter. Host job runs and independent updater enrollment and dispatch now use the same adapter on Linux and macOS. An active updater keeps its original request.
Updates now start and restore exact service definitions through the Python supervisor, preserving runtime masks, launchd registration and bot start causes.
Bot enrollment, coordinated stops, private tmux shutdown and update pause now use the same Python adapter. A refused stop keeps its unit file when processes remain.
