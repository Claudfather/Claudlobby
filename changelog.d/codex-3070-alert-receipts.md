### Added — Check manager and fleet alert delivery offline (#997, #2243, #3070)

The offline canary verifies that two pulses during one unreadable
manager episode submit a single alert to the selected test channel.
It also checks that the fleet groups two missing units into one alert.
