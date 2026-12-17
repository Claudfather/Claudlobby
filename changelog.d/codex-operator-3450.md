### Added — Private installer progress read (#3450)

The installed updater can return a bounded, display-safe view of a managed update. It shares the terminal’s worker and wait checks, separates private request details from display fields and leaves the current browser flow unchanged.
