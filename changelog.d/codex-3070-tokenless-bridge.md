### Added — offline bridge alert check (#608, #3070)

`canary up --tokenless-bridge` starts a manager that expects no token.
Starting the offline worker separately must raise a missing-token alert
at startup and another on the next fleet pulse.
