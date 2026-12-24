### Fixed — four smaller reads of the shared record start at their own rows

The shared record carries no statistics, so SQLite picks an index by the shape of a statement alone. Four reads have an
index that leads to their own rows, and were given one that leads through far more: a question to a person, the newest
recheck of a task, and the samples and the restarts behind `fleet uptime`. They now say where to start. The answers stay
the same.
