### Fixed — a start without a Telegram bridge is no script error on a Mac (#1707)

- When a bot's Telegram bridge doesn't come up at its start, as for a bot that has no token yet, macOS no longer records
  critical `script_error` events beside the ones that say what is missing. The same goes for an alert that Telegram
  doesn't take: `alert_delivery_failed` stands alone.
- On Linux, a start no longer records such an event when there is no systemd user manager to ask, as in a container.
