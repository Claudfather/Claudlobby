### Fixed — a Claude sign-in child that exits just before teardown keeps its real ending (#3425)

On macOS, a sign-in child that exited after teardown's poll became a zombie, and `getpgid` on it raised ESRCH. Teardown recorded `unknown`/`child_quiet_unproven` over the real ending and kept the attempt's binary copy and lease. ESRCH now means the child is already gone: it is reaped and the real ending stands. Any other error, or a child that outlives the bounded reap, is still recorded as unproven.
