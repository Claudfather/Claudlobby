### Fixed — two reads of the record no longer walk more than they need

Whether a bot ever confirmed a receipt is asked from the newest delivery, not
the oldest. The registry read checks for a finished scan only on a removed
entry, not on every row. Both answer as before.
