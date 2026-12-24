### Added — canary checks for startup and restart records (#3070, #751, #579)

The native canary checks both bots’ startup logs and the absence of a false timeout. After worker loss it checks the watchdog log alongside the restart event and uptime counts.
