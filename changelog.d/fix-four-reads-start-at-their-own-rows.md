### Fixed — four smaller reads of the shared record start at their own rows

SQLite picks an index by what it knows of the record's size. That can be missing, or be the size of the record's first
few rows. So four reads that have an index to their own rows went through far more: a question to a person, the newest
recheck of a task, and the samples and the restarts behind `fleet uptime`. They now say where to start. The answers stay
the same.
