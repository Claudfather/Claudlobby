### Fixed — Slow process scans no longer skip the notice in the lock-holder privacy test

On macOS a process scan could take longer than the test’s refusal timeout.
The test now triggers the notice on the first scan and the refusal on the
next poll. Runtime timeouts are unchanged.
