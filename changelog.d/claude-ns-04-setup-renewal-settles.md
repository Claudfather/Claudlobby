### Fixed — a first-team session that ends during its renewal reconnects once instead of showing Reconnect

A first-team setup session whose end passed while its renewal was still waiting on the computer spent its quiet-reconnect try on a Connect the busy view refused, then showed Reconnect without trying the computer. The setup renewal now counts as under way, like ready and read-only renewals, so the view waits for it to end and then reconnects once.
