### Changed — recover operator messages by request ID

A direct operator can confirm a send to one local or approved SSH destination.
Automation supplies a stable `--request-id`. Operator delivery now requires
durable request storage on both sides. Use `request pending` after losing
a response and `request show` to inspect receiver evidence without resending.
