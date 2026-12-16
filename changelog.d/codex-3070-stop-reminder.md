### Added — Canary coverage for reminders about parked workers (#2243, #3070)

An offline manager gets one reminder across two sweeps after a worker has
been stopped for three days. The scenario checks that the Plane records
the operator’s stop and start and reports no outage for the stopped worker.
