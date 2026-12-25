### Fixed — the health check reads the work past its deadline once, not twice

Every sweep of the fleet pulse ran the overdue check twice: once for the pages, and once for the work whose bot had
restarted since. Both runs read the same rows from the shared record. The sweep now runs it once and takes both from the
one answer. What it pages and what it records stay the same.
