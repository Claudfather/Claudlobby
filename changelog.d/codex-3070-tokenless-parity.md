### Changed — check missing tokens and watchdog restarts in the offline canary (#3070)

The canary checks for a quiet manager before starting a worker without a
required token. It also verifies that a recovered worker contributes exactly
one restart to fleet uptime. These checks replace nine duplicate assertions
in the shell rehearsal (#608, #579).
