### Fixed — the tests of signed GitHub posts no longer fail on a slow computer

A bot's record gets one second from the Plane, and then waits on the computer. The tests
of what is recorded had the same second, and a busy runner outlasted it once. They now wait
up to 30 seconds. The limit for a bot is the same, and a slow Plane has a test of its own.
