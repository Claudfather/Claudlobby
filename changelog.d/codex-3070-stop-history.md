### Added — Check that an old stop cannot hide a later outage (#2243, #3070)

The offline canary checks that a down service and its missing session
produce one manager alert. After the 15-minute stop grace period,
losing the registration must produce a fresh alert for the same worker.
