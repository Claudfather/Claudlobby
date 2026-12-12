### Added — disposable runtime canaries (#3070)

`claudlobby canary up` starts a private two-bot fleet and recorder with an offline agent. Use `canary list` to find its ID and `canary down ID` to stop and remove that fixture. The first public-command scenarios check cold readiness, an intentional stop and a static pane that triggers a recorded alert.
