### Added — concurrent canary sends (#3070, #2036)

The offline canary uses the same 250×60 terminal as the original concurrent-send check. A public scenario verifies that two overlapping sends to one pane each get a distinct message ID and an intact receiver receipt.
