### Added — Installer support for current update progress (#3450)

Browser clients can request the terminal’s current worker verdict and wait reason through the installer. A read can follow one request, target and runner entry. Older updaters report unknown worker status, and existing clients keep their original response.
