### Changed — offline validation of alert retries (#3070, #2120)

The legacy pulse check now verifies that an unresponsive manager can receive both alerts after the retry interval expires, without a restart or a duplicate on the next sweep.
