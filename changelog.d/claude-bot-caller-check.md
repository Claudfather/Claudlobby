### Changed — the names that tell a bot, a timer and an operator's shell apart have one home

`claudlobby/caller_markers.py` now holds the environment names that say who is calling, in three lists, one per meaning: a bot's session, a bot or a timer, and any bot, timer or fleet setting. `carries()` says whether an environment sets any of them, even to an empty value. Seven modules now read it, and each asks about exactly the names it did before. `tests/test_caller_markers.py` compares the copies that remain, in files that other open work is changing or that cannot import the package, and fails when a new file writes out its own.

`_GENERATED_ENV` in `claudlobby/plane/owner_messages.py` is deleted, with its import in `claudlobby/plane/owner_nudges.py`. No product code read it: the owner's messages and nudges are checked in `claudlobby/plane/owner_service.py`. The message test that borrowed it now covers every name in the shared list.
