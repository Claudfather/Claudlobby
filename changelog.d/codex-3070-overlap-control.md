### Fixed — Concurrent pane send check (#3070, #2036)

The independent-lock test holds the first message between chunks until the second sender has checked the pane. A slow second sender could previously see an empty box after a successful first send and fail the test.
