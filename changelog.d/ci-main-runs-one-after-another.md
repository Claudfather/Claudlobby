### Changed — main's full test runs start one after another, and none is started to be cancelled

A merge no longer starts a full run of its own, which the next merge then cancelled while it
waited: 115 of 126 runs in a day. When a full run ends, or at a merge while none is going, the
next one starts for main's newest commit. Each commit on main carries the status `full tests on
main`: green when a green full run contains it, red when its own run did not pass, yellow until
then. The Changelog check waits its turn on a pull request instead of cancelling itself.
