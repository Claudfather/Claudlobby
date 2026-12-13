### Fixed — macOS canary teardown (#3070, #3376)

Recorder teardown recognizes the complete launchd property set observed on hosted Macs. Canary teardown rechecks incomplete ownership when several launch agents disappear during a recorder inventory read. A mixed refusal or an uncertain stop still retains the fixture. Bot stop now waits for the exact launchd job to unload before removing its definition.

The macOS suite also exercises all four simulated bubblewrap startup failures before any control connection opens (#3377).
