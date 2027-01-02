### Fixed — Show incomplete schedule history during update recovery

When a managed update resumes, `host update status --watch` now says how
many schedules have incomplete pause history. A restored timer and a
successful job can still be verified even when the pause duration is unknown.
