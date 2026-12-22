### Fixed — a runner killed while it rewrites its slot's record no longer loses the kill (#2845)

A render's runner rewrote the slot's record by emptying the file first. A runner
killed at that moment left the file empty, so the render's keeper ended the render
but recorded nothing: no event, no entry in the render record, and neither the
30-minute wait nor the two-kills hold counted the kill. The new record now goes
over the old one in one write, so the keeper finds the record it must close.
