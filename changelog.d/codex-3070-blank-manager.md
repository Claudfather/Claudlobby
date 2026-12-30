### Changed — offline pulse check for a late prompt (#3070, #2138)

The public canary can hide an idle manager's prompt during a pulse. A new check requires both outstanding alerts to reach the replacement manager in that sweep once the prompt appears.
