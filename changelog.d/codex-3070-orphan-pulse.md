### Changed — Fleet pulse checks (#3070)

The Python pulse tests now verify which assignments trigger a manager alert, which expire quietly and which the Plane records once after a worker restarts. These tests and the existing dirty-project canary replace the corresponding shell scenarios and their separate dispatch and report writers.
