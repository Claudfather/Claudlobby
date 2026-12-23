### Fixed — a subreaper test no longer ends the process it means to leave behind

`test_it_reaps_and_waits_for_what_outlives_the_session` ended its session as soon as it
knew the survivor's pid. On a busy runner the survivor had not left that session yet and
ended with it. The test now waits until it has left.
