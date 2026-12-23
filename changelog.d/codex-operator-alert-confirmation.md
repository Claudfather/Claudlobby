### Fixed — Report uncertainty when the failure notifier fails

A notification can reach its destination even if the notifier fails to
record the outcome. Fleet pulse now points to the service log so the
operator can check before sending another alert.
