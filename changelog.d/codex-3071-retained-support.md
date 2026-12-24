### Changed — Keep the updater's Python support together across checkout changes (#3071)

The updater saves and verifies the complete support package before it changes the checkout. It can recheck supervision even when the source and Python environment are unavailable. Interrupted updates keep their original copies.
